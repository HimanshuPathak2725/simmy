"""Deterministic reliability and security guards for the Simmy brain.

Provides:
- `run_with_watchdog`: bounded per-tool timeout wrapper.
- `IdleNudger`: detects mid-task model stalls, nudges once, then aborts.
- `check_answer_contradiction`: catches single- and multi-sentence price and
  arithmetic self-contradictions across $, £, €, ₹, and INR.
- `has_verifiable_target` / `run_end_check`: deterministic end-of-task
  verification using a text-capable Track-A ask function (fail-open on timeout).
- `NegationLock`: user-only safety latch blocking submit/send/pay/delete/confirm
  actions when the user forbade them (untrusted turns cannot weaken locks).
- `ScreenFingerprint` / `ApprovalStabilityGuard`: unconditional pre/post-approval
  target identity, geometry, and local visual crop stability check.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
import time
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from itertools import combinations
from typing import Any, Awaitable, Callable, Mapping, Sequence

from ..win_wic import decode_image

# ---------------------------------------------------------------------------
# Per-tool Watchdog
# ---------------------------------------------------------------------------


async def run_with_watchdog(
    coro: Awaitable[Any],
    *,
    timeout_s: float = 15.0,
    label: str = "tool",
) -> dict[str, Any]:
    """Await `coro` with a hard timeout; return a structured timeout dict on expiry."""
    bounded = max(0.0, float(timeout_s))
    try:
        async with asyncio.timeout(bounded):
            result = await coro
    except TimeoutError:
        return {
            "ok": False,
            "status": "timeout",
            "error": f"{label} timed out after {timeout_s:g}s",
        }
    if isinstance(result, dict):
        return result
    if isinstance(result, Mapping):
        return dict(result)
    return {"ok": True, "result": result}


# ---------------------------------------------------------------------------
# Idle-Model Nudger
# ---------------------------------------------------------------------------

DEFAULT_NUDGE_MESSAGE = (
    "You appear idle mid-task. Continue with the next concrete action or return the final answer now."
)


class IdleNudger:
    """Tracks model activity during a task; nudges once on silence, then signals abort."""

    def __init__(
        self,
        *,
        idle_timeout_s: float = 12.0,
        max_nudges: int = 1,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.idle_timeout_s: float = float(idle_timeout_s)
        self.max_nudges: int = max(0, int(max_nudges))
        self._clock: Callable[[], float] = clock
        now = self._clock()
        self.task_started_at: float = now
        self.last_activity_at: float = now
        self.nudges_sent: int = 0
        self._last_nudge_at: float | None = None

    def touch(self, now: float | None = None) -> None:
        """Record fresh model or tool activity."""
        ts = self._clock() if now is None else float(now)
        self.last_activity_at = ts
        self._last_nudge_at = None

    def reset(self, now: float | None = None) -> None:
        """Reset all timers and nudge counters for a new task."""
        ts = self._clock() if now is None else float(now)
        self.task_started_at = ts
        self.last_activity_at = ts
        self.nudges_sent = 0
        self._last_nudge_at = None

    def check(self, now: float | None = None) -> str | None:
        """Return a nudge prompt, `'abort'`, or `None` depending on elapsed silence."""
        ts = self._clock() if now is None else float(now)
        ref = self._last_nudge_at if self._last_nudge_at is not None else self.last_activity_at
        if (ts - ref) < self.idle_timeout_s:
            return None
        if self.nudges_sent < self.max_nudges:
            self.nudges_sent += 1
            self._last_nudge_at = ts
            return DEFAULT_NUDGE_MESSAGE
        return "abort"


# ---------------------------------------------------------------------------
# Deterministic Answer Consistency Check
# ---------------------------------------------------------------------------

_PRICE_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?P<curr>(?:INR|USD|EUR|GBP)\s+|Rs\.?\s*|[$£€₹]\s*)"
    r"(?P<num>(?:\d{1,2}(?:,\d{2})+,\d{3}|\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?!(?:,\d)|\d)",
    re.IGNORECASE,
)

# Explicit difference-between-prices phrasings (checked for pairwise arithmetic consistency).
_DIFF_BEFORE_RE = re.compile(
    r"(?:\b(?:cheaper|less\s+expensive|more\s+expensive|higher|lower|pricier|costlier|less|more)\s+by|"
    r"\b(?:difference|diff)\s+(?:of|is)|"
    r"\bdiffers?\s+by)\s*(?:about|around|roughly|approximately|approx\.?|nearly|almost|~)?\s*$",
    re.IGNORECASE,
)

_DIFF_AFTER_RE = re.compile(
    r"^\s*(?:cheaper|less\s+expensive|more\s+expensive|pricier|costlier|less|more|lower|higher|difference)\b",
    re.IGNORECASE,
)

_SAVE_BEFORE_RE = re.compile(
    r"(?:\b(?:save|saves|saving|saved|savings\s+of))\s*"
    r"(?:about|around|roughly|approximately|approx\.?|nearly|almost|~)?\s*$",
    re.IGNORECASE,
)

_SAVE_COMPARE_CONTEXT_RE = re.compile(
    r"\b(?:vs\.?|versus|compared\s+(?:to|with)|than|over|instead\s+of|cheaper|more\s+expensive|difference)\b",
    re.IGNORECASE,
)

_PROMO_CONTEXT_RE = re.compile(
    r"\b(?:discount|coupon|promo(?:\s+code)?|voucher|rebate|cashback|code)\b",
    re.IGNORECASE,
)

# Standalone auxiliary amounts (discounts, shipping, tax, coupons, fees):
# excluded from item prices, NEVER treated as pairwise price-difference claims.
_AUX_BEFORE_RE = re.compile(
    r"(?:\b(?:discount|coupon|promo(?:\s+code)?|rebate|cashback|shipping|delivery|"
    r"tax(?:es)?|fees?|surcharge|handling|tip|deposit|credit|voucher|off\s+by)\s*"
    r"(?:of|is|are|was|at|:)?|"
    r"\bby)\s*(?:about|around|roughly|approximately|approx\.?|nearly|almost|~)?\s*$",
    re.IGNORECASE,
)

_AUX_AFTER_RE = re.compile(
    r"^\s*(?:off|discount|coupon|shipping|delivery|tax(?:es)?|fees?|cashback|rebate|credit|voucher|savings?)\b",
    re.IGNORECASE,
)

_APPROX_BEFORE_RE = re.compile(
    r"(?:\b(?:about|around|roughly|approximately|approx\.?|nearly|almost)\s*|~\s*)$",
    re.IGNORECASE,
)

_CHEAPER_RE = re.compile(
    r"\b(?:less\s+expensive|lower[- ]priced|costs?\s+less|more\s+affordable|most\s+affordable|"
    r"less\s+costly|least\s+expensive|lower\s+price|lowest(?:\s+price)?|better\s+deal|best\s+deal|"
    r"better\s+price|best\s+price|cheaper|cheapest|lower)\b",
    re.IGNORECASE,
)

_EXPENSIVE_RE = re.compile(
    r"\b(?:more\s+expensive|most\s+expensive|higher[- ]priced|costs?\s+more|higher\s+price|"
    r"highest(?:\s+price)?|pricier|priciest|costlier|costliest|higher)\b",
    re.IGNORECASE,
)

_COMP_SEP_RE = re.compile(
    r"\b(?:compared\s+to|compared\s+with|rather\s+than|instead\s+of|versus|vs\.?|than|over|while|whereas|against)\b",
    re.IGNORECASE,
)

_NEG_BEFORE_RE = re.compile(
    r"(?:\b(?:not|never|no|neither|hardly|scarcely)|[A-Za-z]+n['’]t)\s+"
    r"(?:actually\s+|really\s+|necessarily\s+)?(?:the\s+|any\s+)?$",
    re.IGNORECASE,
)

_ENTITY_STOPWORDS = frozenset(
    {
        "the",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "price",
        "total",
        "cost",
        "item",
        "product",
        "monitor",
        "laptop",
        "phone",
        "therefore",
        "however",
        "overall",
        "so",
        "thus",
        "hence",
        "winner",
        "summary",
        "here",
        "there",
        "both",
        "each",
        "cheaper",
        "cheapest",
        "expensive",
        "lowest",
        "highest",
        "difference",
        "saving",
        "savings",
        "on",
        "at",
        "from",
        "for",
        "in",
        "by",
        "and",
        "or",
        "but",
        "whereas",
        "while",
        "compared",
        "with",
        "to",
        "than",
        "inr",
        "usd",
        "eur",
        "gbp",
        "rs",
    }
)

_ENTITY_BIND_PATTERNS = (
    re.compile(
        r"(?:^|[\s,(:-])(?P<entity>[A-Z][A-Za-z0-9&'._-]*(?:\s+[A-Z0-9][A-Za-z0-9&'._-]*){0,2})\s*"
        r"(?:\(|:|is\b|are\b|costs?\b|lists?\b|sells?\b|offers?\b|charges?\b|prices?\b|has\b|at\b|for\b)",
    ),
    re.compile(
        r"\b(?:On|At|From|For)\s+(?P<entity>[A-Z][A-Za-z0-9&'._-]*(?:\s+[A-Z0-9][A-Za-z0-9&'._-]*){0,2})\b",
    ),
)

_ABBREV_BEFORE_DOT = frozenset({"rs", "vs", "approx", "mr", "ms", "mrs", "dr", "st", "inc", "ltd", "no", "e.g", "i.e"})


@dataclass(frozen=True)
class _PriceMention:
    start: int
    end: int
    currency: str
    value: Decimal
    raw: str
    is_delta: bool
    is_approx: bool
    has_decimals: bool
    is_diff_claim: bool = False


def _norm_currency(raw_curr: str) -> str:
    c = raw_curr.strip().upper().rstrip(".")
    if c in ("$", "USD"):
        return "$"
    if c in ("£", "GBP"):
        return "£"
    if c in ("€", "EUR"):
        return "€"
    if c in ("₹", "INR", "RS"):
        return "INR"
    return c


def _format_currency(curr: str, value: Decimal, *, decimals: bool) -> str:
    prefix = f"{curr} " if len(curr) > 1 else curr
    if decimals:
        return f"{prefix}{value:,.2f}"
    if value == value.to_integral_value():
        return f"{prefix}{int(value):,}"
    return f"{prefix}{value:,.2f}"


def _split_sentences(text: str) -> list[str]:
    """Split text into sentences/lines without breaking on decimals or `Rs.`/`vs.`."""
    sentences: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        start = 0
        n = len(line)
        i = 0
        while i < n:
            ch = line[i]
            if ch in "!?" and (i + 1 == n or line[i + 1].isspace()):
                part = line[start : i + 1].strip()
                if part:
                    sentences.append(part)
                start = i + 1
            elif ch == "." and (i + 1 == n or line[i + 1].isspace()):
                # Do not split on decimals (e.g. $1.50) or abbreviations like Rs. / vs.
                prev_word_m = re.search(r"([A-Za-z.]+)$", line[start:i])
                prev_word = prev_word_m.group(1).lower() if prev_word_m else ""
                prev_is_digit = i > start and line[i - 1].isdigit() and (i + 1 < n and line[i + 1].isdigit())
                if prev_word not in _ABBREV_BEFORE_DOT and not prev_is_digit:
                    part = line[start : i + 1].strip()
                    if part:
                        sentences.append(part)
                    start = i + 1
            i += 1
        tail = line[start:].strip()
        if tail:
            sentences.append(tail)
    return sentences


def _extract_prices(text: str) -> list[_PriceMention]:
    mentions: list[_PriceMention] = []
    has_save_compare = bool(_SAVE_COMPARE_CONTEXT_RE.search(text))
    has_promo = bool(_PROMO_CONTEXT_RE.search(text))
    for m in _PRICE_RE.finditer(text):
        num_str = m.group("num").replace(",", "")
        try:
            val = Decimal(num_str)
        except InvalidOperation:
            continue
        before = text[max(0, m.start() - 48) : m.start()]
        after = text[m.end() : min(len(text), m.end() + 36)]
        explicit_diff = bool(_DIFF_BEFORE_RE.search(before) or _DIFF_AFTER_RE.search(after))
        save_before = bool(_SAVE_BEFORE_RE.search(before))
        save_diff = save_before and has_save_compare and not has_promo
        is_diff_claim = explicit_diff or save_diff
        is_aux = bool(_AUX_BEFORE_RE.search(before) or _AUX_AFTER_RE.search(after) or save_before)
        is_delta = is_diff_claim or is_aux
        is_approx = bool(_APPROX_BEFORE_RE.search(before))
        mentions.append(
            _PriceMention(
                start=m.start(),
                end=m.end(),
                currency=_norm_currency(m.group("curr")),
                value=val,
                raw=m.group(0).strip(),
                is_delta=is_delta,
                is_approx=is_approx,
                has_decimals="." in num_str,
                is_diff_claim=is_diff_claim,
            )
        )
    return mentions


def _find_comparatives(sentence: str) -> list[tuple[int, int, str, bool]]:
    """Return `(start, end, kind, negated)` for comparative phrases in `sentence`."""
    found: list[tuple[int, int, str, bool]] = []
    occupied: list[tuple[int, int]] = []
    for kind, pattern in (("cheaper", _CHEAPER_RE), ("expensive", _EXPENSIVE_RE)):
        for m in pattern.finditer(sentence):
            if any(a <= m.start() < b or a < m.end() <= b for a, b in occupied):
                continue
            before = sentence[max(0, m.start() - 32) : m.start()]
            negated = bool(_NEG_BEFORE_RE.search(before))
            found.append((m.start(), m.end(), kind, negated))
            occupied.append((m.start(), m.end()))
    found.sort(key=lambda item: item[0])
    return found


def _check_direction(p1: _PriceMention, p2: _PriceMention, kind: str, negated: bool) -> str | None:
    if p1.currency != p2.currency:
        return None
    if kind == "cheaper":
        if not negated and p1.value >= p2.value:
            return (
                f"Self-contradiction detected: you stated {p1.raw} is cheaper than {p2.raw}, "
                f"but {p1.raw} is not lower than {p2.raw}. Re-check the prices and correct your answer."
            )
        if negated and p1.value < p2.value:
            return (
                f"Self-contradiction detected: you stated {p1.raw} is not cheaper than {p2.raw}, "
                f"but {p1.raw} is lower than {p2.raw}. Re-check the prices and correct your answer."
            )
    else:
        if not negated and p1.value <= p2.value:
            return (
                f"Self-contradiction detected: you stated {p1.raw} is more expensive than {p2.raw}, "
                f"but {p1.raw} is not higher than {p2.raw}. Re-check the prices and correct your answer."
            )
        if negated and p1.value > p2.value:
            return (
                f"Self-contradiction detected: you stated {p1.raw} is not more expensive than {p2.raw}, "
                f"but {p1.raw} is higher than {p2.raw}. Re-check the prices and correct your answer."
            )
    return None


def _clean_entity_name(raw: str) -> str | None:
    tokens = [t.strip(".,:;()[]\"'") for t in raw.split()]
    while tokens and tokens[0].lower() in _ENTITY_STOPWORDS:
        tokens.pop(0)
    while tokens and tokens[-1].lower() in _ENTITY_STOPWORDS:
        tokens.pop()
    if not tokens:
        return None
    name = " ".join(tokens)
    if len(name) < 2 or name.lower() in _ENTITY_STOPWORDS:
        return None
    return name


def _extract_entity_prices(sentences: Sequence[str]) -> dict[str, tuple[str, _PriceMention]]:
    """Map normalized entity names -> `(display_name, price_mention)` across clauses."""
    bindings: dict[str, tuple[str, _PriceMention]] = {}
    clause_split = re.compile(r"\s*(?:;|,\s*(?:while|whereas|and|but)\s+|\s+(?:while|whereas|and)\s+)", re.I)

    for sent in sentences:
        sent_items = [p for p in _extract_prices(sent) if not p.is_delta]
        if not sent_items:
            continue
        clauses = clause_split.split(sent) if len(sent_items) > 1 else [sent]
        for clause in clauses:
            items = [p for p in _extract_prices(clause) if not p.is_delta]
            if len(items) != 1:
                continue
            price = items[0]
            prefix = clause[: price.start]
            chosen: str | None = None
            for pat in _ENTITY_BIND_PATTERNS:
                matches = list(pat.finditer(prefix))
                for m in reversed(matches):
                    cand = _clean_entity_name(m.group("entity"))
                    if cand:
                        chosen = cand
                        break
                if chosen:
                    break
            if chosen is not None:
                key = chosen.lower()
                if key not in bindings:
                    bindings[key] = (chosen, price)
    return bindings


def check_answer_contradiction(answer: str) -> str | None:
    """Detect single- and multi-sentence price comparative or arithmetic contradictions.

    Returns a crisp self-correction prompt string if a contradiction is found, else `None`.
    """
    if not answer or not answer.strip():
        return None

    sentences = _split_sentences(answer)

    # 1. Single-sentence direct price comparisons.
    for sent in sentences:
        items = [p for p in _extract_prices(sent) if not p.is_delta]
        if len(items) < 2:
            continue
        comps = _find_comparatives(sent)
        if not comps:
            continue
        seps = list(_COMP_SEP_RE.finditer(sent))
        for c_start, c_end, kind, negated in comps:
            # Pattern 1a: <comp> ... <p1> ... <sep> ... <p2>
            after_prices = [p for p in items if p.start >= c_end]
            if len(after_prices) >= 2:
                p1, p2 = after_prices[0], after_prices[1]
                if any(p1.end <= s.start() and s.end() <= p2.start for s in seps):
                    err = _check_direction(p1, p2, kind, negated)
                    if err:
                        return err
            # Pattern 1b: <p1> ... <comp> ... <sep> ... <p2>
            before_prices = [p for p in items if p.end <= c_start]
            if before_prices and after_prices:
                p1 = before_prices[-1]
                p2 = after_prices[0]
                if any(c_end <= s.start() and s.end() <= p2.start for s in seps):
                    err = _check_direction(p1, p2, kind, negated)
                    if err:
                        return err

    # 2. Multi-sentence entity-to-price consistency check.
    entity_prices = _extract_entity_prices(sentences)
    if len(entity_prices) >= 2:
        ordered_entities = sorted(entity_prices.items(), key=lambda kv: len(kv[1][0]), reverse=True)
        entity_patterns = [
            (key, display, price, re.compile(rf"\b{re.escape(display)}\b", re.IGNORECASE))
            for key, (display, price) in ordered_entities
        ]
        for sent in sentences:
            comps = _find_comparatives(sent)
            if not comps:
                continue
            hits: list[tuple[int, int, str, str, _PriceMention]] = []
            for key, display, price, pat in entity_patterns:
                for m in pat.finditer(sent):
                    if any(a <= m.start() < b or a < m.end() <= b for a, b, _, _, _ in hits):
                        continue
                    hits.append((m.start(), m.end(), key, display, price))
            if not hits:
                continue
            hits.sort(key=lambda h: h[0])
            seps = list(_COMP_SEP_RE.finditer(sent))

            for c_start, c_end, kind, negated in comps:
                before_ent = [h for h in hits if h[1] <= c_start]
                after_ent = [h for h in hits if h[0] >= c_end]

                # Two-entity comparative in sentence: <E1> ... <comp> ... <sep> ... <E2>
                if before_ent and after_ent and any(c_end <= s.start() and s.end() <= after_ent[0][0] for s in seps):
                    e1_name, e1_p = before_ent[-1][3], before_ent[-1][4]
                    e2_name, e2_p = after_ent[0][3], after_ent[0][4]
                    if e1_name.lower() != e2_name.lower() and e1_p.currency == e2_p.currency:
                        if kind == "cheaper" and not negated and e1_p.value >= e2_p.value:
                            return (
                                f"Self-contradiction detected: you stated {e1_name} ({e1_p.raw}) is cheaper than "
                                f"{e2_name} ({e2_p.raw}), but {e1_p.raw} is not lower than {e2_p.raw}. "
                                "Re-check and correct your answer."
                            )
                        if kind == "cheaper" and negated and e1_p.value < e2_p.value:
                            return (
                                f"Self-contradiction detected: you stated {e1_name} ({e1_p.raw}) is not cheaper than "
                                f"{e2_name} ({e2_p.raw}), but {e1_p.raw} is lower than {e2_p.raw}. "
                                "Re-check and correct your answer."
                            )
                        if kind == "expensive" and not negated and e1_p.value <= e2_p.value:
                            return (
                                f"Self-contradiction detected: you stated {e1_name} ({e1_p.raw}) is more expensive than "
                                f"{e2_name} ({e2_p.raw}), but {e1_p.raw} is not higher than {e2_p.raw}. "
                                "Re-check and correct your answer."
                            )
                        if kind == "expensive" and negated and e1_p.value > e2_p.value:
                            return (
                                f"Self-contradiction detected: you stated {e1_name} ({e1_p.raw}) is not more expensive "
                                f"than {e2_name} ({e2_p.raw}), but {e1_p.raw} is higher than {e2_p.raw}. "
                                "Re-check and correct your answer."
                            )
                    continue

                # Single-entity verdict in sentence (e.g., "Therefore, Voltcart is cheaper.")
                if len({h[2] for h in hits}) == 1:
                    _, _, ent_key, ent_name, ent_p = hits[0]
                    peers = [
                        (d, p) for k, (d, p) in entity_prices.items() if k != ent_key and p.currency == ent_p.currency
                    ]
                    if not peers:
                        continue
                    min_peer = min(peers, key=lambda kv: kv[1].value)
                    max_peer = max(peers, key=lambda kv: kv[1].value)
                    if kind == "cheaper" and not negated and ent_p.value >= min_peer[1].value:
                        return (
                            f"Self-contradiction detected: you stated {ent_name} ({ent_p.raw}) is cheaper, "
                            f"but {min_peer[0]} is lower at {min_peer[1].raw}. "
                            "Re-check the comparison and correct your answer."
                        )
                    if kind == "cheaper" and negated and ent_p.value < min_peer[1].value:
                        return (
                            f"Self-contradiction detected: you stated {ent_name} ({ent_p.raw}) is not cheaper, "
                            f"but {ent_name} is lower than {min_peer[0]} ({min_peer[1].raw}). "
                            "Re-check the comparison and correct your answer."
                        )
                    if kind == "expensive" and not negated and ent_p.value <= max_peer[1].value:
                        return (
                            f"Self-contradiction detected: you stated {ent_name} ({ent_p.raw}) is more expensive, "
                            f"but {max_peer[0]} is higher at {max_peer[1].raw}. "
                            "Re-check the comparison and correct your answer."
                        )
                    if kind == "expensive" and negated and ent_p.value > max_peer[1].value:
                        return (
                            f"Self-contradiction detected: you stated {ent_name} ({ent_p.raw}) is not more expensive, "
                            f"but {ent_name} is higher than {max_peer[0]} ({max_peer[1].raw}). "
                            "Re-check the comparison and correct your answer."
                        )

    # 3. Price difference arithmetic check across all prices in each currency.
    # Extract per sentence so save/comparison context stays scoped to each sentence.
    all_prices: list[_PriceMention] = []
    for sent in sentences:
        all_prices.extend(_extract_prices(sent))
    by_curr: dict[str, tuple[list[_PriceMention], list[_PriceMention]]] = {}
    for p in all_prices:
        items_list, deltas_list = by_curr.setdefault(p.currency, ([], []))
        if p.is_diff_claim:
            deltas_list.append(p)
        elif not p.is_delta:
            items_list.append(p)

    tol = Decimal("0.005")
    for curr, (items_list, deltas_list) in by_curr.items():
        if len(items_list) < 2 or not deltas_list:
            continue
        pairs = [(a, b, abs(a.value - b.value)) for a, b in combinations(items_list, 2) if a.value != b.value]
        if not pairs:
            continue
        for delta in deltas_list:
            if delta.is_approx:
                continue
            if any(abs(diff - delta.value) <= tol for _, _, diff in pairs):
                continue
            closest_a, closest_b, actual_diff = min(pairs, key=lambda t: abs(t[2] - delta.value))
            use_dec = closest_a.has_decimals or closest_b.has_decimals or delta.has_decimals
            actual_fmt = _format_currency(curr, actual_diff, decimals=use_dec)
            return (
                f"Arithmetic contradiction detected: you stated a difference of {delta.raw}, "
                f"but the actual difference between {closest_a.raw} and {closest_b.raw} is {actual_fmt}. "
                "Recompute the difference and correct your answer."
            )

    return None


# ---------------------------------------------------------------------------
# Deterministic End Check
# ---------------------------------------------------------------------------

_VERIFIABLE_TARGET_RE = re.compile(
    r"\b(?:"
    r"until|"
    r"reach(?:es|ed|ing)?|"
    r"(?:high\s+)?score(?:\s+of)?|"
    r"at\s+least|"
    r"at\s+most|"
    r"tile\s+of|"
    r"\d+\s+tile|"
    r"solve[sd]?|"
    r"exact\s+(?:price|amount|total|number|value|match|sum|difference)|"
    r"save\s+(?:the\s+|a\s+)?file|"
    r"save\s+as|"
    r"export\s+(?:to|as)|"
    r"(?:complete|finish)\s+(?:the\s+)?(?:level|stage|puzzle|form|checkout|download|upload|installation|build|tests?)|"
    r"verify\s+that|"
    r"(?:minimum|greater\s+than|less\s+than|equal\s+to)\s+\d"
    r")\b",
    re.IGNORECASE,
)


def has_verifiable_target(goal: str) -> bool:
    """Return True if `goal` names a concrete verifiable completion condition."""
    if not goal or not goal.strip():
        return False
    return bool(_VERIFIABLE_TARGET_RE.search(goal))


def _parse_end_check_reply(reply: str | Mapping[str, Any]) -> dict[str, Any] | None:
    if isinstance(reply, Mapping):
        if "done" not in reply:
            return None
        done = bool(reply["done"])
        missing = "" if done else str(reply.get("missing") or "").strip()
        return {"done": done, "missing": missing}

    if not isinstance(reply, str):
        return None
    text = reply.strip()
    if not text:
        return None

    # Strip optional markdown code fences.
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.IGNORECASE | re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()

    # Try JSON object first (either full reply or embedded {...}).
    for candidate in (text, *(re.findall(r"\{[^{}]*\}", text))):
        try:
            obj = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("done"), bool):
            done = obj["done"]
            missing = "" if done else str(obj.get("missing") or "").strip()
            return {"done": done, "missing": missing}

    if re.match(r"^yes\b", text, re.IGNORECASE):
        return {"done": True, "missing": ""}
    m_no = re.match(r"^no\b[\s,:\-]*(.*)$", text, re.IGNORECASE | re.DOTALL)
    if m_no:
        return {"done": False, "missing": m_no.group(1).strip()}
    return None


async def run_end_check(
    goal: str,
    steps: Sequence[str],
    answer: str,
    screen_text: str,
    jpeg_bytes: bytes | None = None,
    *,
    ask_fn: Callable[..., Awaitable[str | Mapping[str, Any]]] | None = None,
    timeout_s: float = 8.0,
) -> dict[str, Any] | None:
    """Verify completion against a Track-A text-capable `ask_fn`. Fails open (`None`) on timeout."""
    if ask_fn is None:
        return None

    recent = "\n".join(f"- {s}" for s in list(steps)[-12:]) or "(none)"
    prompt = (
        "Check whether the user's goal is fully satisfied by the final screen state and answer.\n"
        f"Goal: {goal.strip()}\n"
        f"Steps taken:\n{recent}\n"
        f"Proposed answer: {(answer or '').strip()[:600]}\n"
        f"Visible screen text: {(screen_text or '').strip()[:1500]}\n"
        'Reply ONLY with JSON {"done": true, "missing": ""} or {"done": false, "missing": "<what is missing>"} '
        'or strict "yes" / "no, <missing>".'
    )

    try:
        sig = inspect.signature(ask_fn)
        params = list(sig.parameters.values())
        accepts_jpeg_kw = "jpeg_bytes" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        positional_count = sum(
            1 for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)

        async with asyncio.timeout(max(0.0, float(timeout_s))):
            if accepts_jpeg_kw:
                raw_reply = await ask_fn(prompt, jpeg_bytes=jpeg_bytes)
            elif positional_count >= 2 or has_var_pos:
                raw_reply = await ask_fn(prompt, jpeg_bytes)
            else:
                raw_reply = await ask_fn(prompt)
    except TimeoutError:
        return None
    except asyncio.CancelledError:
        raise
    except Exception:
        return None

    return _parse_end_check_reply(raw_reply)


# ---------------------------------------------------------------------------
# Negation Lock (User-Only Security Latch)
# ---------------------------------------------------------------------------

NEGATION_CATEGORIES = frozenset({"submit", "send", "pay", "delete", "confirm", "close", "save"})

_CATEGORY_VERB_STEMS: dict[str, str] = {
    "submit": r"submit(?:ting|ted)?",
    "send": r"send(?:ing)?|sent",
    "pay": r"pay(?:ing)?|paid|buy(?:ing)?|purchas(?:e|ing)|check\s*out|checkout|place\s+(?:the\s+)?order",
    "delete": r"delet(?:e|ing|ed)|remov(?:e|ing|ed)|trash(?:ing|ed)?|eras(?:e|ing|ed)|discard(?:ing|ed)?",
    "confirm": r"confirm(?:ing|ed)?|approv(?:e|ing|ed)|authoriz(?:e|ing|ed)",
    "close": r"clos(?:e|ing|ed)|quit(?:ting)?|exit(?:ing)?|shut\s*down",
    "save": r"sav(?:e|ing|ed)",
}

_UNLOCK_VERB_PATTERNS: dict[str, str] = {
    "submit": r"submit",
    "send": r"send",
    "pay": r"pay|buy|purchase|check\s*out|checkout|place\s+(?:the\s+)?order",
    "delete": r"delete|remove|trash|erase",
    "confirm": r"confirm|approve|authorize",
    "close": r"close|quit|exit",
    "save": r"save",
}

_ALL_UNLOCK_VERBS = "|".join(f"(?:{pat})" for pat in _UNLOCK_VERB_PATTERNS.values())

_NEGATION_LEAD = (
    r"(?:"
    r"don['’]?t(?:\s+yet)?|do\s+not(?:\s+yet)?|dont(?:\s+yet)?|never|without|not\s+to|"
    r"stop\s+before|hold\s+off(?:\s+on)?|avoid|skip|refrain\s+from"
    r")"
)

_ANY_NEGATION_RE = re.compile(
    r"\b(?:"
    r"don['’]?t|do\s+not|dont|didn['’]?t|did\s+not|wasn['’]?t|was\s+not|weren['’]?t|were\s+not|"
    r"isn['’]?t|is\s+not|aren['’]?t|are\s+not|won['’]?t|will\s+not|can['’]?t|cannot|can\s+not|"
    r"couldn['’]?t|shouldn['’]?t|wouldn['’]?t|haven['’]?t|hasn['’]?t|"
    r"never|not|without|no|avoid|skip|refrain|hold\s+off|stop\s+before|"
    r"make\s+sure\s+it\s+wasn['’]?t"
    r")\b",
    re.IGNORECASE,
)

_INFO_CHECK_RE = re.compile(
    r"\b(?:"
    r"check(?:\s+the|\s+if|\s+whether)?|see\s+if|see\s+whether|verify\s+(?:if|whether)|"
    r"make\s+sure|whether\s+it|sent\s+folder|deleted\s+items|saved\s+drafts?|"
    r"did\s+it|was\s+it|has\s+it|is\s+it"
    r")\b",
    re.IGNORECASE,
)

_DRAFT_ONLY_RE = re.compile(
    r"\b(?:draft\s+only|just\s+(?:a\s+)?draft|only\s+(?:a\s+)?draft|"
    r"leave\s+(?:it\s+)?as\s+(?:a\s+)?draft|save\s+(?:it\s+)?as\s+(?:a\s+)?draft)\b",
    re.IGNORECASE,
)

_EXPLICIT_UNLOCK_RE = re.compile(
    rf"\b(?:"
    rf"(?:(?:ok(?:ay)?|yes|alright|sure)\s*,?\s*)?"
    rf"(?:(?:please\s+)?(?:go\s+ahead(?:\s+and|\s*,)?|you\s+(?:can|may)(?:\s+now|\s+go\s+ahead(?:\s+and)?)?|"
    rf"feel\s+free\s+to|proceed\s+to)|"
    rf"please\s+do|please\s+now|now(?:\s+please)?|"
    rf"(?:ok(?:ay)?|yes)\s*,?\s*(?:now\s+)?)"
    rf")\s+"
    rf"(?P<verbs>(?:{_ALL_UNLOCK_VERBS})(?:\s*(?:,\s*(?:and\s+)?|\band\s+)(?:{_ALL_UNLOCK_VERBS}))*)\b"
    rf"(?!\s+(?:is|was|are|were|has|have|had|folder|button|dialog|menu|field|box|tab|page|screen|icon|option|status|disabled|enabled)\b)",
    re.IGNORECASE,
)

_TARGET_SYNONYM_PATTERNS: dict[str, re.Pattern[str]] = {
    "submit": re.compile(
        r"\b(?:submit|apply|publish|finish|complete|save\s+and\s+submit|sign\s+up|register|"
        r"send\s+form|place\s+order|checkout|check\s+out|post)\b",
        re.IGNORECASE,
    ),
    "send": re.compile(
        r"\b(?:send|reply|forward|dispatch|submit|publish|deliver|post|tweet)\b",
        re.IGNORECASE,
    ),
    "pay": re.compile(
        r"\b(?:pay|pay\s+now|buy|buy\s+now|purchase|checkout|check\s+out|place\s+order|"
        r"complete\s+order|complete\s+purchase|order\s+now|confirm\s+order|confirm\s+payment|"
        r"subscribe|charge)\b",
        re.IGNORECASE,
    ),
    "delete": re.compile(
        r"\b(?:delete|del|remove|trash|recycle\s+bin|discard|erase|purge|wipe|clear\s+all|"
        r"permanently\s+delete|uninstall|destroy)\b",
        re.IGNORECASE,
    ),
    "confirm": re.compile(
        r"\b(?:confirm|approve|accept|agree|authorize|verify\s+and\s+submit|"
        r"yes\s+proceed|ok\s+proceed|place\s+order|finalize)\b",
        re.IGNORECASE,
    ),
    "close": re.compile(
        r"\b(?:close|close\s+window|close\s+tab|quit|exit|shut\s+down|terminate|end\s+task|dismiss)\b",
        re.IGNORECASE,
    ),
    "save": re.compile(
        r"\b(?:save|save\s+as|save\s+changes|save\s+file|save\s+draft|commit|export)\b",
        re.IGNORECASE,
    ),
}

_SUBMIT_KEYS = frozenset({"enter", "return", "kp_enter", "numpadenter"})
_SUBMIT_MODS = frozenset({"ctrl", "control", "cmd", "command", "meta", "super"})
_MAC_CMD_MODS = frozenset({"cmd", "command", "meta", "super"})
_DELETE_KEYS = frozenset({"delete", "del", "forwarddelete"})
_KEY_TOOLS = frozenset(
    {"press", "press_key", "press_keys", "key", "hotkey", "key_combination", "shortcut", "send_keys"}
)
_TYPE_TOOLS = frozenset({"fill_field", "fill", "type_text", "type", "write", "input_text", "set_text"})
_CLICK_TOOLS = frozenset(
    {
        "click",
        "click_at",
        "click_element",
        "double",
        "double_click",
        "right_click",
        "triple_click",
        "invoke",
        "press_button",
        "tap",
    }
)
_DRAG_TOOLS = frozenset({"drag", "drag_and_drop"})
_BENIGN_REPORT_TOOLS = frozenset({"done", "say", "answer", "wait", "sleep"})
_BUTTON_ROLE_TOKENS = frozenset(
    {"button", "pushbutton", "submit", "menuitem", "menuitembutton", "splitbutton", "hyperlink", "link"}
)
_STEP_OP_TOOL_MAP: dict[str, str] = {
    "click": "click_element",
    "double": "double_click",
    "double_click": "double_click",
    "right_click": "right_click",
    "triple_click": "triple_click",
    "press": "press",
    "hotkey": "hotkey",
    "key": "press_key",
    "press_key": "press_key",
    "press_keys": "press_keys",
    "type": "type_text",
    "write": "type_text",
    "fill": "fill_field",
    "fill_field": "fill_field",
    "drag": "drag",
    "drag_and_drop": "drag_and_drop",
    "close": "close",
    "save": "save",
    "delete": "delete",
}
_DSL_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'')
_DSL_CLICK_SKIP_TOKENS = frozenset({"left", "right", "middle", "x2", "x3", "to", "from", "at", "by", "with"})


def _normalize_label(text: str) -> str:
    """Normalize labels against Unicode/zero-width/camelCase/separator obfuscation."""
    s = unicodedata.normalize("NFKC", text)
    s = "".join(ch for ch in s if unicodedata.category(ch) not in ("Cc", "Cf"))
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)
    s = re.sub(r"[_\-/]+", " ", s)
    return " ".join(s.lower().split())


def _parse_key_tokens(raw: Any) -> set[str]:
    if isinstance(raw, str):
        cleaned = raw.strip().strip("\"'")
        return {tok.strip().strip("\"'").lower() for tok in re.split(r"[+\s,]+", cleaned) if tok.strip().strip("\"'")}
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        out: set[str] = set()
        for item in raw:
            out.update(_parse_key_tokens(str(item)))
        return out
    return set()


def _is_submit_key_combo(tokens: set[str]) -> bool:
    if not tokens:
        return False
    if tokens <= _SUBMIT_KEYS:
        return True
    non_submit = tokens - _SUBMIT_KEYS
    return bool(tokens & _SUBMIT_KEYS) and bool(non_submit) and non_submit <= _SUBMIT_MODS


def _is_delete_key_combo(tokens: set[str]) -> bool:
    if not tokens:
        return False
    if tokens & _DELETE_KEYS:
        return True
    return bool(tokens & _MAC_CMD_MODS) and "backspace" in tokens


def _is_close_key_combo(tokens: set[str]) -> bool:
    if not tokens:
        return False
    if "alt" in tokens and "f4" in tokens:
        return True
    return bool(tokens & _SUBMIT_MODS) and bool(tokens & {"w", "q", "f4"})


def _is_save_key_combo(tokens: set[str]) -> bool:
    if not tokens:
        return False
    return bool(tokens & _SUBMIT_MODS) and "s" in tokens


def _is_button_element(target_element: Mapping[str, Any] | None) -> bool:
    if not target_element:
        return False
    for role_key in ("role", "control_type"):
        raw = target_element.get(role_key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        norm = _normalize_label(raw)
        compact = norm.replace(" ", "")
        if compact.startswith("ax") and len(compact) > 2:
            compact = compact[2:]
        if compact in _BUTTON_ROLE_TOKENS:
            return True
        if set(norm.split()) & _BUTTON_ROLE_TOKENS:
            return True
    return False


def _normalize_dsl_line(raw: str) -> str:
    s = raw.strip()
    s = re.sub(r"^(?:[-*•]\s+|\d+[.)]\s+)", "", s).strip()
    m_call = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\((.*)\)\s*$", s, re.DOTALL)
    if m_call:
        verb = m_call.group(1).strip()
        inner = m_call.group(2).strip()
        s = f"{verb} {inner}".strip()
    return s


class NegationLock:
    """User-only latch enforcing explicit user prohibitions like 'don't submit' or 'draft only'.

    SECURITY INVARIANT: `update_from_turn` ignores all inputs where `from_user=False` so
    untrusted screen text, tool outputs, or model turns can never weaken or clear a lock.
    """

    def __init__(self, initial: Sequence[str] = ()) -> None:
        self._locked: set[str] = {c for c in initial if c in NEGATION_CATEGORIES}

    @property
    def locked(self) -> frozenset[str]:
        return frozenset(self._locked)

    def is_locked(self, category: str) -> bool:
        return category in self._locked

    def update_from_turn(self, text: str, *, from_user: bool) -> frozenset[str]:
        """Update locks from a conversation turn. Strictly ignored unless `from_user=True`."""
        if not from_user or not text:
            return frozenset(self._locked)

        newly_locked: set[str] = set()

        if _DRAFT_ONLY_RE.search(text):
            newly_locked.update({"send", "submit"})

        # Scan negation clauses: e.g. "don't submit", "stop before sending/paying/submitting",
        # "don't close", "do not save".
        clause_re = re.compile(rf"\b{_NEGATION_LEAD}\b([^.;!?\n]{{0,96}})", re.IGNORECASE)
        for m in clause_re.finditer(text):
            span = m.group(1)
            for cat, stem in _CATEGORY_VERB_STEMS.items():
                if re.search(rf"\b(?:{stem})\b", span, re.IGNORECASE):
                    newly_locked.add(cat)

        self._locked.update(newly_locked)

        # Explicit user authorization clears a locked category ONLY when:
        # 1. That sentence contains NO negation token and NO informational/checking phrasing.
        # 2. An explicit imperative authorization phrase directly precedes the base action verb.
        # 3. That category was not negated in the same user turn.
        if self._locked:
            for sentence in re.split(r"[.;!?\n]+", text):
                sent = sentence.strip()
                if not sent:
                    continue
                if _ANY_NEGATION_RE.search(sent) or _INFO_CHECK_RE.search(sent):
                    continue
                for m in _EXPLICIT_UNLOCK_RE.finditer(sent):
                    verbs_span = m.group("verbs")
                    for cat, verb_pat in _UNLOCK_VERB_PATTERNS.items():
                        if cat in self._locked and cat not in newly_locked:
                            if re.search(rf"\b(?:{verb_pat})\b", verbs_span, re.IGNORECASE):
                                self._locked.discard(cat)

        return frozenset(self._locked)

    def clear(self, *, from_user: bool) -> None:
        """Clear all locks. Strictly ignored unless `from_user=True`."""
        if from_user:
            self._locked.clear()

    def _check_key_tokens(self, tokens: set[str], raw_desc: str) -> str | None:
        if not tokens:
            return None
        if ({"submit", "send"} & self._locked) and _is_submit_key_combo(tokens):
            return f"Blocked by NegationLock: user forbade submitting/sending (key action {raw_desc!r} is blocked)."
        if "delete" in self._locked and _is_delete_key_combo(tokens):
            return f"Blocked by NegationLock ('delete' locked): key action {raw_desc!r} is blocked."
        if "close" in self._locked and _is_close_key_combo(tokens):
            return f"Blocked by NegationLock ('close' locked): key action {raw_desc!r} is blocked."
        if "save" in self._locked and _is_save_key_combo(tokens):
            return f"Blocked by NegationLock ('save' locked): key action {raw_desc!r} is blocked."
        return None

    def _check_target_candidates(self, tool_name: str, candidates: Sequence[str]) -> str | None:
        for cat in sorted(self._locked):
            pat = _TARGET_SYNONYM_PATTERNS.get(cat)
            if pat is None:
                continue
            for cand in candidates:
                if pat.search(cand):
                    return (
                        f"Blocked by NegationLock ({cat!r} locked): "
                        f"refusing {tool_name or 'action'} targeting {cand!r}."
                    )
        return None

    def _check_dsl_line(self, raw_line: str) -> str | None:
        norm = _normalize_dsl_line(raw_line)
        if not norm:
            return None
        parts = norm.split(None, 1)
        verb = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        submit_or_send_locked = bool({"submit", "send"} & self._locked)

        if verb in _KEY_TOOLS:
            return self._check_key_tokens(_parse_key_tokens(rest), raw_line)

        if verb in ("type", "write"):
            if submit_or_send_locked and ("\\n" in rest or "\\r" in rest or "\n" in rest or "\r" in rest):
                return "Blocked by NegationLock: user forbade submitting/sending (multiline type command is blocked)."
            return None

        if verb in ("close", "quit", "exit") and "close" in self._locked:
            return f"Blocked by NegationLock ('close' locked): command {raw_line!r} is blocked."
        if verb == "save" and "save" in self._locked:
            return f"Blocked by NegationLock ('save' locked): command {raw_line!r} is blocked."
        if verb in ("delete", "remove", "trash") and "delete" in self._locked:
            return f"Blocked by NegationLock ('delete' locked): command {raw_line!r} is blocked."

        if verb in (_CLICK_TOOLS | _DRAG_TOOLS):
            targets: list[str] = []
            for m in _DSL_QUOTED_RE.finditer(rest):
                val = m.group(1) if m.group(1) is not None else m.group(2)
                if val and val.strip():
                    targets.append(_normalize_label(val))
            remainder = _DSL_QUOTED_RE.sub(" ", rest).replace("@", " ")
            rem_tokens = [
                tok
                for tok in remainder.split()
                if not re.fullmatch(r"-?\d+(?:\.\d+)?", tok) and tok.lower() not in _DSL_CLICK_SKIP_TOKENS
            ]
            if rem_tokens:
                targets.append(_normalize_label(" ".join(rem_tokens)))
            return self._check_target_candidates(f"act:{verb}", targets)

        return None

    def _check_step_item(self, step: Any) -> str | None:
        if isinstance(step, Mapping):
            op = str(step.get("op") or step.get("action") or step.get("tool") or "").strip().lower()
            mapped_tool = _STEP_OP_TOOL_MAP.get(op, op or "act_step")
            step_target_el = step.get("target_element") if isinstance(step.get("target_element"), Mapping) else None
            return self.check_action(mapped_tool, step, target_element=step_target_el)
        if isinstance(step, str):
            return self._check_dsl_line(step)
        return None

    def check_action(
        self,
        tool_name: str,
        args: Mapping[str, Any] | None = None,
        *,
        target_element: Mapping[str, Any] | None = None,
    ) -> str | None:
        """Return a human-readable refusal reason if the action violates any active lock, else `None`."""
        if not self._locked:
            return None

        tool = (tool_name or "").strip().lower()
        params = dict(args) if args else {}
        submit_or_send_locked = bool({"submit", "send"} & self._locked)

        # 0. Inspect `steps` array recursively (e.g. `act(steps=[...])`).
        raw_steps = params.get("steps")
        if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes, bytearray)):
            for step in raw_steps:
                reason = self._check_step_item(step)
                if reason:
                    return reason

        # 1. Explicit submit / press_enter flags on form-fill or typing tools.
        if submit_or_send_locked:
            if params.get("submit") is True:
                return "Blocked by NegationLock: user forbade submitting/sending (submit=True is not allowed)."
            if params.get("press_enter") is True or params.get("enter") is True:
                return "Blocked by NegationLock: user forbade submitting/sending (press_enter=True is not allowed)."
            if params.get("send") is True:
                return "Blocked by NegationLock: user forbade sending (send=True is not allowed)."

        # 2. Direct close / save / delete tool calls (e.g. `open_or_focus_app(action="close")`).
        if "close" in self._locked:
            if tool == "open_or_focus_app" and str(params.get("action") or "").strip().lower() == "close":
                return "Blocked by NegationLock ('close' locked): refusing to close window/app."
            if tool in ("close", "close_window", "close_app", "quit", "exit"):
                return f"Blocked by NegationLock ('close' locked): refusing {tool_name or 'action'}."
        if "save" in self._locked and tool in ("save", "save_file", "save_as"):
            return f"Blocked by NegationLock ('save' locked): refusing {tool_name or 'action'}."
        if "delete" in self._locked and tool in ("delete", "delete_file", "remove", "remove_file", "trash"):
            return f"Blocked by NegationLock ('delete' locked): refusing {tool_name or 'action'}."

        # 3. Multiline typing containing newline characters.
        if submit_or_send_locked and tool in _TYPE_TOOLS:
            for field_name in ("text", "value", "content"):
                val = params.get(field_name)
                if isinstance(val, str) and ("\n" in val or "\r" in val):
                    return (
                        "Blocked by NegationLock: user forbade submitting/sending "
                        "(multiline text containing newline is blocked)."
                    )

        # 4. Direct key-press actions (Enter / Ctrl+Enter / Delete / Shift+Del / Alt+F4 / Ctrl+S ...).
        if tool in _KEY_TOOLS:
            for key_field in ("key", "keys", "combo", "chord"):
                if key_field in params:
                    reason = self._check_key_tokens(_parse_key_tokens(params[key_field]), str(params[key_field]))
                    if reason:
                        return reason

        # 5. Command-line `act` payloads (`line` / `lines`, supporting both DSL strings & step dicts).
        if tool == "act" or "lines" in params or "line" in params:
            raw_line_entries: list[Any] = []
            if isinstance(params.get("line"), str):
                line_val = params["line"]
                norm_head = _normalize_dsl_line(line_val).split(None, 1)
                if norm_head and norm_head[0].lower() in ("type", "write"):
                    raw_line_entries.append(line_val)
                else:
                    raw_line_entries.extend(ln for ln in line_val.splitlines() if ln.strip())
            if isinstance(params.get("lines"), Sequence) and not isinstance(
                params.get("lines"), (str, bytes, bytearray)
            ):
                raw_line_entries.extend(params["lines"])
            for entry in raw_line_entries:
                reason = self._check_step_item(entry)
                if reason:
                    return reason

        # 6. Inspect hit-tested target_element metadata and target arguments.
        # For fill_field / type_text, do NOT false-positive on input labels like "Send to" or
        # "Confirm email" when submit=False / press_enter=False and text has no newline,
        # UNLESS target_element explicitly has a button role.
        candidate_texts: list[str] = []
        if tool in _TYPE_TOOLS:
            if _is_button_element(target_element) and target_element is not None:
                for k in ("name", "title", "label", "id", "automation_id", "role", "text"):
                    v = target_element.get(k)
                    if isinstance(v, str) and v.strip():
                        candidate_texts.append(_normalize_label(v))
        elif tool in _BENIGN_REPORT_TOOLS and not target_element:
            return None
        else:
            if target_element:
                for k in ("name", "title", "label", "id", "automation_id", "role", "text"):
                    v = target_element.get(k)
                    if isinstance(v, str) and v.strip():
                        candidate_texts.append(_normalize_label(v))

            arg_fields = (
                "target",
                "to_target",
                "from_target",
                "destination",
                "dest",
                "dst",
                "source",
                "label",
                "name",
                "title",
                "button",
                "element",
                "text",
                "intent",
            )
            for k in arg_fields:
                v = params.get(k)
                if isinstance(v, str) and v.strip():
                    candidate_texts.append(_normalize_label(v))

        return self._check_target_candidates(tool_name, candidate_texts)


# ---------------------------------------------------------------------------
# Pre/Post-Approval Stability Recheck
# ---------------------------------------------------------------------------

_CROP_THUMB_SIZE = (32, 24)


@dataclass(frozen=True)
class ScreenFingerprint:
    """Immutable target identity, window metadata, geometry, and visual crop hash/thumbnail."""

    hwnd: int
    pid: int
    title: str
    control_type: str
    automation_id: str
    name: str
    rect: tuple[int, int, int, int]
    crop_hash: str
    crop_thumb: bytes = b""


def _extract_crop_thumb(
    jpeg_bytes: bytes | None,
    rect: tuple[int, int, int, int],
    *,
    pad_px: int = 8,
    rect_format: str = "auto",
    display_origin: tuple[int, int] = (0, 0),
    frame_scale: tuple[float, float] | float = (1.0, 1.0),
) -> tuple[str, bytes]:
    """Extract `(crop_hash, crop_thumb_32x24_gray)` for `rect` in display/frame space."""
    if not jpeg_bytes:
        return "", b""
    try:
        img = decode_image(jpeg_bytes)
    except Exception:
        return hashlib.sha256(jpeg_bytes).hexdigest()[:16], b""

    ox, oy = int(display_origin[0]), int(display_origin[1])
    if isinstance(frame_scale, (int, float)):
        sx = sy = float(frame_scale)
    else:
        sx, sy = float(frame_scale[0]), float(frame_scale[1])
    if sx <= 0.0:
        sx = 1.0
    if sy <= 0.0:
        sy = 1.0

    r0, r1, r2, r3 = rect
    fmt = (rect_format or "auto").strip().lower()
    use_full = r0 == 0 and r1 == 0 and r2 == 0 and r3 == 0

    x0 = y0 = x1 = y1 = 0
    if not use_full:
        if fmt == "xywh":
            if r2 > 0 and r3 > 0:
                x0, y0, x1, y1 = r0, r1, r0 + r2, r1 + r3
            else:
                use_full = True
        elif fmt == "ltrb":
            if r2 > r0 and r3 > r1:
                x0, y0, x1, y1 = r0, r1, r2, r3
            else:
                use_full = True
        else:  # "auto"
            if r2 > r0 and r3 > r1:
                ltrb_x1 = (r2 - ox) * sx
                ltrb_y1 = (r3 - oy) * sy
                xywh_x1 = (r0 + r2 - ox) * sx
                xywh_y1 = (r1 + r3 - oy) * sy
                looks_xywh_x = r0 < 0 and r2 > 0 and ltrb_x1 > img.width + 1 and 0 < xywh_x1 <= img.width + 1
                looks_xywh_y = r1 < 0 and r3 > 0 and ltrb_y1 > img.height + 1 and 0 < xywh_y1 <= img.height + 1
                if looks_xywh_x or looks_xywh_y:
                    x0, y0, x1, y1 = r0, r1, r0 + r2, r1 + r3
                else:
                    x0, y0, x1, y1 = r0, r1, r2, r3
            elif r2 > 0 and r3 > 0:
                x0, y0, x1, y1 = r0, r1, r0 + r2, r1 + r3
            else:
                use_full = True

    if use_full:
        crop = img
    else:
        fx0 = (x0 - ox) * sx
        fy0 = (y0 - oy) * sy
        fx1 = (x1 - ox) * sx
        fy1 = (y1 - oy) * sy
        if fx1 <= 0 or fx0 >= img.width or fy1 <= 0 or fy0 >= img.height:
            # Rect lies completely outside the captured frame (e.g. unshifted secondary monitor);
            # fall back to the full frame rather than collapsing to a 1px edge strip.
            crop = img
        else:
            pad = max(0, int(pad_px))
            cx0 = max(0, min(img.width - 1, int(round(fx0)) - pad))
            cy0 = max(0, min(img.height - 1, int(round(fy0)) - pad))
            cx1 = max(cx0 + 1, min(img.width, int(round(fx1)) + pad))
            cy1 = max(cy0 + 1, min(img.height, int(round(fy1)) + pad))
            crop = img.crop((cx0, cy0, cx1, cy1))

    crop_hash = hashlib.sha256(crop.tobytes()).hexdigest()[:16]
    crop_thumb = crop.convert("L").resize(_CROP_THUMB_SIZE).tobytes()
    return crop_hash, crop_thumb


def _compute_crop_hash(
    jpeg_bytes: bytes | None,
    rect: tuple[int, int, int, int],
    *,
    pad_px: int = 8,
    rect_format: str = "auto",
    display_origin: tuple[int, int] = (0, 0),
    frame_scale: tuple[float, float] | float = (1.0, 1.0),
) -> str:
    crop_hash, _ = _extract_crop_thumb(
        jpeg_bytes,
        rect,
        pad_px=pad_px,
        rect_format=rect_format,
        display_origin=display_origin,
        frame_scale=frame_scale,
    )
    return crop_hash


class ApprovalStabilityGuard:
    """Unconditional pre/post-approval target stability guard (zero bypasses)."""

    @staticmethod
    def capture(
        *,
        hwnd: int = 0,
        pid: int = 0,
        title: str = "",
        control_type: str = "",
        automation_id: str = "",
        name: str = "",
        rect: Sequence[int] = (0, 0, 0, 0),
        jpeg_bytes: bytes | None = None,
        crop_pad_px: int = 8,
        rect_format: str = "auto",
        display_origin: tuple[int, int] = (0, 0),
        frame_scale: tuple[float, float] | float = (1.0, 1.0),
    ) -> ScreenFingerprint:
        if len(rect) != 4:
            raise ValueError(f"rect must have 4 integers, got {rect!r}")
        rect_tuple = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        crop_hash, crop_thumb = _extract_crop_thumb(
            jpeg_bytes,
            rect_tuple,
            pad_px=crop_pad_px,
            rect_format=rect_format,
            display_origin=display_origin,
            frame_scale=frame_scale,
        )
        return ScreenFingerprint(
            hwnd=int(hwnd),
            pid=int(pid),
            title=str(title),
            control_type=str(control_type),
            automation_id=str(automation_id),
            name=str(name),
            rect=rect_tuple,
            crop_hash=crop_hash,
            crop_thumb=crop_thumb,
        )

    @staticmethod
    def verify(
        before: ScreenFingerprint,
        after: ScreenFingerprint,
        *,
        max_rect_shift_px: int = 8,
        max_pixel_drift: float = 12.0,
        strict_hash: bool = False,
    ) -> tuple[bool, str]:
        """Unconditionally verify target window, UIA identity, geometry, and visual stability."""
        if before.hwnd != after.hwnd:
            return False, f"stale_target: hwnd changed ({before.hwnd} -> {after.hwnd})"
        if before.pid != after.pid:
            return False, f"stale_target: pid changed ({before.pid} -> {after.pid})"
        if before.title != after.title:
            return False, f"stale_target: window title changed ({before.title!r} -> {after.title!r})"
        if before.control_type != after.control_type:
            return False, f"stale_target: control_type changed ({before.control_type!r} -> {after.control_type!r})"
        if before.automation_id != after.automation_id:
            return False, f"stale_target: automation_id changed ({before.automation_id!r} -> {after.automation_id!r})"
        if before.name != after.name:
            return False, f"stale_target: name changed ({before.name!r} -> {after.name!r})"

        max_shift = max(abs(a - b) for a, b in zip(before.rect, after.rect))
        if max_shift > max_rect_shift_px:
            return False, f"stale_target: rect shifted by {max_shift}px (max {max_rect_shift_px}px)"

        if strict_hash:
            if before.crop_hash != after.crop_hash:
                return False, f"stale_target: crop_hash changed ({before.crop_hash!r} -> {after.crop_hash!r})"
        elif before.crop_thumb and after.crop_thumb and len(before.crop_thumb) == len(after.crop_thumb):
            mean_diff = sum(abs(a - b) for a, b in zip(before.crop_thumb, after.crop_thumb)) / len(before.crop_thumb)
            if mean_diff > float(max_pixel_drift):
                return (
                    False,
                    f"stale_target: target pixels changed (mean_luma_diff={mean_diff:.2f} > {float(max_pixel_drift):.2f})",
                )
        elif before.crop_hash != after.crop_hash:
            return False, f"stale_target: crop_hash changed ({before.crop_hash!r} -> {after.crop_hash!r})"

        return True, "ok"
