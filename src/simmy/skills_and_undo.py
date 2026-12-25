"""0-Token Compiled Declarative UIA Skill Replay + 0-LLM LIFO Undo Stack.

Provides:
1. Strict declarative compiled UIA skills (schema ``"simmy.skill.v1"``) stored
   as bounded, symlink-safe atomic JSON files under ``win_cred.skills_dir()``:
   - Allowlisted UIA ops only (``invoke``, ``click``, ``fill_field``,
     ``toggle``, ``select``, ``press``, ``wait``) — zero shell/script/eval ops.
   - Deterministic UIA selector matching (exact ``automation_id`` >
     ``control_type`` + exact ``name`` > substring ``name``) running locally at
     **0 Gemini tokens** when all locators match.
   - Unconditional per-step enforcement of ``SafetyGate.rule_check``,
     ``NegationLock.check_action``, and ``win_uia.is_sensitive_element``
     password refusal — including after Track A self-heal escalation on miss.
2. Thread-safe bounded 0-LLM LIFO Undo Stack (``UndoStack``, max 50 entries)
   supporting 7 deterministic inverse action kinds with non-destructive
   overwrite refusal and ``tokens_used=0``.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import inspect
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import win_cred, win_uia
from .act.keys import parse_combo
from .brain.guards import NegationLock
from .commands import Command, quote
from .decide.local import risky
from .redact import redact
from .safety.gate import SafetyGate

# ---------------------------------------------------------------------------
# Constants & Validation Schemas
# ---------------------------------------------------------------------------

SKILL_SCHEMA_VERSION = "simmy.skill.v1"
SKILL_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MAX_SKILL_BYTES = 64 * 1024  # 64 KB
MAX_SKILL_STEPS = 100
MAX_WAIT_MS = 10_000
MAX_UNDO_ENTRIES = 50

ALLOWED_SKILL_OPS: frozenset[str] = frozenset(
    {
        "invoke",
        "click",
        "fill_field",
        "toggle",
        "select",
        "press",
        "wait",
    }
)
OPS_REQUIRING_TARGET: frozenset[str] = frozenset(
    {
        "invoke",
        "click",
        "fill_field",
        "toggle",
        "select",
    }
)
ALLOWED_STEP_RISKS: frozenset[str] = frozenset({"low", "normal", "allow", "confirm"})

_ALLOWED_LOCATOR_KEYS: frozenset[str] = frozenset({"automation_id", "control_type", "name", "role", "class_name"})
_ALLOWED_STEP_KEYS: frozenset[str] = frozenset(
    {"op", "locator", "value", "keys", "ms", "clear", "submit", "risk", "description"}
)
_ALLOWED_SKILL_KEYS: frozenset[str] = frozenset(
    {"schema", "skill_id", "name", "steps", "app", "description", "created_at", "updated_at"}
)

SUPPORTED_UNDO_KINDS: frozenset[str] = frozenset(
    {
        "window_geometry",
        "clipboard",
        "file_move",
        "file_rename",
        "file_mkdir",
        "ooxml_edit",
        "input_action",
    }
)

_CONTROL_TYPE_ALIASES: dict[str, str] = {
    "pushbutton": "button",
    "btn": "button",
    "textfield": "edit",
    "text_field": "edit",
    "textbox": "edit",
    "textarea": "edit",
    "input": "edit",
    "hyperlink": "link",
    "check": "checkbox",
    "radio": "radiobutton",
    "combo": "combobox",
    "dropdown": "combobox",
}

_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_SW_RESTORE = 9
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010

SENSITIVE_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".ssh",
        ".aws",
        ".gnupg",
        ".kube",
        ".azure",
        ".docker",
        "appdata",
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
    }
)
_OOXML_EXTENSIONS: frozenset[str] = frozenset({".docx", ".xlsx", ".pptx"})

_CAMEL_ACRONYM_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_WORD_RE = re.compile(r"([a-z0-9])([A-Z])")
_IDENT_SEP_RE = re.compile(r"[_\-./:\\]+")

_EXTRA_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("Stripe key", re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("npm token", re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b")),
    ("SendGrid key", re.compile(r"\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\b")),
    (
        "URL basic-auth credential",
        re.compile(r"(?i)\b[a-z][a-z0-9+.-]{1,15}://[^\s:@/]+:[^\s@/]+@[^\s/]+"),
    ),
    (
        "inline password or credential",
        re.compile(
            r"(?i)\b(?:password|passwd|passcode|passphrase|pwd|pin|otp|secret(?:[\s_-]?key)?|"
            r"client[\s_-]?secret|api[\s_-]?key|access[\s_-]?token|refresh[\s_-]?token|"
            r"auth[\s_-]?token|private[\s_-]?key|token)\b"
            r"(?:\s+(?:for|of|to)\s+[^\s:=]{1,32}(?:\s+[^\s:=]{1,32}){0,3})?"
            r"\s*(?:is|=|:)\s*\S+"
        ),
    ),
    (
        "credential assignment",
        re.compile(
            r"(?im)^\s*(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|private[_-]?key)\s*[:=]\s*\S{6,}"
        ),
    ),
)


def looks_like_secret(text: str) -> str | None:
    """Return a short reason if ``text`` appears to contain a raw secret/token/key, else None."""
    if not text:
        return None
    if redact(text) != text:
        return "API key, auth header, or JWT token"
    for label, pattern in _EXTRA_SECRET_PATTERNS:
        if pattern.search(text):
            return label
    return None


class SkillValidationError(ValueError):
    """Raised when a compiled skill fails schema, op, secret, size, or path validation."""


# ---------------------------------------------------------------------------
# Filesystem & Secret Safety Helpers
# ---------------------------------------------------------------------------


def _is_symlink_or_junction(path: Path) -> bool:
    """Return True if ``path`` is a POSIX symlink, Windows symlink, or NTFS junction."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None:
        try:
            if is_junction(path):
                return True
        except OSError:
            return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
        return True
    return False


def _validate_undo_path(raw: str, *, require_ooxml: bool = False) -> tuple[Path | None, str]:
    """Validate an undo filesystem path against traversal, symlinks/junctions, and sensitive dirs."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "Refused: undo path must be a non-empty string"
    if "\x00" in raw:
        return None, "Refused: null byte in undo path"
    if ".." in re.split(r"[/\\]+", raw):
        return None, f"Refused: parent traversal '..' in undo path: {raw!r}"

    p = Path(raw)
    if not p.is_absolute():
        return None, f"Refused: undo path must be absolute: {raw!r}"
    if ".." in p.parts:
        return None, f"Refused: parent traversal '..' in undo path: {raw!r}"

    low_parts = [part.lower() for part in p.parts]
    for idx, part_low in enumerate(low_parts):
        if (
            part_low == "appdata"
            and idx + 2 < len(low_parts)
            and low_parts[idx + 1] == "local"
            and low_parts[idx + 2] == "temp"
        ):
            continue
        if part_low in SENSITIVE_DIR_NAMES:
            return None, f"Refused: sensitive directory {p.parts[idx]!r} in undo path"

    # Walk path and EVERY ancestor up to filesystem root rejecting symlinks / NTFS junctions
    cur = p
    while True:
        if _is_symlink_or_junction(cur):
            return None, f"Refused: symlink or junction in undo path ancestor: {cur}"
        parent = cur.parent
        if parent == cur:
            break
        cur = parent

    if require_ooxml and p.suffix.lower() not in _OOXML_EXTENSIONS:
        return None, f"Refused: ooxml_edit undo target must be .docx/.xlsx/.pptx, got {p.suffix!r}"

    return p, ""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def validate_skill_id(skill_id: str) -> str:
    """Validate strict skill slug (`[a-z0-9][a-z0-9_-]{0,63}`), rejecting traversal."""
    if not isinstance(skill_id, str) or not SKILL_ID_RE.fullmatch(skill_id):
        raise SkillValidationError(f"Invalid skill_id {skill_id!r}: must match ^[a-z0-9][a-z0-9_-]{{0,63}}$")
    return skill_id


def _reject_secret(value: str, field_name: str) -> None:
    if not value:
        return
    reason = looks_like_secret(value)
    if reason is not None:
        raise SkillValidationError(f"Refused to store sensitive {reason} in compiled skill field {field_name!r}")


def _normalize_control_type(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, int) and not isinstance(raw, bool):
        return win_uia.CONTROL_TYPE_ROLES.get(raw, "").lower()
    s = str(raw).strip().lower()
    if s.startswith("ax") and len(s) > 2:
        s = s[2:]
    if s.endswith("controltype"):
        s = s[: -len("controltype")].strip()
    if s.endswith("control"):
        s = s[: -len("control")].strip()
    return _CONTROL_TYPE_ALIASES.get(s, s)


def _is_element_sensitive(el: Mapping[str, Any] | None, *, default_edit: bool = False) -> bool:
    if not el:
        return False
    raw_ct = el.get("control_type")
    ct: int | None = None
    role = str(el.get("role") or "").strip()
    if isinstance(raw_ct, int) and not isinstance(raw_ct, bool):
        ct = raw_ct
        if not role:
            role = win_uia.CONTROL_TYPE_ROLES.get(ct, "")
    elif isinstance(raw_ct, str) and raw_ct.strip() and not role:
        role = raw_ct.strip()
    if default_edit:
        # For fill_field, ALWAYS treat the target as a text input so SENSITIVE_FIELD_RE
        # runs regardless of role (e.g., Electron/WebView2 role="custom", name="Password").
        role = "edit"

    name_parts = [str(el.get(k) or "") for k in ("name", "title", "label", "placeholder") if el.get(k)]
    aid_parts = [str(el.get(k) or "") for k in ("automation_id", "id") if el.get(k)]
    return win_uia.is_sensitive_element(
        is_password=bool(el.get("is_password", False)),
        control_type=ct,
        role=role,
        name=" ".join(name_parts).strip(),
        label=str(el.get("label") or ""),
        placeholder=str(el.get("placeholder") or ""),
        automation_id=" ".join(aid_parts).strip(),
        help_text=str(el.get("help_text") or ""),
        hwnd=int(el.get("hwnd") or 0),
        win32_style=int(el.get("win32_style") or 0),
        password_char=int(el.get("password_char") or 0),
        msaa_state=int(el.get("msaa_state") or 0),
    )


async def _maybe_await(val: Any) -> Any:
    if inspect.isawaitable(val):
        return await val
    return val


# ---------------------------------------------------------------------------
# Declarative Compiled UIA Skill Data Structures
# ---------------------------------------------------------------------------


@dataclass
class SkillLocator:
    """Declarative UIA element locator (never raw screen coordinates)."""

    automation_id: str = ""
    control_type: str = ""
    name: str = ""
    role: str = ""
    class_name: str = ""

    def __post_init__(self) -> None:
        for attr in ("automation_id", "control_type", "name", "role", "class_name"):
            val = getattr(self, attr)
            if not isinstance(val, str):
                raise SkillValidationError(f"SkillLocator.{attr} must be a string")
            if "\x00" in val or len(val) > 256:
                raise SkillValidationError(f"SkillLocator.{attr} contains invalid characters or exceeds 256 chars")
            setattr(self, attr, val.strip())

    def is_empty(self) -> bool:
        return not (self.automation_id or self.control_type or self.name or self.role or self.class_name)

    def effective_control_type(self) -> str:
        return _normalize_control_type(self.control_type or self.role)

    def to_dict(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for k in ("automation_id", "control_type", "name", "role", "class_name"):
            v = getattr(self, k)
            if v:
                out[k] = v
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillLocator:
        if not isinstance(data, Mapping):
            raise SkillValidationError("locator must be an object")
        unknown = set(data.keys()) - _ALLOWED_LOCATOR_KEYS
        if unknown:
            raise SkillValidationError(f"Disallowed locator fields: {sorted(unknown)}")
        return cls(
            automation_id=data.get("automation_id", ""),
            control_type=data.get("control_type", ""),
            name=data.get("name", ""),
            role=data.get("role", ""),
            class_name=data.get("class_name", ""),
        )


@dataclass
class SkillStep:
    """Single declarative UIA step restricted strictly to ``ALLOWED_SKILL_OPS``."""

    op: str
    locator: SkillLocator | None = None
    value: str = ""
    keys: str = ""
    ms: int = 0
    clear: bool = True
    submit: bool = False
    risk: str = "low"
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.op, str) or self.op not in ALLOWED_SKILL_OPS:
            raise SkillValidationError(f"Disallowed skill op {self.op!r}; allowed ops: {sorted(ALLOWED_SKILL_OPS)}")
        if isinstance(self.locator, Mapping):
            self.locator = SkillLocator.from_dict(self.locator)
        elif self.locator is not None and not isinstance(self.locator, SkillLocator):
            raise SkillValidationError("SkillStep.locator must be a SkillLocator or None")
        if self.op in OPS_REQUIRING_TARGET and (self.locator is None or self.locator.is_empty()):
            raise SkillValidationError(f"Skill op {self.op!r} requires a non-empty SkillLocator")

        if not isinstance(self.value, str) or "\x00" in self.value:
            raise SkillValidationError("SkillStep.value must be a string without null bytes")
        if not isinstance(self.keys, str) or "\x00" in self.keys:
            raise SkillValidationError("SkillStep.keys must be a string without null bytes")
        if not isinstance(self.description, str) or "\x00" in self.description:
            raise SkillValidationError("SkillStep.description must be a string without null bytes")
        if isinstance(self.ms, bool) or not isinstance(self.ms, int) or not (0 <= self.ms <= MAX_WAIT_MS):
            raise SkillValidationError(f"SkillStep.ms must be an int in 0..{MAX_WAIT_MS}")
        if not isinstance(self.clear, bool) or not isinstance(self.submit, bool):
            raise SkillValidationError("SkillStep.clear and SkillStep.submit must be booleans")
        if not isinstance(self.risk, str) or self.risk not in ALLOWED_STEP_RISKS:
            raise SkillValidationError(f"Invalid step risk {self.risk!r}; allowed: {sorted(ALLOWED_STEP_RISKS)}")
        if self.op == "press" and not self.keys.strip():
            raise SkillValidationError("Skill op 'press' requires non-empty keys")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"op": self.op}
        if self.locator is not None and not self.locator.is_empty():
            out["locator"] = self.locator.to_dict()
        if self.value:
            out["value"] = self.value
        if self.keys:
            out["keys"] = self.keys
        if self.ms:
            out["ms"] = self.ms
        if self.op == "fill_field":
            out["clear"] = self.clear
            out["submit"] = self.submit
        if self.risk != "low":
            out["risk"] = self.risk
        if self.description:
            out["description"] = self.description
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillStep:
        if not isinstance(data, Mapping):
            raise SkillValidationError("Each skill step must be an object")
        unknown = set(data.keys()) - _ALLOWED_STEP_KEYS
        if unknown:
            raise SkillValidationError(f"Disallowed step fields: {sorted(unknown)}")
        if "op" not in data:
            raise SkillValidationError("Skill step is missing required field 'op'")
        raw_loc = data.get("locator")
        locator = SkillLocator.from_dict(raw_loc) if raw_loc is not None else None
        return cls(
            op=data["op"],
            locator=locator,
            value=data.get("value", ""),
            keys=data.get("keys", ""),
            ms=data.get("ms", 0),
            clear=data.get("clear", True),
            submit=data.get("submit", False),
            risk=data.get("risk", "low"),
            description=data.get("description", ""),
        )


@dataclass
class CompiledSkill:
    """Validated declarative UIA skill (schema ``"simmy.skill.v1"``)."""

    skill_id: str
    name: str
    steps: list[SkillStep]
    schema: str = SKILL_SCHEMA_VERSION
    app: str = ""
    description: str = ""
    created_at: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        if self.schema != SKILL_SCHEMA_VERSION:
            raise SkillValidationError(f"Unsupported skill schema {self.schema!r}; expected {SKILL_SCHEMA_VERSION!r}")
        validate_skill_id(self.skill_id)
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 160:
            raise SkillValidationError("CompiledSkill.name must be a non-empty string (<= 160 chars)")
        if not isinstance(self.app, str) or len(self.app) > 120:
            raise SkillValidationError("CompiledSkill.app must be a string (<= 120 chars)")
        if not isinstance(self.description, str) or len(self.description) > 500:
            raise SkillValidationError("CompiledSkill.description must be a string (<= 500 chars)")
        if not isinstance(self.steps, list) or not (1 <= len(self.steps) <= MAX_SKILL_STEPS):
            raise SkillValidationError(f"CompiledSkill.steps must contain 1..{MAX_SKILL_STEPS} steps")

        validated_steps: list[SkillStep] = []
        for step in self.steps:
            if isinstance(step, SkillStep):
                validated_steps.append(step)
            elif isinstance(step, Mapping):
                validated_steps.append(SkillStep.from_dict(step))
            else:
                raise SkillValidationError("CompiledSkill.steps entries must be SkillStep objects")
        self.steps = validated_steps

    def check_no_secrets(self) -> None:
        _reject_secret(self.name, "name")
        _reject_secret(self.app, "app")
        _reject_secret(self.description, "description")
        for idx, step in enumerate(self.steps):
            _reject_secret(step.value, f"steps[{idx}].value")
            _reject_secret(step.keys, f"steps[{idx}].keys")
            _reject_secret(step.description, f"steps[{idx}].description")
            if step.locator is not None:
                _reject_secret(step.locator.name, f"steps[{idx}].locator.name")
                _reject_secret(step.locator.automation_id, f"steps[{idx}].locator.automation_id")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "skill_id": self.skill_id,
            "name": self.name,
            "app": self.app,
            "description": self.description,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "steps": [s.to_dict() for s in self.steps],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompiledSkill:
        if not isinstance(data, Mapping):
            raise SkillValidationError("Compiled skill JSON must be an object")
        unknown = set(data.keys()) - _ALLOWED_SKILL_KEYS
        if unknown:
            raise SkillValidationError(f"Disallowed skill fields: {sorted(unknown)}")
        for req in ("schema", "skill_id", "name", "steps"):
            if req not in data:
                raise SkillValidationError(f"Compiled skill is missing required field {req!r}")
        raw_steps = data["steps"]
        if not isinstance(raw_steps, list):
            raise SkillValidationError("Compiled skill 'steps' must be a list")
        steps = [SkillStep.from_dict(item) for item in raw_steps]
        return cls(
            schema=data["schema"],
            skill_id=data["skill_id"],
            name=data["name"],
            app=data.get("app", ""),
            description=data.get("description", ""),
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
            steps=steps,
        )


@dataclass
class SkillReplayResult:
    """Structured outcome of a deterministic compiled UIA skill replay."""

    ok: bool
    skill_id: str
    steps_total: int
    steps_executed: int
    gemini_calls: int = 0
    tokens_used: int = 0
    healed_steps: list[int] = field(default_factory=list)
    step_results: list[dict[str, Any]] = field(default_factory=list)
    blocked_reason: str = ""
    blocked_step: int | None = None
    error: str = ""
    elapsed_ms: float = 0.0


# ---------------------------------------------------------------------------
# Deterministic UIA Selector Matching
# ---------------------------------------------------------------------------


def _element_automation_id(el: Mapping[str, Any]) -> str:
    return str(el.get("automation_id") or el.get("id") or "").strip()


def _element_control_type(el: Mapping[str, Any]) -> str:
    raw = el.get("control_type")
    if raw is not None and raw != "":
        norm = _normalize_control_type(raw)
        if norm:
            return norm
    return _normalize_control_type(el.get("role"))


def _element_names(el: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    for k in ("name", "title", "label", "placeholder"):
        val = el.get(k)
        if isinstance(val, str) and val.strip():
            s = val.strip()
            if s not in names:
                names.append(s)
    return names


def _locator_from_element(el: Mapping[str, Any]) -> SkillLocator:
    names = _element_names(el)
    return SkillLocator(
        automation_id=_element_automation_id(el)[:256],
        control_type=_element_control_type(el)[:64],
        name=(names[0] if names else "")[:256],
        class_name=str(el.get("class_name") or "").strip()[:128],
    )


def match_locator(
    locator: SkillLocator,
    elements: Sequence[dict[str, Any]],
) -> dict[str, Any] | None:
    """Deterministic UIA selector matching without LLM calls.

    Precedence:
    1. Exact ``automation_id`` (preferring matching ``control_type`` if given).
    2. ``control_type`` + exact ``name`` (case-sensitive then case-insensitive).
    3. Exact ``name`` (when ``control_type`` is unspecified or element lacks it).
    4. Substring ``name`` (preferring matching ``control_type``).
    5. Exact ``class_name`` + ``control_type`` (only when neither id nor name is set).
    """
    if locator.is_empty() or not elements:
        return None

    loc_aid = locator.automation_id
    loc_ct = locator.effective_control_type()
    loc_name = locator.name
    loc_name_cf = loc_name.casefold()
    loc_cls = locator.class_name

    # Tier 1: Exact automation_id
    if loc_aid:
        aid_matches = [el for el in elements if isinstance(el, Mapping) and _element_automation_id(el) == loc_aid]
        if aid_matches:
            if loc_ct:
                for el in aid_matches:
                    if _element_control_type(el) == loc_ct:
                        return el
            return aid_matches[0]

    # Tier 2: control_type + exact name
    if loc_name:
        if loc_ct:
            for el in elements:
                if not isinstance(el, Mapping):
                    continue
                if _element_control_type(el) == loc_ct and any(n == loc_name for n in _element_names(el)):
                    return el
            for el in elements:
                if not isinstance(el, Mapping):
                    continue
                if _element_control_type(el) == loc_ct and any(n.casefold() == loc_name_cf for n in _element_names(el)):
                    return el

        # Tier 3: exact name (respecting control_type if element specifies one)
        for el in elements:
            if not isinstance(el, Mapping):
                continue
            el_ct = _element_control_type(el)
            if loc_ct and el_ct and el_ct != loc_ct:
                continue
            if any(n == loc_name for n in _element_names(el)):
                return el
        for el in elements:
            if not isinstance(el, Mapping):
                continue
            el_ct = _element_control_type(el)
            if loc_ct and el_ct and el_ct != loc_ct:
                continue
            if any(n.casefold() == loc_name_cf for n in _element_names(el)):
                return el

        # Tier 4: substring name (matching control_type first, then compatible elements)
        if loc_ct:
            for el in elements:
                if not isinstance(el, Mapping):
                    continue
                if _element_control_type(el) == loc_ct and any(loc_name_cf in n.casefold() for n in _element_names(el)):
                    return el
        for el in elements:
            if not isinstance(el, Mapping):
                continue
            el_ct = _element_control_type(el)
            if loc_ct and el_ct and el_ct != loc_ct:
                continue
            if any(loc_name_cf in n.casefold() for n in _element_names(el)):
                return el

    # Tier 5: class_name fallback (only if neither automation_id nor name was specified)
    if loc_cls and not loc_aid and not loc_name:
        for el in elements:
            if not isinstance(el, Mapping):
                continue
            el_cls = str(el.get("class_name") or "").strip()
            el_ct = _element_control_type(el)
            if el_cls == loc_cls and (not loc_ct or not el_ct or el_ct == loc_ct):
                return el

    return None


# ---------------------------------------------------------------------------
# Canonical Command Builder & Guard Helpers for Replay
# ---------------------------------------------------------------------------


def _parse_skill_combo(keys_str: str, *, platform: str = "windows") -> list[str] | None:
    """Parse a key combo, normalizing Windows literal ``delete`` to ``forwarddelete`` on all OSes."""
    cleaned = keys_str.replace(" ", "")
    if not cleaned:
        return None
    if platform == "windows":
        parts = cleaned.split("+")
        if parts and parts[-1] == "" and cleaned.endswith("++"):
            parts = parts[:-2] + ["+"]
        norm_parts = ["forwarddelete" if p.lower() == "delete" else p for p in parts]
        cleaned = "+".join(norm_parts)
    return parse_combo(cleaned)


def _build_canonical_command(
    step: SkillStep,
    matched_el: Mapping[str, Any] | None,
    *,
    platform: str = "windows",
) -> tuple[Command | None, str]:
    """Translate a declarative ``SkillStep`` into a canonical ``Command`` for ``SafetyGate.rule_check``."""
    el_dict = dict(matched_el) if matched_el is not None else {}
    if step.op == "fill_field":
        line = f"type #1 {quote(step.value)}"
        return Command("el_type", {"el": 1, "element": el_dict, "text": step.value}, line), ""
    if step.op == "press":
        combo = _parse_skill_combo(step.keys, platform=platform)
        if combo is None:
            return None, f"Invalid key combination in skill step: {step.keys!r}"
        line = f"press {'+'.join(combo)}"
        return Command("press", {"keys": combo}, line), ""
    if step.op == "wait":
        return Command("wait", {"ms": step.ms}, f"wait {step.ms}"), ""
    # invoke, click, toggle, select -> element press
    return Command("el_press", {"el": 1, "element": el_dict}, "press #1"), ""


def _risky_target_label(
    step: SkillStep,
    matched_el: Mapping[str, Any] | None,
    *,
    extra_locator: SkillLocator | None = None,
) -> str | None:
    """Return the first risky target label found on locator(s) or matched element, else None."""
    candidates: list[str] = []
    for loc in (step.locator, extra_locator):
        if loc is not None:
            if loc.name:
                candidates.append(loc.name)
            if loc.automation_id:
                candidates.append(loc.automation_id)
    if matched_el is not None:
        for key in ("name", "title", "label", "id", "automation_id"):
            val = matched_el.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
    for raw in candidates:
        if risky(raw):
            return raw
        split = _IDENT_SEP_RE.sub(" ", _CAMEL_WORD_RE.sub(r"\1 \2", _CAMEL_ACRONYM_RE.sub(r"\1 \2", raw)))
        if split != raw and risky(split):
            return raw
    return None


def _build_negation_args(step: SkillStep) -> dict[str, Any]:
    target_name = step.locator.name if step.locator is not None else ""
    if step.op == "fill_field":
        return {
            "target": target_name,
            "text": step.value,
            "value": step.value,
            "clear": step.clear,
            "submit": step.submit,
        }
    if step.op == "press":
        return {"keys": step.keys, "key": step.keys}
    if step.op == "wait":
        return {"ms": step.ms}
    args: dict[str, Any] = {"target": target_name}
    if step.locator is not None and step.locator.automation_id:
        args["automation_id"] = step.locator.automation_id
    return args


async def _invoke_confirm_fn(
    confirm_fn: Callable[..., Any] | None,
    step: SkillStep,
    reason: str,
    cmd: Command,
) -> bool:
    if confirm_fn is None:
        return False
    try:
        sig = inspect.signature(confirm_fn)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        if has_varargs or len(params) >= 2:
            res = await _maybe_await(confirm_fn(step, reason))
        elif len(params) == 1:
            res = await _maybe_await(confirm_fn(reason))
        else:
            res = await _maybe_await(confirm_fn())
        return bool(res)
    except Exception:
        return False


async def _invoke_execute_step_fn(
    execute_step_fn: Callable[..., Any],
    step: SkillStep,
    matched_el: dict[str, Any] | None,
    *,
    confirmed: bool = False,
) -> Any:
    """Invoke ``execute_step_fn``, forwarding ``confirmed`` when accepted by its signature."""
    try:
        sig = inspect.signature(execute_step_fn)
    except (TypeError, ValueError):
        return await _maybe_await(execute_step_fn(step, matched_el))

    params = sig.parameters
    if "confirmed" in params:
        p = params["confirmed"]
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
            return await _maybe_await(execute_step_fn(step, matched_el, confirmed=confirmed))
        return await _maybe_await(execute_step_fn(step, matched_el, confirmed))
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_varkw:
        return await _maybe_await(execute_step_fn(step, matched_el, confirmed=confirmed))
    pos_params = [
        p
        for p in params.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(pos_params) >= 3:
        return await _maybe_await(execute_step_fn(step, matched_el, confirmed))
    return await _maybe_await(execute_step_fn(step, matched_el))


async def _invoke_elements_fn(elements_fn: Callable[..., Any], step: SkillStep) -> list[dict[str, Any]]:
    sig = inspect.signature(elements_fn)
    params = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if params or has_varargs:
        raw = await _maybe_await(elements_fn(step))
    else:
        raw = await _maybe_await(elements_fn())
    if not raw:
        return []
    return [dict(el) for el in raw if isinstance(el, Mapping)]


# ---------------------------------------------------------------------------
# CompiledSkillEngine (Storage + 0-Token Replay + Track-A Self-Heal on Miss)
# ---------------------------------------------------------------------------


class CompiledSkillEngine:
    """Secure storage and deterministic 0-token replay engine for compiled UIA skills."""

    def __init__(self, skills_root: Path | None = None) -> None:
        self.skills_root: Path = Path(skills_root) if skills_root is not None else win_cred.skills_dir()

    def _skill_path(self, skill_id: str) -> Path:
        slug = validate_skill_id(skill_id)
        if _is_symlink_or_junction(self.skills_root):
            raise SkillValidationError("Refused: skills root directory is a symlink or junction")
        root_resolved = self.skills_root.resolve(strict=False)
        target = self.skills_root / f"{slug}.json"
        if _is_symlink_or_junction(target):
            raise SkillValidationError(f"Refused: skill file {slug!r} is a symlink or junction")
        target_resolved = target.resolve(strict=False)
        if not target_resolved.is_relative_to(root_resolved) or target_resolved.parent != root_resolved:
            raise SkillValidationError(f"Refused: skill path escapes skills root for {slug!r}")
        return target

    def save_skill(self, skill: CompiledSkill) -> Path:
        """Validate, secret-check, and atomically persist ``skill`` (<= 64 KB)."""
        if not isinstance(skill, CompiledSkill):
            raise SkillValidationError("save_skill requires a CompiledSkill instance")
        skill.check_no_secrets()

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not skill.created_at:
            skill.created_at = now_iso
        skill.updated_at = now_iso

        payload = json.dumps(skill.to_dict(), indent=2, ensure_ascii=False) + "\n"
        raw_bytes = payload.encode("utf-8")
        if len(raw_bytes) > MAX_SKILL_BYTES:
            raise SkillValidationError(
                f"Skill {skill.skill_id!r} exceeds maximum allowed size of {MAX_SKILL_BYTES} bytes"
            )

        target = self._skill_path(skill.skill_id)
        self.skills_root.mkdir(parents=True, exist_ok=True)
        # Re-verify after mkdir to eliminate symlink races
        target = self._skill_path(skill.skill_id)

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{skill.skill_id}.",
            suffix=".tmp",
            dir=str(self.skills_root),
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw_bytes)
                fh.flush()
                with contextlib.suppress(OSError):
                    os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
        return target

    def load_skill(self, skill_id: str) -> CompiledSkill:
        """Load and strictly validate a saved compiled skill JSON file (<= 64 KB)."""
        target = self._skill_path(skill_id)
        if not target.exists():
            raise FileNotFoundError(f"Compiled skill not found: {skill_id!r}")
        if _is_symlink_or_junction(target) or not target.is_file():
            raise SkillValidationError(f"Refused: skill {skill_id!r} is not a regular file")
        st = os.lstat(target)
        if st.st_size > MAX_SKILL_BYTES:
            raise SkillValidationError(
                f"Refused: skill file {skill_id!r} exceeds {MAX_SKILL_BYTES} bytes ({st.st_size} bytes)"
            )
        with target.open("rb") as fh:
            raw = fh.read(MAX_SKILL_BYTES + 1)
        if len(raw) > MAX_SKILL_BYTES:
            raise SkillValidationError(f"Refused: skill file {skill_id!r} exceeds {MAX_SKILL_BYTES} bytes")
        try:
            parsed = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise SkillValidationError(f"Corrupt skill JSON for {skill_id!r}: {exc}") from exc

        skill = CompiledSkill.from_dict(parsed)
        if skill.skill_id != skill_id:
            raise SkillValidationError(f"Skill ID mismatch: filename {skill_id!r} != payload {skill.skill_id!r}")
        skill.check_no_secrets()
        return skill

    def list_skills(self) -> list[CompiledSkill]:
        """Return all valid compiled skills stored under ``skills_root``."""
        if not self.skills_root.exists() or _is_symlink_or_junction(self.skills_root):
            return []
        if not self.skills_root.is_dir():
            return []
        out: list[CompiledSkill] = []
        for entry in sorted(self.skills_root.iterdir(), key=lambda p: p.name):
            if entry.suffix != ".json" or _is_symlink_or_junction(entry):
                continue
            slug = entry.stem
            if not SKILL_ID_RE.fullmatch(slug):
                continue
            try:
                out.append(self.load_skill(slug))
            except (SkillValidationError, OSError):
                continue
        return out

    def delete_skill(self, skill_id: str) -> bool:
        """Delete a saved compiled skill by slug. Returns True if removed."""
        target = self._skill_path(skill_id)
        if not target.exists():
            return False
        if _is_symlink_or_junction(target):
            raise SkillValidationError(f"Refused: skill file {skill_id!r} is a symlink or junction")
        target.unlink()
        return True

    async def replay(
        self,
        skill: CompiledSkill,
        *,
        elements_fn: Callable[..., Any],
        execute_step_fn: Callable[..., Any],
        safety_gate: SafetyGate | None = None,
        negation_lock: NegationLock | None = None,
        self_heal_fn: Callable[..., Any] | None = None,
        confirm_fn: Callable[..., Any] | None = None,
    ) -> SkillReplayResult:
        """Deterministically replay ``skill`` at 0 Gemini tokens when all locators match.

        Every single step is checked unconditionally against:
        1. ``SafetyGate.rule_check(cmd)`` (deny aborts; confirm / ``step.risk == 'confirm'``
           requires explicit approval from ``confirm_fn``, failing closed if None/False).
        2. ``NegationLock.check_action(step.op, step_args, target_element=matched_el)``.
        3. ``win_uia.is_sensitive_element(...)`` (password/secret field refusal).
        4. Track A ``self_heal_fn`` escalation ONLY when a required locator misses,
           followed by full re-verification of guards (1)-(3) on the healed element.
        """
        t0 = time.perf_counter()
        if not isinstance(skill, CompiledSkill):
            raise SkillValidationError("replay requires a CompiledSkill instance")

        gate = safety_gate if safety_gate is not None else SafetyGate(platform="windows")
        steps_total = len(skill.steps)
        steps_executed = 0
        gemini_calls = 0
        healed_steps: list[int] = []
        step_results: list[dict[str, Any]] = []

        def _finish(
            *,
            ok: bool,
            blocked_reason: str = "",
            blocked_step: int | None = None,
            error: str = "",
        ) -> SkillReplayResult:
            return SkillReplayResult(
                ok=ok,
                skill_id=skill.skill_id,
                steps_total=steps_total,
                steps_executed=steps_executed,
                gemini_calls=gemini_calls,
                tokens_used=0 if gemini_calls == 0 else gemini_calls,
                healed_steps=healed_steps,
                step_results=step_results,
                blocked_reason=blocked_reason,
                blocked_step=blocked_step,
                error=error,
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

        async def _check_guards(
            step: SkillStep,
            matched_el: dict[str, Any] | None,
            *,
            extra_locator: SkillLocator | None = None,
            skip_confirm: bool = False,
        ) -> tuple[str | None, bool]:
            # Unconditional hard blocks FIRST (cannot be bypassed by user confirmation):
            # 1a. Secret check on fill_field value even for in-memory skills
            if step.op == "fill_field" and step.value:
                sec_reason = looks_like_secret(step.value)
                if sec_reason is not None:
                    return f"Refused to type sensitive {sec_reason} in skill replay", False

            # 1b. SafetyGate.rule_check hard deny
            cmd, cmd_err = _build_canonical_command(step, matched_el, platform=gate.platform)
            if cmd is None:
                return cmd_err or "Invalid canonical command", False

            verdict = gate.rule_check(cmd)
            if verdict is not None and verdict.action == "deny":
                return f"Blocked by SafetyGate: {verdict.reason or 'denied'}", False

            # 2. NegationLock hard refusal
            if negation_lock is not None:
                step_args = _build_negation_args(step)
                lock_reason = negation_lock.check_action(step.op, step_args, target_element=matched_el)
                if lock_reason:
                    return lock_reason, False

            # 3. Password / sensitive UIA field unconditional refusal
            if matched_el is not None and _is_element_sensitive(matched_el, default_edit=(step.op == "fill_field")):
                return "Blocked: target UIA element is a password or sensitive credential field", False

            # 4. Full SafetyGate confirmation floor:
            #    - SafetyGate rule_check confirm verdict
            #    - explicit step.risk == "confirm"
            #    - gate.confirm_every_action == True
            #    - gate.confirmations == True AND risky(label) on locator / matched element
            confirm_every = bool(getattr(gate, "confirm_every_action", False))
            confirmations_on = bool(getattr(gate, "confirmations", True))
            risky_label = (
                _risky_target_label(step, matched_el, extra_locator=extra_locator) if confirmations_on else None
            )

            confirm_reason = ""
            if verdict is not None and verdict.action == "confirm":
                confirm_reason = verdict.reason or f"SafetyGate requires confirmation for {step.op!r}"
            elif step.risk == "confirm":
                confirm_reason = f"Skill step {step.op!r} requires user confirmation"
            elif confirm_every:
                confirm_reason = f"confirm_every_action requires confirmation for {step.op!r}"
            elif risky_label is not None:
                confirm_reason = f"Risky target {risky_label!r} requires user confirmation"

            if confirm_reason and not skip_confirm:
                approved = await _invoke_confirm_fn(confirm_fn, step, confirm_reason, cmd)
                if not approved:
                    return f"Confirmation required and denied: {confirm_reason}", False
                return None, True

            return None, False

        for idx, step in enumerate(skill.steps):
            if step.op not in ALLOWED_SKILL_OPS:
                return _finish(
                    ok=False,
                    blocked_reason=f"Disallowed op {step.op!r}",
                    blocked_step=idx,
                )

            # Pre-check step-intrinsic secret / SafetyGate deny / NegationLock BEFORE
            # touching UIA elements or spending any self-heal Gemini call.
            if step.op == "fill_field" and step.value:
                pre_sec = looks_like_secret(step.value)
                if pre_sec is not None:
                    return _finish(
                        ok=False,
                        blocked_reason=f"Refused to type sensitive {pre_sec} in skill replay",
                        blocked_step=idx,
                    )

            pre_cmd, pre_err = _build_canonical_command(step, None, platform=gate.platform)
            if pre_cmd is None:
                return _finish(ok=False, blocked_reason=pre_err, blocked_step=idx)
            pre_verdict = gate.rule_check(pre_cmd)
            if pre_verdict is not None and pre_verdict.action == "deny":
                return _finish(
                    ok=False,
                    blocked_reason=f"Blocked by SafetyGate: {pre_verdict.reason or 'denied'}",
                    blocked_step=idx,
                )
            if negation_lock is not None:
                pre_lock_reason = negation_lock.check_action(
                    step.op,
                    _build_negation_args(step),
                    target_element=None,
                )
                if pre_lock_reason:
                    return _finish(ok=False, blocked_reason=pre_lock_reason, blocked_step=idx)

            matched_el: dict[str, Any] | None = None
            new_locator: SkillLocator | None = None
            healed = False

            if step.op in OPS_REQUIRING_TARGET:
                if step.locator is None or step.locator.is_empty():
                    return _finish(
                        ok=False,
                        error=f"Step {idx} ({step.op}) has no locator",
                        blocked_step=idx,
                    )
                elements = await _invoke_elements_fn(elements_fn, step)
                matched_el = match_locator(step.locator, elements)

                # 4. Track A self-heal escalation ONLY on selector miss
                if matched_el is None:
                    if self_heal_fn is None:
                        return _finish(
                            ok=False,
                            error=f"Step {idx} locator miss for {step.locator.to_dict()} and no self_heal_fn",
                            blocked_step=idx,
                        )
                    # Filter out sensitive/password elements BEFORE exposing UIA tree to self_heal_fn
                    safe_elements = [
                        el for el in elements if not _is_element_sensitive(el, default_edit=(step.op == "fill_field"))
                    ]
                    gemini_calls += 1
                    try:
                        heal_out = await _maybe_await(self_heal_fn(skill, idx, step, safe_elements))
                    except Exception as exc:
                        return _finish(
                            ok=False,
                            error=f"Step {idx} self-heal failed: {exc}",
                            blocked_step=idx,
                        )

                    if isinstance(heal_out, SkillLocator):
                        new_locator = heal_out
                        matched_el = match_locator(new_locator, elements)
                    elif isinstance(heal_out, tuple) and len(heal_out) == 2:
                        first, second = heal_out
                        if isinstance(first, Mapping):
                            matched_el = dict(first)
                        if isinstance(second, SkillLocator):
                            new_locator = second
                        elif isinstance(second, Mapping):
                            new_locator = SkillLocator.from_dict(second)
                    elif isinstance(heal_out, Mapping):
                        if "element" in heal_out and isinstance(heal_out["element"], Mapping):
                            matched_el = dict(heal_out["element"])
                            if isinstance(heal_out.get("locator"), SkillLocator):
                                new_locator = heal_out["locator"]
                            elif isinstance(heal_out.get("locator"), Mapping):
                                new_locator = SkillLocator.from_dict(heal_out["locator"])
                        else:
                            matched_el = dict(heal_out)

                    if matched_el is None:
                        return _finish(
                            ok=False,
                            error=f"Step {idx} self-heal returned no matching element",
                            blocked_step=idx,
                        )

                    if new_locator is None:
                        new_locator = _locator_from_element(matched_el)
                    healed = True

            # Enforce ALL guards (SafetyGate + risk floor + confirm, NegationLock, password refusal)
            # Runs unconditionally on both normal matches and healed elements!
            blocked, step_confirmed = await _check_guards(step, matched_el, extra_locator=new_locator)
            if blocked is not None:
                return _finish(ok=False, blocked_reason=blocked, blocked_step=idx)

            # Persist healed locator in memory only AFTER guards pass, preserving new_locator from self_heal_fn
            if healed and matched_el is not None:
                cand_loc = (
                    new_locator
                    if (new_locator is not None and not new_locator.is_empty())
                    else _locator_from_element(matched_el)
                )
                if not cand_loc.is_empty():
                    step.locator = cand_loc
                healed_steps.append(idx)

            # Execute step (passing confirmed=True when approved via confirm_fn)
            try:
                exec_out = await _invoke_execute_step_fn(
                    execute_step_fn,
                    step,
                    matched_el,
                    confirmed=step_confirmed,
                )
            except Exception as exc:
                return _finish(
                    ok=False,
                    error=f"Step {idx} execution failed: {exc}",
                    blocked_step=idx,
                )

            if exec_out is False or (isinstance(exec_out, Mapping) and exec_out.get("ok") is False):
                err_msg = (
                    str(exec_out.get("error") or f"Step {idx} returned ok=False")
                    if isinstance(exec_out, Mapping)
                    else f"Step {idx} returned False"
                )
                return _finish(ok=False, error=err_msg, blocked_step=idx)

            steps_executed += 1
            step_results.append(
                {
                    "step": idx,
                    "op": step.op,
                    "ok": True,
                    "healed": healed,
                    "result": exec_out,
                }
            )

        return _finish(ok=True)


# ---------------------------------------------------------------------------
# 0-LLM LIFO Undo Stack
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UndoEntry:
    """Single deterministic inverse action entry (zero LLM tokens)."""

    kind: str
    payload: dict[str, Any]
    description: str = ""
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        if self.kind not in SUPPORTED_UNDO_KINDS:
            raise ValueError(f"Unsupported undo kind {self.kind!r}; supported: {sorted(SUPPORTED_UNDO_KINDS)}")
        if not isinstance(self.payload, dict):
            raise ValueError("UndoEntry.payload must be a dict")


@dataclass(frozen=True)
class UndoResult:
    """Result of executing an inverse undo entry (always ``tokens_used == 0``)."""

    ok: bool
    kind: str = ""
    description: str = ""
    tokens_used: int = 0
    error: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


def _win_restore_window_geometry(hwnd: int, rect: Sequence[int]) -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, "window_geometry restore is only available on Windows without a custom handler"
    from ctypes import wintypes

    x, y, w, h = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.ShowWindow(wintypes.HWND(hwnd), _SW_RESTORE)
    ok = bool(
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            None,
            x,
            y,
            w,
            h,
            _SWP_NOZORDER | _SWP_NOACTIVATE,
        )
    )
    if not ok:
        return False, f"SetWindowPos failed for hwnd={hwnd}"
    return True, ""


def _win_send_ctrl_z(hwnd: int) -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, "input_action Ctrl+Z undo is only available on Windows without a custom handler"
    from ctypes import wintypes

    from .act.windows import KEYEVENTF_KEYUP, _key_input, INPUT

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    if hwnd > 0:
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow(wintypes.HWND(hwnd))
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    vk_ctrl = 0x11
    vk_z = ord("Z")
    events = [
        _key_input(vk=vk_ctrl, flags=0),
        _key_input(vk=vk_z, flags=0),
        _key_input(vk=vk_z, flags=KEYEVENTF_KEYUP),
        _key_input(vk=vk_ctrl, flags=KEYEVENTF_KEYUP),
    ]
    arr = (INPUT * len(events))(*events)
    sent = int(user32.SendInput(len(events), arr, ctypes.sizeof(INPUT)))
    if sent != len(events):
        return False, f"SendInput sent {sent}/{len(events)} Ctrl+Z events"
    return True, ""


def _atomic_restore_file(backup_path: Path, target_path: Path) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".restore.tmp",
        dir=str(target_path.parent),
    )
    try:
        with os.fdopen(fd, "wb") as dst_fh, backup_path.open("rb") as src_fh:
            shutil.copyfileobj(src_fh, dst_fh)
            dst_fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(dst_fh.fileno())
        os.replace(tmp_name, target_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


class UndoStack:
    """Thread-safe bounded LIFO undo stack running strictly at 0 LLM tokens."""

    def __init__(
        self,
        max_entries: int = MAX_UNDO_ENTRIES,
        *,
        backup_roots: Sequence[Path | str] | None = None,
    ) -> None:
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.RLock()
        self._entries: deque[UndoEntry] = deque(maxlen=self.max_entries)
        self._backup_roots: tuple[Path, ...] = tuple(Path(r) for r in (backup_roots or ()))

    def _is_allowed_backup_path(self, backup_p: Path) -> bool:
        if any(part == ".simmy_backups" for part in backup_p.parent.parts):
            return True
        if self._backup_roots:
            resolved_bak = backup_p.resolve(strict=False)
            for root in self._backup_roots:
                try:
                    resolved_root = root.resolve(strict=False)
                except OSError:
                    continue
                if resolved_bak != resolved_root and resolved_bak.is_relative_to(resolved_root):
                    return True
        return False

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def push(self, entry: UndoEntry) -> bool:
        """Push an ``UndoEntry``. Refuses clipboard entries containing detected secrets."""
        if not isinstance(entry, UndoEntry):
            raise TypeError("UndoStack.push requires an UndoEntry instance")
        if entry.kind == "clipboard":
            prev_text = entry.payload.get("previous_text", "")
            if not isinstance(prev_text, str):
                return False
            if looks_like_secret(prev_text) is not None:
                return False
        with self._lock:
            self._entries.append(entry)
        return True

    def peek(self) -> UndoEntry | None:
        """Return the top entry without popping, or None if empty."""
        with self._lock:
            return self._entries[-1] if self._entries else None

    def list_entries(self) -> list[UndoEntry]:
        """Return all entries in LIFO order (most recent first)."""
        with self._lock:
            return list(reversed(self._entries))

    def clear(self) -> int:
        """Clear all undo entries and return the number removed."""
        with self._lock:
            n = len(self._entries)
            self._entries.clear()
            return n

    def undo_last(
        self,
        handlers: Mapping[str, Callable[..., Any]] | None = None,
    ) -> UndoResult:
        """Pop and execute the most recent inverse entry with ``tokens_used=0``."""
        with self._lock:
            if not self._entries:
                return UndoResult(ok=False, error="Undo stack is empty", tokens_used=0)
            entry = self._entries.pop()

        custom = handlers or {}
        kind = entry.kind
        payload = entry.payload
        desc = entry.description or f"Undo {kind}"

        try:
            if kind == "window_geometry":
                hwnd = int(payload["hwnd"])
                rect = payload["rect"]
                if not (isinstance(rect, (list, tuple)) and len(rect) == 4):
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error="window_geometry payload requires rect=[x, y, w, h]",
                    )
                rect_ints = [int(v) for v in rect]
                if rect_ints[2] <= 0 or rect_ints[3] <= 0:
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error="window_geometry width and height must be positive",
                    )
                if "window_geometry" in custom:
                    res = custom["window_geometry"](hwnd, rect_ints)
                    ok = res is not False
                    return UndoResult(
                        ok=ok,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error="" if ok else "window_geometry handler returned False",
                        detail={"hwnd": hwnd, "rect": rect_ints},
                    )
                ok, err = _win_restore_window_geometry(hwnd, rect_ints)
                return UndoResult(
                    ok=ok,
                    kind=kind,
                    description=desc,
                    tokens_used=0,
                    error=err,
                    detail={"hwnd": hwnd, "rect": rect_ints},
                )

            if kind == "clipboard":
                prev_text = payload.get("previous_text", "")
                if not isinstance(prev_text, str):
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error="clipboard payload requires string 'previous_text'",
                    )
                sec_reason = looks_like_secret(prev_text)
                if sec_reason is not None:
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=f"Refused to restore sensitive {sec_reason} to clipboard",
                    )
                if "clipboard" in custom:
                    res = custom["clipboard"](prev_text)
                    ok = res is not False
                    return UndoResult(
                        ok=ok,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error="" if ok else "clipboard handler returned False",
                        detail={"length": len(prev_text)},
                    )
                from .live.tools_win import clipboard_write

                cw = clipboard_write(prev_text)
                return UndoResult(
                    ok=bool(cw.get("ok")),
                    kind=kind,
                    description=desc,
                    tokens_used=0,
                    error=str(cw.get("error") or ""),
                    detail={"length": len(prev_text)},
                )

            if kind == "file_move":
                raw_src = str(payload["src"]) if isinstance(payload["src"], Path) else payload["src"]
                raw_dst = str(payload["dst"]) if isinstance(payload["dst"], Path) else payload["dst"]
                src, src_err = _validate_undo_path(raw_src)
                if src is None:
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=src_err,
                    )
                dst, dst_err = _validate_undo_path(raw_dst)
                if dst is None:
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=dst_err,
                    )
                if "file_move" in custom:
                    res = custom["file_move"](str(src), str(dst))
                    ok = res is not False
                    return UndoResult(
                        ok=ok,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error="" if ok else "file_move handler returned False",
                        detail={"src": str(src), "dst": str(dst)},
                    )
                if not dst.exists():
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=f"Destination does not exist: {dst}",
                    )
                if src.exists():
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=f"Refused to overwrite existing source path: {src}",
                    )
                src.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dst), str(src))
                return UndoResult(
                    ok=True,
                    kind=kind,
                    description=desc,
                    tokens_used=0,
                    detail={"src": str(src), "dst": str(dst)},
                )

            if kind == "file_rename":
                raw_old = str(payload["old_path"]) if isinstance(payload["old_path"], Path) else payload["old_path"]
                raw_new = str(payload["new_path"]) if isinstance(payload["new_path"], Path) else payload["new_path"]
                old_p, old_err = _validate_undo_path(raw_old)
                if old_p is None:
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=old_err,
                    )
                new_p, new_err = _validate_undo_path(raw_new)
                if new_p is None:
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=new_err,
                    )
                if old_p.parent != new_p.parent:
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=f"Refused: cross-directory file_rename undo ({new_p.parent} -> {old_p.parent})",
                    )
                if "file_rename" in custom:
                    res = custom["file_rename"](str(old_p), str(new_p))
                    ok = res is not False
                    return UndoResult(
                        ok=ok,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error="" if ok else "file_rename handler returned False",
                        detail={"old_path": str(old_p), "new_path": str(new_p)},
                    )
                if not new_p.exists():
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=f"Renamed path does not exist: {new_p}",
                    )
                if old_p.exists():
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=f"Refused to overwrite existing path: {old_p}",
                    )
                os.rename(new_p, old_p)
                return UndoResult(
                    ok=True,
                    kind=kind,
                    description=desc,
                    tokens_used=0,
                    detail={"old_path": str(old_p), "new_path": str(new_p)},
                )

            if kind == "file_mkdir":
                raw_dir = str(payload["path"]) if isinstance(payload["path"], Path) else payload["path"]
                dir_p, dir_err = _validate_undo_path(raw_dir)
                if dir_p is None:
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=dir_err,
                    )
                if "file_mkdir" in custom:
                    res = custom["file_mkdir"](str(dir_p))
                    ok = res is not False
                    return UndoResult(
                        ok=ok,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error="" if ok else "file_mkdir handler returned False",
                        detail={"path": str(dir_p)},
                    )
                if not dir_p.exists():
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=f"Directory does not exist: {dir_p}",
                    )
                if not dir_p.is_dir():
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=f"Path is not a directory: {dir_p}",
                    )
                try:
                    os.rmdir(dir_p)
                except OSError:
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=f"Refused: directory is not empty: {dir_p}",
                    )
                return UndoResult(
                    ok=True,
                    kind=kind,
                    description=desc,
                    tokens_used=0,
                    detail={"path": str(dir_p)},
                )

            if kind == "ooxml_edit":
                raw_target = str(payload["path"]) if isinstance(payload["path"], Path) else payload["path"]
                raw_backup = (
                    str(payload["backup_path"]) if isinstance(payload["backup_path"], Path) else payload["backup_path"]
                )
                target_p, target_err = _validate_undo_path(raw_target, require_ooxml=True)
                if target_p is None:
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=target_err,
                    )
                backup_p, backup_err = _validate_undo_path(raw_backup)
                if backup_p is None:
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=backup_err,
                    )
                if not self._is_allowed_backup_path(backup_p):
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=f"Refused: ooxml_edit backup must live inside .simmy_backups or a registered backup root: {backup_p}",
                    )
                if "ooxml_edit" in custom:
                    res = custom["ooxml_edit"](str(target_p), str(backup_p))
                    ok = res is not False
                    return UndoResult(
                        ok=ok,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error="" if ok else "ooxml_edit handler returned False",
                        detail={"path": str(target_p), "backup_path": str(backup_p)},
                    )
                if not backup_p.is_file():
                    return UndoResult(
                        ok=False,
                        kind=kind,
                        description=desc,
                        tokens_used=0,
                        error=f"Backup file not found: {backup_p}",
                    )
                expected_sha256 = payload.get("expected_sha256")
                if expected_sha256 is not None:
                    if not isinstance(expected_sha256, str) or not re.fullmatch(
                        r"[0-9a-fA-F]{64}", expected_sha256.strip()
                    ):
                        return UndoResult(
                            ok=False,
                            kind=kind,
                            description=desc,
                            tokens_used=0,
                            error="Refused: invalid expected_sha256 format in ooxml_edit undo",
                        )
                    actual_sha256 = _sha256_file(backup_p)
                    if actual_sha256.lower() != expected_sha256.strip().lower():
                        return UndoResult(
                            ok=False,
                            kind=kind,
                            description=desc,
                            tokens_used=0,
                            error="Refused: backup SHA-256 mismatch in ooxml_edit undo",
                        )
                _atomic_restore_file(backup_p, target_p)
                return UndoResult(
                    ok=True,
                    kind=kind,
                    description=desc,
                    tokens_used=0,
                    detail={"path": str(target_p), "backup_path": str(backup_p)},
                )

            if kind == "input_action":
                hwnd = int(payload.get("hwnd", 0))
                act_desc = str(payload.get("description") or desc)
                if "input_action" in custom:
                    res = custom["input_action"](hwnd, act_desc)
                    ok = res is not False
                    return UndoResult(
                        ok=ok,
                        kind=kind,
                        description=act_desc,
                        tokens_used=0,
                        error="" if ok else "input_action handler returned False",
                        detail={"hwnd": hwnd, "keys": "ctrl+z"},
                    )
                ok, err = _win_send_ctrl_z(hwnd)
                return UndoResult(
                    ok=ok,
                    kind=kind,
                    description=act_desc,
                    tokens_used=0,
                    error=err,
                    detail={"hwnd": hwnd, "keys": "ctrl+z"},
                )

            return UndoResult(
                ok=False,
                kind=kind,
                description=desc,
                tokens_used=0,
                error=f"Unsupported undo kind: {kind!r}",
            )
        except (KeyError, TypeError, ValueError, OSError) as exc:
            return UndoResult(
                ok=False,
                kind=kind,
                description=desc,
                tokens_used=0,
                error=str(exc),
            )


def undo_result_to_dict(result: UndoResult) -> dict[str, Any]:
    """Serialize an ``UndoResult`` into a JSON-safe dict."""
    return asdict(result)


__all__ = [
    "ALLOWED_SKILL_OPS",
    "ALLOWED_STEP_RISKS",
    "CompiledSkill",
    "CompiledSkillEngine",
    "MAX_SKILL_BYTES",
    "MAX_SKILL_STEPS",
    "MAX_UNDO_ENTRIES",
    "OPS_REQUIRING_TARGET",
    "SENSITIVE_DIR_NAMES",
    "SKILL_ID_RE",
    "SKILL_SCHEMA_VERSION",
    "SUPPORTED_UNDO_KINDS",
    "SkillLocator",
    "SkillReplayResult",
    "SkillStep",
    "SkillValidationError",
    "UndoEntry",
    "UndoResult",
    "UndoStack",
    "match_locator",
    "undo_result_to_dict",
    "validate_skill_id",
]
