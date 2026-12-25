"""Zero-RCE, pure-stdlib OOXML document engine, PDF text extractor & Explorer-fenced files.

Zero third-party dependencies (zero Pillow, zero Office COM / ``win32com`` /
``IDispatch``, zero external PDF or OOXML libraries — 100% Windows 11 Smart App
Control Enforce-mode compatible).

Components:
1. Hard security guards for OOXML ZIP archives (entry limit, 20 MB streaming
   decompression cap ignoring spoofed headers, ZipSlip, symlink rejection,
   macro/ActiveX rejection) and XML parsing (XXE ``DOCTYPE``/``ENTITY`` guard).
2. ``OOXMLDocumentEngine``: deterministic read and two-phase preview-gated edit
   for ``.docx``, ``.xlsx``, and ``.pptx`` with single-use SHA-256-bound tokens,
   atomic backups for 0-LLM LIFO Undo, and ``mkstemp`` + ``fsync`` + ``replace``.
3. ``extract_pdf_text``: pure-Python PDF text extraction supporting uncompressed
   and ``/FlateDecode`` streams (with strict 8 MB zlib bomb cap), ``/ToUnicode``
   CMap ``beginbfchar``/``beginbfrange`` decoding, and ``BT``..``ET`` text ops.
4. ``SafeExplorerFiles`` + ``recycle_via_ifileoperation``: verified WinSDK
   ``IFileOperation`` COM ABI on a dedicated STA thread (always Recycle Bin,
   never hard-delete) with strict sandbox path fencing.
"""

from __future__ import annotations

import ctypes
import difflib
import hashlib
import io
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .win_wic import CLSCTX_INPROC_SERVER, GUID, S_FALSE, S_OK

IS_WIN = sys.platform == "win32"

# ===========================================================================
# 1. Hard Security Constants & Guards
# ===========================================================================

ALLOWED_OOXML_EXTS: frozenset[str] = frozenset({".docx", ".xlsx", ".pptx"})
BANNED_MACRO_EXTS: frozenset[str] = frozenset({".docm", ".xlsm", ".pptm", ".dotm", ".xltm", ".potm", ".xlam", ".ppam"})

MAX_ZIP_ENTRIES = 500
MAX_DECOMPRESSED_BYTES = 20 * 1024 * 1024  # 20 MB streaming cap
MAX_PDF_BYTES = 25 * 1024 * 1024  # 25 MB raw PDF file cap
MAX_PDF_INFLATE_BYTES = 8 * 1024 * 1024  # 8 MB total FlateDecode cap
MAX_CMAP_ENTRIES = 65_536
_MAX_PDF_DICT_SCAN_BYTES = 16_384  # 16 KB backward dictionary scan cap

_ZIP_CHUNK_BYTES = 64 * 1024
_DEFAULT_PREVIEW_TTL_S = 300.0
_MAX_PENDING_PREVIEWS = 64
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

_BANNED_CONTENT_TYPE_MARKERS: tuple[str, ...] = ("vbaproject", "macroenabled", "xlmacrosheet")
_BANNED_EXTERNAL_REL_MARKERS: tuple[str, ...] = ("template", "attachedtemplate", "oleobject", "externallink")
_BANNED_REL_TYPE_MARKERS: tuple[str, ...] = ("vbaproject", "activex", "xlmacrosheet")

_XXE_BYTES_RE = re.compile(rb"<!\s*(?:doctype|entity)\b", re.IGNORECASE)
_XXE_TEXT_RE = re.compile(r"<!\s*(?:doctype|entity)\b", re.IGNORECASE)

# OOXML XML namespaces
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_X_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_XML_NS = "http://www.w3.org/XML/1998/namespace"

ET.register_namespace("w", _W_NS)
ET.register_namespace("a", _A_NS)
ET.register_namespace("p", _P_NS)
ET.register_namespace("r", _R_NS)

_SLIDE_PATH_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
_SHEET_PATH_RE = re.compile(r"^xl/worksheets/sheet(\d+)\.xml$")
_CELL_REF_RE = re.compile(r"^([A-Za-z]{1,3})([1-9][0-9]{0,6})$")


def _is_symlink_or_reparse(path: Path) -> bool:
    """Return True if *path* is a POSIX symlink or Windows symlink/NTFS junction."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            if is_junction():
                return True
        except OSError:
            return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _reject_symlink_or_reparse_ancestors(path: Path, *, label: str = "path") -> None:
    """Walk *path* and all parent ancestors up to filesystem root, rejecting symlinks/junctions."""
    if _is_symlink_or_reparse(path):
        raise ValueError(f"Symlink or reparse point rejected ({label}): {path}")
    abs_path = Path(os.path.abspath(str(path)))
    cur = abs_path
    while cur.parent != cur:
        if _is_symlink_or_reparse(cur):
            raise ValueError(f"Symlink or reparse point rejected ({label}): {cur}")
        cur = cur.parent


def _validate_ooxml_metadata_members(members: dict[str, bytes]) -> None:
    """Inspect ``[Content_Types].xml`` and ``*.rels`` members for macros and external template/OLE links."""
    for mname, mbytes in members.items():
        lower = mname.lower()
        if lower == "[content_types].xml":
            ct_root = _parse_xml_safely(mbytes)
            for el in ct_root.iter():
                raw_ct = el.attrib.get("ContentType") or ""
                low_ct = raw_ct.lower()
                if any(marker in low_ct for marker in _BANNED_CONTENT_TYPE_MARKERS):
                    raise ValueError(f"OOXML macro or ActiveX content type rejected: {raw_ct!r}")
        elif lower.endswith(".rels"):
            rels_root = _parse_xml_safely(mbytes)
            for el in rels_root.iter():
                if el.tag == "Relationship" or el.tag.endswith("}Relationship"):
                    raw_type = el.attrib.get("Type") or ""
                    low_type = raw_type.lower()
                    target_mode = (el.attrib.get("TargetMode") or "").strip().lower()
                    if any(marker in low_type for marker in _BANNED_REL_TYPE_MARKERS):
                        raise ValueError(f"OOXML macro or ActiveX relationship rejected in {mname!r}: {raw_type!r}")
                    if target_mode == "external" and any(marker in low_type for marker in _BANNED_EXTERNAL_REL_MARKERS):
                        raise ValueError(
                            f"OOXML external template/OLE/link relationship rejected in {mname!r}: {raw_type!r}"
                        )


def _validate_zip_safely(
    zf: zipfile.ZipFile,
    *,
    max_entries: int = MAX_ZIP_ENTRIES,
    max_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> dict[str, bytes]:
    """Safely extract OOXML ZIP members into memory with strict security guards.

    Enforces:
    - Entry count <= ``max_entries`` (default 500).
    - Macro / ActiveX / embedded OLE member ban (``vbaProject.bin``, ``activeX``,
      ``macros/``, ``macrosheets/``, ``embeddings/``).
    - ``[Content_Types].xml`` and ``*.rels`` inspection for macro types and external
      template/OLE/link targets.
    - ZipSlip prevention (``..``, leading ``/`` or ``\\``, drive ``:``, symlinks).
    - Streaming 64 KB decompression cap <= ``max_bytes`` (never trusts ``file_size``).
    """
    infos = zf.infolist()
    if len(infos) > max_entries:
        raise ValueError(f"OOXML zip entry limit exceeded ({len(infos)} > {max_entries})")

    members: dict[str, bytes] = {}
    total_bytes = 0

    for info in infos:
        raw_name = info.filename
        if not raw_name or "\x00" in raw_name:
            raise ValueError("OOXML invalid empty or NUL zip entry name")

        if raw_name.startswith(("/", "\\")) or ":" in raw_name:
            raise ValueError(f"OOXML ZipSlip path rejected: {raw_name!r}")

        segments = re.split(r"[\\/]", raw_name)
        if any(seg == ".." for seg in segments):
            raise ValueError(f"OOXML ZipSlip traversal rejected: {raw_name!r}")

        unix_mode = (info.external_attr >> 16) & 0o170000
        if unix_mode == 0o120000:
            raise ValueError(f"OOXML symlink entry rejected: {raw_name!r}")

        norm_name = raw_name.replace("\\", "/")
        lower_name = norm_name.lower()
        if (
            "vbaproject.bin" in lower_name
            or "activex" in lower_name
            or "macros/" in lower_name
            or lower_name == "macros"
            or lower_name.endswith("/macros")
            or "macrosheets/" in lower_name
            or lower_name == "macrosheets"
            or lower_name.endswith("/macrosheets")
            or "embeddings/" in lower_name
            or lower_name == "embeddings"
            or lower_name.endswith("/embeddings")
        ):
            raise ValueError(f"OOXML macro or ActiveX content rejected: {raw_name!r}")

        if info.flag_bits & 0x1:
            raise ValueError(f"OOXML encrypted zip entry rejected: {raw_name!r}")

        if info.is_dir():
            continue

        if norm_name in members:
            raise ValueError(f"OOXML duplicate zip entry rejected: {norm_name!r}")

        buf = bytearray()
        with zf.open(info, "r") as stream:
            while True:
                chunk = stream.read(_ZIP_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise ValueError("OOXML zip bomb limit exceeded")
                buf.extend(chunk)
        members[norm_name] = bytes(buf)

    _validate_ooxml_metadata_members(members)
    return members


def _parse_xml_safely(raw: bytes) -> ET.Element:
    """Parse XML bytes after rejecting DOCTYPE/ENTITY declarations (XXE guard)."""
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise ValueError("XML payload must be bytes")
    data = bytes(raw)
    if _XXE_BYTES_RE.search(data):
        raise ValueError("XML DOCTYPE/ENTITY declarations are forbidden (XXE guard)")
    # Also defend against UTF-16/UTF-32 encoded DOCTYPE/ENTITY smuggling.
    if data.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in data[:128]:
        for enc in ("utf-16", "utf-16-le", "utf-16-be", "utf-32"):
            try:
                decoded = data.decode(enc)
            except UnicodeDecodeError:
                continue
            if _XXE_TEXT_RE.search(decoded):
                raise ValueError("XML DOCTYPE/ENTITY declarations are forbidden (XXE guard)")
    return ET.fromstring(data)


def _col_to_index(col: str) -> int:
    """Convert Excel column letters (e.g. 'A'->1, 'Z'->26, 'AA'->27) to 1-based index."""
    val = 0
    for ch in col.upper():
        val = val * 26 + (ord(ch) - ord("A") + 1)
    return val


def _parse_cell_ref(cell_ref: str) -> tuple[str, int, int]:
    """Validate an A1-style cell reference and return ``(UPPER_REF, col_idx, row_num)``."""
    m = _CELL_REF_RE.match(cell_ref.strip())
    if not m:
        raise ValueError(f"Invalid Excel cell reference: {cell_ref!r}")
    col_letters = m.group(1).upper()
    row_num = int(m.group(2))
    return (f"{col_letters}{row_num}", _col_to_index(col_letters), row_num)


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Write *data* to *target* atomically via ``mkstemp`` + ``flush`` + ``fsync`` + ``replace``."""
    fd, tmp_str = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_str)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_regular_file_bytes(path: Path, *, max_bytes: int | None = None) -> bytes:
    """Read a regular non-symlink file into memory safely (rejecting symlink ancestors)."""
    _reject_symlink_or_reparse_ancestors(path, label="file path")
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path}")
    if not path.is_file():
        raise ValueError(f"Path is not a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if max_bytes is not None and st.st_size > max_bytes:
            raise ValueError(f"File exceeds size limit ({st.st_size} > {max_bytes} bytes)")
        chunks: list[bytes] = []
        total = 0
        with os.fdopen(fd, "rb") as f:
            fd = -1
            while True:
                chunk = f.read(_ZIP_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    raise ValueError(f"File exceeds size limit ({total} > {max_bytes} bytes)")
                chunks.append(chunk)
        return b"".join(chunks)
    finally:
        if fd >= 0:
            os.close(fd)


# ===========================================================================
# 2. OOXML Document Engine (.docx / .xlsx / .pptx)
# ===========================================================================


@dataclass
class _PreviewRecord:
    canonical_path: Path
    orig_sha256: str
    diff_sha256: str
    updated_zip_bytes: bytes
    created_at: float


def _docx_paragraph_text(p_el: ET.Element) -> str:
    parts: list[str] = []
    for node in p_el.iter():
        if node.tag == f"{{{_W_NS}}}t" and node.text:
            parts.append(node.text)
        elif node.tag == f"{{{_W_NS}}}tab":
            parts.append("\t")
        elif node.tag == f"{{{_W_NS}}}br":
            parts.append("\n")
    return "".join(parts)


def _extract_docx(members: dict[str, bytes]) -> dict[str, Any]:
    raw_doc = members.get("word/document.xml")
    if raw_doc is None:
        raise ValueError("Invalid .docx archive: missing word/document.xml")
    root = _parse_xml_safely(raw_doc)
    body = root.find(f"{{{_W_NS}}}body")
    container = body if body is not None else root

    paragraphs: list[str] = []
    tables: list[list[list[str]]] = []
    text_blocks: list[str] = []

    def _walk_container(el: ET.Element) -> None:
        for child in el:
            if child.tag == f"{{{_W_NS}}}p":
                txt = _docx_paragraph_text(child)
                paragraphs.append(txt)
                if txt:
                    text_blocks.append(txt)
            elif child.tag == f"{{{_W_NS}}}tbl":
                rows: list[list[str]] = []
                for tr in child.findall(f"{{{_W_NS}}}tr"):
                    cells: list[str] = []
                    for tc in tr.findall(f"{{{_W_NS}}}tc"):
                        cell_paras = [_docx_paragraph_text(cp) for cp in tc.findall(f"{{{_W_NS}}}p")]
                        cells.append("\n".join(p for p in cell_paras if p))
                    rows.append(cells)
                    if any(cells):
                        text_blocks.append(" | ".join(cells))
                tables.append(rows)
            elif child.tag == f"{{{_W_NS}}}sdt":
                sdt_content = child.find(f"{{{_W_NS}}}sdtContent")
                if sdt_content is not None:
                    _walk_container(sdt_content)

    _walk_container(container)
    return {
        "paragraphs": paragraphs,
        "tables": tables,
        "full_text": "\n".join(text_blocks),
    }


def _resolve_xlsx_sheet_entries(members: dict[str, bytes]) -> list[tuple[int, str, str]]:
    """Return ordered list of ``(1_based_index, sheet_name, member_path)``."""
    rels_map: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in members:
        rels_root = _parse_xml_safely(members["xl/_rels/workbook.xml.rels"])
        for rel in rels_root.iter(f"{{{_PKG_REL_NS}}}Relationship"):
            rid = rel.attrib.get("Id", "")
            target = rel.attrib.get("Target", "").replace("\\", "/")
            if rid and target:
                if target.startswith("/"):
                    norm_target = target.lstrip("/")
                elif target.startswith("xl/"):
                    norm_target = target
                else:
                    norm_target = f"xl/{target}"
                rels_map[rid] = norm_target

    entries: list[tuple[int, str, str]] = []
    if "xl/workbook.xml" in members:
        wb_root = _parse_xml_safely(members["xl/workbook.xml"])
        sheet_els = list(wb_root.iter(f"{{{_X_NS}}}sheet"))
        for idx, s_el in enumerate(sheet_els, start=1):
            name = s_el.attrib.get("name", f"Sheet{idx}")
            rid = s_el.attrib.get(f"{{{_R_NS}}}id", "")
            member_path = rels_map.get(rid, f"xl/worksheets/sheet{idx}.xml")
            if member_path in members:
                entries.append((idx, name, member_path))

    if not entries:
        found: list[tuple[int, str]] = []
        for mname in members:
            m = _SHEET_PATH_RE.match(mname)
            if m:
                found.append((int(m.group(1)), mname))
        found.sort(key=lambda item: item[0])
        for idx, (_, mname) in enumerate(found, start=1):
            entries.append((idx, f"Sheet{idx}", mname))

    return entries


def _extract_xlsx(members: dict[str, bytes]) -> dict[str, Any]:
    shared_strings: list[str] = []
    if "xl/sharedStrings.xml" in members:
        sst_root = _parse_xml_safely(members["xl/sharedStrings.xml"])
        for si in sst_root.findall(f"{{{_X_NS}}}si"):
            parts = [t.text or "" for t in si.iter(f"{{{_X_NS}}}t")]
            shared_strings.append("".join(parts))

    sheet_entries = _resolve_xlsx_sheet_entries(members)
    if not sheet_entries:
        raise ValueError("Invalid .xlsx archive: no worksheets found")

    sheets_out: list[dict[str, Any]] = []
    text_lines: list[str] = []

    for sheet_idx, sheet_name, member_path in sheet_entries:
        ws_root = _parse_xml_safely(members[member_path])
        cells: dict[str, str] = {}
        formulas: dict[str, str] = {}
        row_lines: list[str] = []

        sheet_data = ws_root.find(f"{{{_X_NS}}}sheetData")
        row_iter = (
            sheet_data.findall(f"{{{_X_NS}}}row") if sheet_data is not None else list(ws_root.iter(f"{{{_X_NS}}}row"))
        )
        for row_el in row_iter:
            row_parts: list[str] = []
            for c_el in row_el.findall(f"{{{_X_NS}}}c"):
                ref = c_el.attrib.get("r", "")
                ctype = c_el.attrib.get("t", "")
                f_el = c_el.find(f"{{{_X_NS}}}f")
                v_el = c_el.find(f"{{{_X_NS}}}v")

                formula_txt = ""
                if f_el is not None and f_el.text:
                    formula_txt = f_el.text
                    if ref:
                        formulas[ref] = formula_txt

                val = ""
                if ctype == "s" and v_el is not None and v_el.text is not None:
                    try:
                        si_idx = int(v_el.text)
                        val = shared_strings[si_idx] if 0 <= si_idx < len(shared_strings) else ""
                    except ValueError:
                        val = ""
                elif ctype == "inlineStr":
                    is_el = c_el.find(f"{{{_X_NS}}}is")
                    if is_el is not None:
                        val = "".join(t.text or "" for t in is_el.iter(f"{{{_X_NS}}}t"))
                elif ctype == "b" and v_el is not None and v_el.text is not None:
                    val = "TRUE" if v_el.text == "1" else "FALSE"
                elif v_el is not None and v_el.text is not None:
                    val = v_el.text

                if ref:
                    cells[ref] = val
                if formula_txt:
                    display = f"{val} (={formula_txt})" if val else f"={formula_txt}"
                else:
                    display = val
                if ref or display:
                    row_parts.append(f"{ref}: {display}" if ref else display)
            if row_parts:
                row_lines.append(" | ".join(row_parts))

        sheets_out.append(
            {
                "index": sheet_idx,
                "name": sheet_name,
                "path": member_path,
                "cells": cells,
                "formulas": formulas,
            }
        )
        text_lines.append(f"[Sheet {sheet_idx}: {sheet_name}]")
        text_lines.extend(row_lines)

    return {
        "sheets": sheets_out,
        "full_text": "\n".join(text_lines),
    }


def _extract_pptx(members: dict[str, bytes]) -> dict[str, Any]:
    slide_members: list[tuple[int, str]] = []
    for name in members:
        m = _SLIDE_PATH_RE.match(name)
        if m:
            slide_members.append((int(m.group(1)), name))
    slide_members.sort(key=lambda item: item[0])
    if not slide_members:
        raise ValueError("Invalid .pptx archive: no ppt/slides/slide*.xml entries found")

    slides_out: list[dict[str, Any]] = []
    text_lines: list[str] = []

    for slide_num, mpath in slide_members:
        root = _parse_xml_safely(members[mpath])
        paras: list[str] = []
        for ap in root.iter(f"{{{_A_NS}}}p"):
            txt = "".join(t.text or "" for t in ap.iter(f"{{{_A_NS}}}t"))
            if txt:
                paras.append(txt)
        slide_text = "\n".join(paras)
        slides_out.append(
            {
                "index": slide_num,
                "path": mpath,
                "paragraphs": paras,
                "text": slide_text,
            }
        )
        text_lines.append(f"[Slide {slide_num}]")
        if slide_text:
            text_lines.append(slide_text)

    return {
        "slides": slides_out,
        "full_text": "\n".join(text_lines),
    }


def _replace_text_in_xml_paragraphs(root: ET.Element, p_tag: str, t_tag: str, old: str, new: str) -> int:
    """Replace *old* with *new* across paragraph text elements, handling direct and split runs."""
    replaced = 0
    for p_el in root.iter(p_tag):
        t_els = list(p_el.iter(t_tag))
        if not t_els:
            continue
        orig_joined = "".join(t.text or "" for t in t_els)
        total_hits = orig_joined.count(old)
        if total_hits == 0:
            continue
        direct_hits = sum((t.text or "").count(old) for t in t_els)
        if direct_hits == total_hits:
            for t_el in t_els:
                txt = t_el.text or ""
                if old in txt:
                    count = txt.count(old)
                    updated = txt.replace(old, new)
                    t_el.text = updated
                    if updated.startswith(" ") or updated.endswith(" "):
                        t_el.set(f"{{{_XML_NS}}}space", "preserve")
                    replaced += count
        else:
            updated = orig_joined.replace(old, new)
            t_els[0].text = updated
            if updated.startswith(" ") or updated.endswith(" "):
                t_els[0].set(f"{{{_XML_NS}}}space", "preserve")
            for other in t_els[1:]:
                other.text = ""
            replaced += total_hits
    return replaced


def _apply_xlsx_set_cell(members: dict[str, bytes], edit: dict[str, Any]) -> int:
    sheet_sel = edit.get("sheet", 1)
    cell_raw = str(edit.get("cell", ""))
    value = edit.get("value", "")
    cell_ref, col_idx, row_num = _parse_cell_ref(cell_raw)

    sheet_entries = _resolve_xlsx_sheet_entries(members)
    target_path: str | None = None
    if isinstance(sheet_sel, int):
        for idx, _, mpath in sheet_entries:
            if idx == sheet_sel:
                target_path = mpath
                break
    elif isinstance(sheet_sel, str):
        for _, name, mpath in sheet_entries:
            if name == sheet_sel:
                target_path = mpath
                break
    if target_path is None:
        raise ValueError(f"Worksheet not found: {sheet_sel!r}")

    ws_root = _parse_xml_safely(members[target_path])
    sheet_data = ws_root.find(f"{{{_X_NS}}}sheetData")
    if sheet_data is None:
        sheet_data = ET.SubElement(ws_root, f"{{{_X_NS}}}sheetData")

    row_tag = f"{{{_X_NS}}}row"
    cell_tag = f"{{{_X_NS}}}c"

    target_row: ET.Element | None = None
    insert_row_idx = len(sheet_data)
    for i, r_el in enumerate(sheet_data):
        if r_el.tag != row_tag:
            continue
        r_attr = r_el.attrib.get("r", "")
        if r_attr.isdigit():
            r_val = int(r_attr)
            if r_val == row_num:
                target_row = r_el
                break
            if r_val > row_num:
                insert_row_idx = i
                break
    if target_row is None:
        target_row = ET.Element(row_tag, {"r": str(row_num)})
        sheet_data.insert(insert_row_idx, target_row)

    target_cell: ET.Element | None = None
    insert_cell_idx = len(target_row)
    for i, c_el in enumerate(target_row):
        if c_el.tag != cell_tag:
            continue
        existing_ref = c_el.attrib.get("r", "")
        if existing_ref.upper() == cell_ref:
            target_cell = c_el
            break
        m = _CELL_REF_RE.match(existing_ref)
        if m and _col_to_index(m.group(1)) > col_idx:
            insert_cell_idx = i
            break
    if target_cell is None:
        target_cell = ET.Element(cell_tag, {"r": cell_ref})
        target_row.insert(insert_cell_idx, target_cell)

    for child in list(target_cell):
        target_cell.remove(child)

    if isinstance(value, str) and value.startswith("="):
        target_cell.attrib.pop("t", None)
        f_el = ET.SubElement(target_cell, f"{{{_X_NS}}}f")
        f_el.text = value[1:]
    elif isinstance(value, bool):
        target_cell.set("t", "b")
        v_el = ET.SubElement(target_cell, f"{{{_X_NS}}}v")
        v_el.text = "1" if value else "0"
    elif isinstance(value, (int, float)):
        target_cell.attrib.pop("t", None)
        v_el = ET.SubElement(target_cell, f"{{{_X_NS}}}v")
        v_el.text = str(value)
    else:
        sval = str(value)
        target_cell.set("t", "inlineStr")
        is_el = ET.SubElement(target_cell, f"{{{_X_NS}}}is")
        t_el = ET.SubElement(is_el, f"{{{_X_NS}}}t")
        t_el.text = sval
        if sval.startswith(" ") or sval.endswith(" "):
            t_el.set(f"{{{_XML_NS}}}space", "preserve")

    members[target_path] = ET.tostring(ws_root, encoding="utf-8", xml_declaration=True)
    return 1


def _build_zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return buf.getvalue()


class OOXMLDocumentEngine:
    """Zero-COM, zero-macro OOXML reader and preview-gated atomic editor."""

    def __init__(self, *, preview_ttl_s: float = _DEFAULT_PREVIEW_TTL_S) -> None:
        self._preview_ttl_s = max(1.0, float(preview_ttl_s))
        self._lock = threading.Lock()
        self._previews: dict[str, _PreviewRecord] = {}

    def _validate_path(self, path: str | Path) -> tuple[Path, str]:
        p = Path(path)
        ext = p.suffix.lower()
        if ext in BANNED_MACRO_EXTS:
            raise ValueError(f"Macro-enabled Office format is forbidden: {ext}")
        if ext not in ALLOWED_OOXML_EXTS:
            raise ValueError(f"Unsupported OOXML extension: {ext!r}")
        _reject_symlink_or_reparse_ancestors(p, label="document path")
        if not p.exists():
            raise FileNotFoundError(f"Document not found: {p}")
        if not p.is_file():
            raise ValueError(f"Path is not a regular file: {p}")
        resolved = p.resolve()
        res_ext = resolved.suffix.lower()
        if res_ext in BANNED_MACRO_EXTS:
            raise ValueError(f"Macro-enabled Office format is forbidden: {res_ext}")
        if res_ext not in ALLOWED_OOXML_EXTS:
            raise ValueError(f"Unsupported OOXML extension: {res_ext!r}")
        return (resolved, ext)

    def _load_members(self, path: Path) -> tuple[bytes, dict[str, bytes]]:
        raw_bytes = _read_regular_file_bytes(path, max_bytes=MAX_DECOMPRESSED_BYTES + 2 * 1024 * 1024)
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            members = _validate_zip_safely(zf)
        return (raw_bytes, members)

    def _extract_by_ext(self, ext: str, members: dict[str, bytes]) -> dict[str, Any]:
        if ext == ".docx":
            return _extract_docx(members)
        if ext == ".xlsx":
            return _extract_xlsx(members)
        if ext == ".pptx":
            return _extract_pptx(members)
        raise ValueError(f"Unsupported OOXML extension: {ext!r}")

    def _prune_expired_locked(self, now: float) -> None:
        expired = [tok for tok, rec in self._previews.items() if now - rec.created_at > self._preview_ttl_s]
        for tok in expired:
            self._previews.pop(tok, None)
        while len(self._previews) >= _MAX_PENDING_PREVIEWS:
            oldest = next(iter(self._previews))
            self._previews.pop(oldest, None)

    def read_document(self, path: str | Path, *, max_chars: int = 16_000) -> dict[str, Any]:
        """Read text and structure from a ``.docx``, ``.xlsx``, or ``.pptx`` file."""
        canonical, ext = self._validate_path(path)
        _, members = self._load_members(canonical)
        extracted = self._extract_by_ext(ext, members)
        full_text: str = extracted.pop("full_text")
        truncated = max_chars > 0 and len(full_text) > max_chars
        text = full_text[:max_chars] if truncated else full_text
        return {
            "ok": True,
            "format": ext.lstrip("."),
            "path": str(canonical),
            **extracted,
            "text": text,
            "truncated": truncated,
        }

    def preview_edit(self, path: str | Path, edits: list[dict[str, Any]]) -> dict[str, Any]:
        """Compute an in-memory edit preview, unified diff, and single-use apply token."""
        if not isinstance(edits, list) or not edits:
            raise ValueError("edits must be a non-empty list of edit operations")
        canonical, ext = self._validate_path(path)
        raw_bytes, orig_members = self._load_members(canonical)
        orig_sha256 = hashlib.sha256(raw_bytes).hexdigest()

        before_text: str = self._extract_by_ext(ext, orig_members)["full_text"]
        updated_members = dict(orig_members)
        changes = 0

        for edit in edits:
            if not isinstance(edit, dict):
                raise ValueError("Each edit entry must be a dict")
            op = str(edit.get("op", ""))
            if op == "replace_text":
                if ext not in (".docx", ".pptx"):
                    raise ValueError(f"replace_text is not supported for {ext}")
                old = str(edit.get("old", ""))
                new = str(edit.get("new", ""))
                if not old:
                    raise ValueError("replace_text requires non-empty 'old' string")
                if ext == ".docx":
                    doc_root = _parse_xml_safely(updated_members["word/document.xml"])
                    changes += _replace_text_in_xml_paragraphs(doc_root, f"{{{_W_NS}}}p", f"{{{_W_NS}}}t", old, new)
                    updated_members["word/document.xml"] = ET.tostring(doc_root, encoding="utf-8", xml_declaration=True)
                else:
                    slide_filter = edit.get("slide")
                    slide_paths = sorted(
                        (
                            (int(m.group(1)), mname)
                            for mname in updated_members
                            if (m := _SLIDE_PATH_RE.match(mname)) is not None
                        ),
                        key=lambda item: item[0],
                    )
                    for slide_idx, spath in slide_paths:
                        if slide_filter is not None and int(slide_filter) != slide_idx:
                            continue
                        s_root = _parse_xml_safely(updated_members[spath])
                        hit = _replace_text_in_xml_paragraphs(s_root, f"{{{_A_NS}}}p", f"{{{_A_NS}}}t", old, new)
                        if hit:
                            changes += hit
                            updated_members[spath] = ET.tostring(s_root, encoding="utf-8", xml_declaration=True)
            elif op == "append_paragraph":
                if ext != ".docx":
                    raise ValueError(f"append_paragraph is only supported for .docx, not {ext}")
                text_val = str(edit.get("text", ""))
                doc_root = _parse_xml_safely(updated_members["word/document.xml"])
                body = doc_root.find(f"{{{_W_NS}}}body")
                if body is None:
                    raise ValueError("Invalid .docx: missing w:body")
                p_el = ET.Element(f"{{{_W_NS}}}p")
                r_el = ET.SubElement(p_el, f"{{{_W_NS}}}r")
                t_el = ET.SubElement(r_el, f"{{{_W_NS}}}t")
                t_el.text = text_val
                if text_val.startswith(" ") or text_val.endswith(" "):
                    t_el.set(f"{{{_XML_NS}}}space", "preserve")
                # Keep w:sectPr as final child of w:body per OOXML schema.
                if len(body) > 0 and body[-1].tag == f"{{{_W_NS}}}sectPr":
                    body.insert(len(body) - 1, p_el)
                else:
                    body.append(p_el)
                updated_members["word/document.xml"] = ET.tostring(doc_root, encoding="utf-8", xml_declaration=True)
                changes += 1
            elif op == "set_cell":
                if ext != ".xlsx":
                    raise ValueError(f"set_cell is only supported for .xlsx, not {ext}")
                changes += _apply_xlsx_set_cell(updated_members, edit)
            else:
                raise ValueError(f"Unsupported OOXML edit op: {op!r}")

        after_text: str = self._extract_by_ext(ext, updated_members)["full_text"]
        diff_text = "".join(
            difflib.unified_diff(
                before_text.splitlines(keepends=True),
                after_text.splitlines(keepends=True),
                fromfile=f"a/{canonical.name}",
                tofile=f"b/{canonical.name}",
            )
        )
        diff_sha256 = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()
        updated_zip_bytes = _build_zip_bytes(updated_members)

        token = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self._lock:
            self._prune_expired_locked(now)
            self._previews[token] = _PreviewRecord(
                canonical_path=canonical,
                orig_sha256=orig_sha256,
                diff_sha256=diff_sha256,
                updated_zip_bytes=updated_zip_bytes,
                created_at=now,
            )

        return {
            "ok": True,
            "path": str(canonical),
            "format": ext.lstrip("."),
            "preview_token": token,
            "diff": diff_text,
            "orig_sha256": orig_sha256,
            "diff_sha256": diff_sha256,
            "changes": changes,
            "expires_in_s": int(self._preview_ttl_s),
        }

    def apply_edit(
        self,
        path: str | Path,
        preview_token: str,
        *,
        backup_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Atomically apply a previewed edit after validating single-use token and SHA-256."""
        canonical, _ = self._validate_path(path)
        now = time.monotonic()
        with self._lock:
            record = self._previews.pop(preview_token, None)
        if record is None:
            raise ValueError("Invalid, expired, or already-used preview token")
        if now - record.created_at > self._preview_ttl_s:
            raise ValueError("Preview token expired")
        if record.canonical_path != canonical:
            raise ValueError("Preview token does not match target document path")

        current_bytes = _read_regular_file_bytes(canonical, max_bytes=MAX_DECOMPRESSED_BYTES + 2 * 1024 * 1024)
        current_sha256 = hashlib.sha256(current_bytes).hexdigest()
        if current_sha256 != record.orig_sha256:
            raise ValueError("Document was modified since preview (SHA-256 mismatch)")

        bdir = Path(backup_dir) if backup_dir is not None else canonical.parent / ".simmy_backups"
        _reject_symlink_or_reparse_ancestors(bdir, label="backup directory")
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = f"{record.orig_sha256[:12]}.{int(time.time() * 1000)}.{secrets.token_hex(3)}"
        backup_path = bdir / f"{canonical.stem}.{stamp}.bak{canonical.suffix}"
        _atomic_write_bytes(backup_path, current_bytes)
        _atomic_write_bytes(canonical, record.updated_zip_bytes)

        new_sha256 = hashlib.sha256(record.updated_zip_bytes).hexdigest()
        return {
            "ok": True,
            "path": str(canonical),
            "backup_path": str(backup_path),
            "orig_sha256": record.orig_sha256,
            "new_sha256": new_sha256,
            "diff_sha256": record.diff_sha256,
            "bytes_written": len(record.updated_zip_bytes),
            "undo_ops": [
                {
                    "op": "restore_backup",
                    "path": str(canonical),
                    "backup_path": str(backup_path),
                    "expected_sha256": record.orig_sha256,
                }
            ],
        }


# ===========================================================================
# 3. Pure-Python PDF Text Extractor
# ===========================================================================

_PDF_SKIP_FILTERS = (
    b"/DCTDecode",
    b"/JPXDecode",
    b"/JBIG2Decode",
    b"/CCITTFaxDecode",
    b"/Crypt",
)
_PDF_STREAM_RE = re.compile(rb"(?<=[\s>\]])stream(?:\r\n|\n)")
_PDF_LENGTH_RE = re.compile(rb"/Length\s+(\d+)(?!\s+\d+\s+R)\b")
_PDF_BFCHAR_BLOCK_RE = re.compile(rb"beginbfchar\b(.*?)endbfchar\b", re.DOTALL)
_PDF_BFRANGE_BLOCK_RE = re.compile(rb"beginbfrange\b(.*?)endbfrange\b", re.DOTALL)
_PDF_HEX_PAIR_RE = re.compile(rb"<([0-9A-Fa-f\s]+)>\s*<([0-9A-Fa-f\s]+)>")
_PDF_BFRANGE_ENTRY_RE = re.compile(
    rb"<([0-9A-Fa-f\s]+)>\s*<([0-9A-Fa-f\s]+)>\s*(?:<([0-9A-Fa-f\s]+)>|\[([^\]]*)\])",
    re.DOTALL,
)
_PDF_HEX_TOKEN_RE = re.compile(rb"<([0-9A-Fa-f\s]+)>")
_PDF_FLATE_FILTER_RE = re.compile(rb"/(?:FlateDecode|Fl)(?=[\s/\[\]<>()]|$)")


def _extract_preceding_pdf_dict(raw: bytes, stream_pos: int) -> bytes:
    """Locate the ``<< ... >>`` dictionary immediately preceding a ``stream`` keyword (16 KB cap)."""
    min_pos = max(0, stream_pos - _MAX_PDF_DICT_SCAN_BYTES)
    i = stream_pos - 1
    while i >= min_pos and raw[i] in b" \t\r\n":
        i -= 1
    if i < min_pos + 1 or raw[i - 1 : i + 1] != b">>":
        return b""
    depth = 1
    end = i + 1
    i -= 2
    while i >= min_pos + 1:
        pair = raw[i - 1 : i + 1]
        if pair == b">>":
            depth += 1
            i -= 2
            continue
        if pair == b"<<":
            depth -= 1
            if depth == 0:
                return raw[i - 1 : end]
            i -= 2
            continue
        i -= 1
    return b""


def _inflate_pdf_stream_bounded(data: bytes, remaining_budget: int) -> bytes | None:
    """Inflate a FlateDecode stream enforcing *remaining_budget*; skip corrupt data gracefully."""
    if remaining_budget < 0:
        raise ValueError("PDF FlateDecode decompression bomb limit exceeded")
    decomp = zlib.decompressobj()
    try:
        out = decomp.decompress(data, remaining_budget + 1)
        if len(out) > remaining_budget or decomp.unconsumed_tail:
            raise ValueError("PDF FlateDecode decompression bomb limit exceeded")
        tail = decomp.flush(remaining_budget + 1 - len(out))
        if len(out) + len(tail) > remaining_budget:
            raise ValueError("PDF FlateDecode decompression bomb limit exceeded")
        return out + tail
    except zlib.error:
        return None


def _hex_to_utf16_str(hex_bytes: bytes) -> str:
    clean = re.sub(rb"\s+", b"", hex_bytes)
    if not clean:
        return ""
    if len(clean) % 2 == 1:
        clean += b"0"
    try:
        raw = bytes.fromhex(clean.decode("ascii"))
    except ValueError:
        return ""
    if len(raw) == 1:
        return chr(raw[0])
    if len(raw) % 2 == 1:
        raw = b"\x00" + raw
    return raw.decode("utf-16-be", errors="replace")


def _parse_tounicode_cmap(
    stream_bytes: bytes,
    cmap: dict[bytes, str],
    *,
    max_entries: int = MAX_CMAP_ENTRIES,
) -> None:
    """Parse ``beginbfchar`` and ``beginbfrange`` mappings into *cmap* with strict entry/overflow bounds."""
    if len(cmap) >= max_entries:
        return
    for block in _PDF_BFCHAR_BLOCK_RE.findall(stream_bytes):
        if len(cmap) >= max_entries:
            return
        for src_h, dst_h in _PDF_HEX_PAIR_RE.findall(block):
            if len(cmap) >= max_entries:
                return
            src_clean = re.sub(rb"\s+", b"", src_h)
            if not src_clean or len(src_clean) > 16:
                continue
            if len(src_clean) % 2 == 1:
                src_clean = b"0" + src_clean
            try:
                src_key = bytes.fromhex(src_clean.decode("ascii"))
            except ValueError:
                continue
            cmap[src_key] = _hex_to_utf16_str(dst_h)

    for block in _PDF_BFRANGE_BLOCK_RE.findall(stream_bytes):
        if len(cmap) >= max_entries:
            return
        for m in _PDF_BFRANGE_ENTRY_RE.finditer(block):
            if len(cmap) >= max_entries:
                return
            s_clean = re.sub(rb"\s+", b"", m.group(1))
            e_clean = re.sub(rb"\s+", b"", m.group(2))
            if not s_clean or not e_clean or len(s_clean) > 16 or len(e_clean) > 16:
                continue
            if len(s_clean) % 2 == 1:
                s_clean = b"0" + s_clean
            if len(e_clean) % 2 == 1:
                e_clean = b"0" + e_clean
            key_len = max(len(s_clean), len(e_clean)) // 2
            try:
                start_code = int(s_clean, 16)
                end_code = int(e_clean, 16)
            except ValueError:
                continue
            if end_code < start_code or (end_code - start_code) > max_entries:
                continue
            dst_single = m.group(3)
            dst_array = m.group(4)
            if dst_single is not None:
                d_clean = re.sub(rb"\s+", b"", dst_single)
                if not d_clean or len(d_clean) > 16:
                    continue
                if len(d_clean) % 2 == 1:
                    d_clean = b"0" + d_clean
                dst_len = max(2, len(d_clean) // 2)
                try:
                    dst_base = int(d_clean, 16)
                except ValueError:
                    continue
                for offset in range(end_code - start_code + 1):
                    if len(cmap) >= max_entries:
                        return
                    dst_int = dst_base + offset
                    if not (0 <= dst_int <= 0xFFFFFFFF):
                        break
                    try:
                        src_key = (start_code + offset).to_bytes(key_len, "big")
                        dst_bytes = dst_int.to_bytes(dst_len, "big", signed=False)
                    except (OverflowError, ValueError):
                        break
                    cmap[src_key] = dst_bytes.decode("utf-16-be", errors="replace")
            elif dst_array is not None:
                items = _PDF_HEX_TOKEN_RE.findall(dst_array)
                for offset, item_h in enumerate(items):
                    if len(cmap) >= max_entries:
                        return
                    if start_code + offset > end_code:
                        break
                    try:
                        src_key = (start_code + offset).to_bytes(key_len, "big")
                    except (OverflowError, ValueError):
                        break
                    cmap[src_key] = _hex_to_utf16_str(item_h)


def _unescape_pdf_literal(data: bytes) -> bytes:
    """Decode PDF literal string escapes (``\\n``, ``\\r``, ``\\t``, octal ``\\ddd``, ``\\(``, etc.)."""
    out = bytearray()
    n = len(data)
    i = 0
    while i < n:
        b = data[i]
        if b != 0x5C:  # backslash
            out.append(b)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        nxt = data[i]
        if nxt == ord("n"):
            out.append(0x0A)
            i += 1
        elif nxt == ord("r"):
            out.append(0x0D)
            i += 1
        elif nxt == ord("t"):
            out.append(0x09)
            i += 1
        elif nxt == ord("b"):
            out.append(0x08)
            i += 1
        elif nxt == ord("f"):
            out.append(0x0C)
            i += 1
        elif nxt in (ord("("), ord(")"), ord("\\")):
            out.append(nxt)
            i += 1
        elif nxt == 0x0D:
            i += 2 if (i + 1 < n and data[i + 1] == 0x0A) else 1
        elif nxt == 0x0A:
            i += 1
        elif 0x30 <= nxt <= 0x37:  # octal 1..3 digits
            end = min(n, i + 3)
            j = i
            while j < end and 0x30 <= data[j] <= 0x37:
                j += 1
            out.append(int(data[i:j], 8) & 0xFF)
            i = j
        else:
            out.append(nxt)
            i += 1
    return bytes(out)


def _decode_pdf_text_bytes(raw_bytes: bytes, *, is_hex: bool, cmap: dict[bytes, str], cmap_lens: list[int]) -> str:
    if not raw_bytes:
        return ""
    if raw_bytes.startswith(b"\xfe\xff"):
        return raw_bytes[2:].decode("utf-16-be", errors="replace")
    if cmap:
        out: list[str] = []
        i = 0
        n = len(raw_bytes)
        matched_any = False
        while i < n:
            hit = False
            for klen in cmap_lens:
                if i + klen <= n:
                    mapped = cmap.get(raw_bytes[i : i + klen])
                    if mapped is not None:
                        out.append(mapped)
                        i += klen
                        hit = True
                        matched_any = True
                        break
            if not hit:
                if is_hex and i + 2 <= n and raw_bytes[i] == 0:
                    out.append(chr(raw_bytes[i + 1]))
                    i += 2
                else:
                    out.append(chr(raw_bytes[i]))
                    i += 1
        if matched_any:
            return "".join(out)
    if (
        is_hex
        and len(raw_bytes) >= 2
        and len(raw_bytes) % 2 == 0
        and all(raw_bytes[k] == 0 for k in range(0, len(raw_bytes), 2))
    ):
        return raw_bytes.decode("utf-16-be", errors="replace")
    return raw_bytes.decode("latin-1", errors="replace")


def _extract_text_from_content_stream(stream: bytes, cmap: dict[bytes, str], cmap_lens: list[int]) -> str:
    """Tokenize ``BT ... ET`` text objects and decode ``Tj``, ``TJ``, ``'``, ``\"`` operators."""
    n = len(stream)
    i = 0
    in_bt = False
    operands: list[tuple[str, Any]] = []
    chunks: list[str] = []

    def _emit_str(kind: str, payload: bytes) -> None:
        txt = _decode_pdf_text_bytes(payload, is_hex=(kind == "hex"), cmap=cmap, cmap_lens=cmap_lens)
        if txt:
            chunks.append(txt)

    def _read_literal(pos: int) -> tuple[bytes, int]:
        # pos points right after opening '('
        depth = 1
        start = pos
        while pos < n and depth > 0:
            b = stream[pos]
            if b == 0x5C:  # backslash escape
                pos += 2
                continue
            if b == ord("("):
                depth += 1
            elif b == ord(")"):
                depth -= 1
                if depth == 0:
                    return (_unescape_pdf_literal(stream[start:pos]), pos + 1)
            pos += 1
        return (_unescape_pdf_literal(stream[start:n]), n)

    def _read_hex(pos: int) -> tuple[bytes, int]:
        # pos points right after opening '<'
        end = stream.find(b">", pos)
        if end < 0:
            return (b"", n)
        clean = re.sub(rb"\s+", b"", stream[pos:end])
        if len(clean) % 2 == 1:
            clean += b"0"
        try:
            decoded = bytes.fromhex(clean.decode("ascii"))
        except ValueError:
            decoded = b""
        return (decoded, end + 1)

    def _read_array(pos: int) -> tuple[list[tuple[str, Any]], int]:
        items: list[tuple[str, Any]] = []
        while pos < n:
            b = stream[pos]
            if b in b" \t\r\n\x00\x0c":
                pos += 1
                continue
            if b == ord("]"):
                return (items, pos + 1)
            if b == ord("("):
                val, pos = _read_literal(pos + 1)
                items.append(("lit", val))
                continue
            if b == ord("<"):
                if pos + 1 < n and stream[pos + 1] == ord("<"):
                    pos += 2
                    continue
                val, pos = _read_hex(pos + 1)
                items.append(("hex", val))
                continue
            if b == ord("%"):
                nl = stream.find(b"\n", pos)
                pos = n if nl < 0 else nl + 1
                continue
            # Number or other token
            start = pos
            while pos < n and stream[pos] not in b" \t\r\n\x00\x0c()<>[]{}/%":
                pos += 1
            tok = stream[start:pos]
            if pos == start:
                pos += 1
                continue
            try:
                items.append(("num", float(tok)))
            except ValueError:
                pass
        return (items, n)

    while i < n:
        b = stream[i]
        if b in b" \t\r\n\x00\x0c":
            i += 1
            continue
        if b == ord("%"):
            nl = stream.find(b"\n", i)
            i = n if nl < 0 else nl + 1
            continue
        if b == ord("("):
            lit_bytes, i = _read_literal(i + 1)
            if in_bt:
                operands.append(("lit", lit_bytes))
            continue
        if b == ord("<"):
            if i + 1 < n and stream[i + 1] == ord("<"):
                i += 2
                continue
            hex_bytes, i = _read_hex(i + 1)
            if in_bt:
                operands.append(("hex", hex_bytes))
            continue
        if b == ord("["):
            arr_items, i = _read_array(i + 1)
            if in_bt:
                operands.append(("arr", arr_items))
            continue
        if b in (ord(">"), ord("]")):
            i += 1
            continue
        if b == ord("/"):
            i += 1
            start = i
            while i < n and stream[i] not in b" \t\r\n\x00\x0c()<>[]{}/%":
                i += 1
            if in_bt:
                operands.append(("name", stream[start:i]))
            continue
        if b in (ord("'"), ord('"')):
            i += 1
            if in_bt and operands:
                if chunks and not chunks[-1].endswith("\n"):
                    chunks.append("\n")
                kind, payload = operands[-1]
                if kind in ("lit", "hex"):
                    _emit_str(kind, payload)
            operands.clear()
            continue

        start = i
        while i < n and stream[i] not in b" \t\r\n\x00\x0c()<>[]{}/%'\"":
            i += 1
        token = stream[start:i]
        if not token:
            i += 1
            continue

        if token == b"BT":
            in_bt = True
            operands.clear()
            continue
        if token == b"ET":
            in_bt = False
            operands.clear()
            if chunks and not chunks[-1].endswith("\n"):
                chunks.append("\n")
            continue

        if not in_bt:
            continue

        if token == b"Tj":
            if operands:
                kind, payload = operands[-1]
                if kind in ("lit", "hex"):
                    _emit_str(kind, payload)
            operands.clear()
        elif token == b"TJ":
            if operands and operands[-1][0] == "arr":
                for item_kind, item_val in operands[-1][1]:
                    if item_kind in ("lit", "hex"):
                        _emit_str(item_kind, item_val)
                    elif item_kind == "num" and item_val < -120.0:
                        if chunks and not chunks[-1].endswith((" ", "\n", "\t")):
                            chunks.append(" ")
            operands.clear()
        elif token == b"T*":
            if chunks and not chunks[-1].endswith("\n"):
                chunks.append("\n")
            operands.clear()
        elif token in (b"Td", b"TD"):
            if len(operands) >= 2 and operands[-1][0] == "num":
                ty = operands[-1][1]
                if abs(ty) > 1e-3 and chunks and not chunks[-1].endswith("\n"):
                    chunks.append("\n")
            operands.clear()
        else:
            try:
                num_val = float(token)
                operands.append(("num", num_val))
            except ValueError:
                operands.clear()

    return "".join(chunks)


def extract_pdf_text(path: str | Path, *, max_chars: int = 16_000) -> dict[str, Any]:
    """Pure-Python PDF text extractor with strict raw-size and zlib bomb caps."""
    p = Path(path)
    raw = _read_regular_file_bytes(p, max_bytes=MAX_PDF_BYTES)
    if not raw.startswith(b"%PDF-"):
        raise ValueError("Invalid PDF file: missing %PDF- header")

    decoded_streams: list[bytes] = []
    total_inflated = 0
    stream_count = 0

    for m in _PDF_STREAM_RE.finditer(raw):
        stream_start = m.end()
        hdr_dict = _extract_preceding_pdf_dict(raw, m.start())

        # Skip image XObjects and non-text binary codecs gracefully.
        if b"/Subtype" in hdr_dict and b"/Image" in hdr_dict:
            continue
        if any(flt in hdr_dict for flt in _PDF_SKIP_FILTERS):
            continue

        stream_bytes: bytes | None = None
        len_m = _PDF_LENGTH_RE.search(hdr_dict)
        if len_m is not None:
            declared_len = int(len_m.group(1))
            end_pos = stream_start + declared_len
            if 0 <= declared_len and end_pos <= len(raw):
                after = raw[end_pos : end_pos + 32].lstrip(b" \t\r\n")
                if after.startswith(b"endstream"):
                    stream_bytes = raw[stream_start:end_pos]

        if stream_bytes is None:
            end_idx = raw.find(b"endstream", stream_start)
            if end_idx < 0:
                continue
            chunk = raw[stream_start:end_idx]
            if chunk.endswith(b"\r\n"):
                chunk = chunk[:-2]
            elif chunk.endswith(b"\n") or chunk.endswith(b"\r"):
                chunk = chunk[:-1]
            stream_bytes = chunk

        stream_count += 1
        is_flate = _PDF_FLATE_FILTER_RE.search(hdr_dict) is not None
        if is_flate:
            inflated = _inflate_pdf_stream_bounded(stream_bytes, MAX_PDF_INFLATE_BYTES - total_inflated)
            if inflated is None:
                continue
            total_inflated += len(inflated)
            if total_inflated > MAX_PDF_INFLATE_BYTES:
                raise ValueError("PDF FlateDecode decompression bomb limit exceeded")
            decoded_streams.append(inflated)
        else:
            decoded_streams.append(stream_bytes)

    cmap: dict[bytes, str] = {}
    content_streams: list[bytes] = []
    for st_bytes in decoded_streams:
        if b"beginbfchar" in st_bytes or b"beginbfrange" in st_bytes or b"begincmap" in st_bytes:
            if len(cmap) < MAX_CMAP_ENTRIES:
                _parse_tounicode_cmap(st_bytes, cmap)
        else:
            content_streams.append(st_bytes)

    cmap_lens = sorted({len(k) for k in cmap}, reverse=True)
    extracted_parts: list[str] = []
    for st_bytes in content_streams:
        if b"BT" not in st_bytes:
            continue
        part = _extract_text_from_content_stream(st_bytes, cmap, cmap_lens).strip()
        if part:
            extracted_parts.append(part)

    full_text = "\n".join(extracted_parts)
    truncated = max_chars > 0 and len(full_text) > max_chars
    text = full_text[:max_chars] if truncated else full_text
    return {
        "ok": True,
        "format": "pdf",
        "text": text,
        "truncated": truncated,
        "stream_count": stream_count,
    }


# ===========================================================================
# 4. Explorer-Fenced Recycle-Bin IFileOperation (WinSDK COM ABI + Sandbox)
# ===========================================================================

# Verified WinSDK ShObjIdl_core.h COM GUIDs
CLSID_FileOperation = GUID.from_string("{3ad05575-8857-4850-9277-11b85bdb8e09}")
IID_IFileOperation = GUID.from_string("{947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8}")
IID_IShellItem = GUID.from_string("{43826d1e-e718-42ee-bc55-a1e261c37bfe}")

# Exact 0-based COM vtable slots (verified against ShObjIdl_core.h)
VTABLE_UNKNOWN_QUERYINTERFACE = 0
VTABLE_UNKNOWN_ADDREF = 1
VTABLE_UNKNOWN_RELEASE = 2

VTABLE_FILEOP_SET_OPERATION_FLAGS = 5
VTABLE_FILEOP_RENAME_ITEM = 12
VTABLE_FILEOP_MOVE_ITEM = 14
VTABLE_FILEOP_COPY_ITEM = 16
VTABLE_FILEOP_DELETE_ITEM = 18
VTABLE_FILEOP_PERFORM_OPERATIONS = 21
VTABLE_FILEOP_GET_ANY_OPERATIONS_ABORTED = 22

# COM apartment & IFileOperation flags
COINIT_APARTMENTTHREADED = 0x2
COINIT_DISABLE_OLE1DDE = 0x4
COINIT_STA_FLAGS = COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE

FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400
FOFX_RECYCLEONDELETE = 0x00080000
SAFE_RECYCLE_FLAGS = FOF_ALLOWUNDO | FOF_SILENT | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOFX_RECYCLEONDELETE
_DEFAULT_STA_TIMEOUT_S = 15.0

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

WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        "conin$",
        "conout$",
        "clock$",
        *(f"com{i}" for i in range(0, 10)),
        *(f"lpt{i}" for i in range(0, 10)),
    }
)
_WINDOWS_ILLEGAL_CHARS_RE = re.compile(r'[<>:"|?*\x00-\x1f]')


def _com_vtable_call_win(obj_ptr: int, slot: int, restype: Any, argtypes: tuple[Any, ...], *args: Any) -> Any:
    """Invoke a COM interface vtable method at *slot* on Windows."""
    vtable_ptr = ctypes.cast(ctypes.c_void_p(obj_ptr), ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(ctypes.c_void_p(vtable_ptr), ctypes.POINTER(ctypes.c_void_p))[slot]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)  # type: ignore[attr-defined]
    return proto(fn_addr)(ctypes.c_void_p(obj_ptr), *args)


def _run_on_sta_thread(
    fn: Callable[[], tuple[bool, str]],
    *,
    timeout_s: float = _DEFAULT_STA_TIMEOUT_S,
) -> tuple[bool, str]:
    """Execute *fn* strictly on a fresh dedicated STA worker thread with a bounded timeout."""
    result_box: list[tuple[bool, str]] = []
    err_box: list[BaseException] = []

    def _worker() -> None:
        try:
            result_box.append(fn())
        except BaseException as exc:  # pragma: no cover - defensive capture
            err_box.append(exc)

    t = threading.Thread(target=_worker, name="simmy-ifileop-sta", daemon=True)
    t.start()
    t.join(timeout=max(0.01, float(timeout_s)))
    if t.is_alive():
        return (False, f"IFileOperation STA thread timed out after {timeout_s:.1f}s")
    if err_box:
        raise err_box[0]
    return result_box[0] if result_box else (False, "STA worker returned no result")


def _recycle_via_ifileoperation_backend(
    path: Path,
    *,
    ole32: Any,
    shell32: Any,
    vtable_caller: Callable[..., Any],
    timeout_s: float = _DEFAULT_STA_TIMEOUT_S,
) -> tuple[bool, str]:
    """Execute the full STA ``IFileOperation`` Recycle Bin sequence against COM bindings."""
    target_str = str(path)

    def _sta_body() -> tuple[bool, str]:
        hr_init = int(ole32.CoInitializeEx(None, COINIT_STA_FLAGS))
        should_uninit = hr_init in (S_OK, S_FALSE)
        if hr_init < 0:
            return (False, f"CoInitializeEx(STA) failed: 0x{hr_init & 0xFFFFFFFF:08X}")

        fileop_ptr = 0
        item_ptr = 0
        try:
            fo_out = ctypes.c_void_p()
            hr = int(
                ole32.CoCreateInstance(
                    ctypes.byref(CLSID_FileOperation),
                    None,
                    CLSCTX_INPROC_SERVER,
                    ctypes.byref(IID_IFileOperation),
                    ctypes.byref(fo_out),
                )
            )
            if hr < 0 or not fo_out.value:
                return (False, f"CoCreateInstance(CLSID_FileOperation) failed: 0x{hr & 0xFFFFFFFF:08X}")
            fileop_ptr = int(fo_out.value)

            item_out = ctypes.c_void_p()
            hr = int(
                shell32.SHCreateItemFromParsingName(
                    target_str,
                    None,
                    ctypes.byref(IID_IShellItem),
                    ctypes.byref(item_out),
                )
            )
            if hr < 0 or not item_out.value:
                return (False, f"SHCreateItemFromParsingName failed: 0x{hr & 0xFFFFFFFF:08X}")
            item_ptr = int(item_out.value)

            hr = int(
                vtable_caller(
                    fileop_ptr,
                    VTABLE_FILEOP_SET_OPERATION_FLAGS,
                    ctypes.c_int32,
                    (ctypes.c_uint32,),
                    SAFE_RECYCLE_FLAGS,
                )
            )
            if hr < 0:
                return (False, f"IFileOperation::SetOperationFlags failed: 0x{hr & 0xFFFFFFFF:08X}")

            hr = int(
                vtable_caller(
                    fileop_ptr,
                    VTABLE_FILEOP_DELETE_ITEM,
                    ctypes.c_int32,
                    (ctypes.c_void_p, ctypes.c_void_p),
                    ctypes.c_void_p(item_ptr),
                    None,
                )
            )
            if hr < 0:
                return (False, f"IFileOperation::DeleteItem failed: 0x{hr & 0xFFFFFFFF:08X}")

            hr = int(
                vtable_caller(
                    fileop_ptr,
                    VTABLE_FILEOP_PERFORM_OPERATIONS,
                    ctypes.c_int32,
                    (),
                )
            )
            if hr < 0:
                return (False, f"IFileOperation::PerformOperations failed: 0x{hr & 0xFFFFFFFF:08X}")

            aborted = ctypes.c_int32(0)
            hr = int(
                vtable_caller(
                    fileop_ptr,
                    VTABLE_FILEOP_GET_ANY_OPERATIONS_ABORTED,
                    ctypes.c_int32,
                    (ctypes.POINTER(ctypes.c_int32),),
                    ctypes.byref(aborted),
                )
            )
            if hr < 0:
                return (False, f"IFileOperation::GetAnyOperationsAborted failed: 0x{hr & 0xFFFFFFFF:08X}")
            if aborted.value:
                return (False, "IFileOperation recycle aborted")
            return (True, "recycled")
        finally:
            if item_ptr:
                try:
                    vtable_caller(item_ptr, VTABLE_UNKNOWN_RELEASE, ctypes.c_uint32, ())
                except Exception:
                    pass
            if fileop_ptr:
                try:
                    vtable_caller(fileop_ptr, VTABLE_UNKNOWN_RELEASE, ctypes.c_uint32, ())
                except Exception:
                    pass
            if should_uninit:
                ole32.CoUninitialize()

    return _run_on_sta_thread(_sta_body, timeout_s=timeout_s)


def recycle_via_ifileoperation(path: Path) -> tuple[bool, str]:
    """Send *path* to the Windows Recycle Bin on a dedicated STA thread via ``IFileOperation``.

    Never calls ``os.unlink`` or ``shutil.rmtree``.
    """
    target = Path(path)
    if not IS_WIN:
        return (False, "IFileOperation Recycle Bin requires Windows")

    ole32 = ctypes.WinDLL("ole32", use_last_error=True)  # type: ignore[attr-defined]
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)  # type: ignore[attr-defined]
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_int32
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_int32
    shell32.SHCreateItemFromParsingName.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_void_p,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    shell32.SHCreateItemFromParsingName.restype = ctypes.c_int32

    return _recycle_via_ifileoperation_backend(
        target,
        ole32=ole32,
        shell32=shell32,
        vtable_caller=_com_vtable_call_win,
    )


_NamesArg = str | list[str]


def _normalize_names_arg(names: _NamesArg) -> list[str]:
    if isinstance(names, str):
        return [names]
    if not isinstance(names, list) or not names:
        raise ValueError("names must be a non-empty string or list of strings")
    return [str(n) for n in names]


class SafeExplorerFiles:
    """Strictly fenced file operations rooted at an approved Explorer folder.

    - Refuses sensitive roots (``.ssh``, ``.aws``, ``Windows``, ``AppData``, etc.).
    - Rejects absolute paths, UNC/``\\\\?\\``, ``..``, ADS ``:``, Windows reserved
      device names (``CON``..``LPT9``), and symlinks/NTFS junctions at any ancestor.
    - Never overwrites existing files/destinations and NEVER hard-deletes
      (recycles exclusively via ``recycle_fn`` / ``recycle_via_ifileoperation``).
    """

    def __init__(
        self,
        root: Path | str,
        *,
        recycle_fn: Callable[[Path], tuple[bool, str]] | None = None,
    ) -> None:
        raw_root = Path(root)
        _reject_symlink_or_reparse_ancestors(raw_root, label="sandbox root")
        if not raw_root.exists():
            raise FileNotFoundError(f"Sandbox root does not exist: {raw_root}")
        if not raw_root.is_dir():
            raise ValueError(f"Sandbox root is not a directory: {raw_root}")

        resolved = raw_root.resolve()
        if resolved.parent == resolved:
            raise ValueError(f"Refusing to root SafeExplorerFiles at filesystem root: {resolved}")

        for candidate in (raw_root, resolved):
            low_parts = [part.lower() for part in candidate.parts]
            for idx, part_low in enumerate(low_parts):
                if (
                    part_low == "appdata"
                    and idx + 2 < len(low_parts)
                    and low_parts[idx + 1] == "local"
                    and low_parts[idx + 2] == "temp"
                ):
                    continue
                if part_low in SENSITIVE_DIR_NAMES:
                    raise ValueError(
                        f"Refusing to root SafeExplorerFiles inside sensitive directory: {candidate.parts[idx]!r}"
                    )

        self.root: Path = resolved
        self._recycle_fn: Callable[[Path], tuple[bool, str]] = recycle_fn or recycle_via_ifileoperation

    def _validate_segment(self, seg: str) -> None:
        if not seg or seg in (".", ".."):
            raise ValueError(f"Invalid or traversal path segment rejected: {seg!r}")
        if ":" in seg:
            raise ValueError(f"NTFS Alternate Data Stream ':' rejected: {seg!r}")
        if _WINDOWS_ILLEGAL_CHARS_RE.search(seg):
            raise ValueError(f"Windows illegal or control character rejected: {seg!r}")
        if seg.endswith((" ", ".")):
            raise ValueError(f"Trailing dot or space in path segment rejected: {seg!r}")
        base = seg.split(".", 1)[0].rstrip(" \t").lower()
        if base in WINDOWS_RESERVED_NAMES:
            raise ValueError(f"Windows reserved device name rejected: {seg!r}")
        if seg.lower() in SENSITIVE_DIR_NAMES:
            raise ValueError(f"Sensitive directory segment rejected: {seg!r}")

    def _resolve_fenced(self, rel: str | Path, *, allow_root: bool = False) -> Path:
        raw = str(rel)
        if "\x00" in raw:
            raise ValueError("NUL byte in path rejected")
        if raw.strip() == "":
            if allow_root:
                if _is_symlink_or_reparse(self.root):
                    raise ValueError("Sandbox root became a symlink or junction")
                return self.root
            raise ValueError("Empty path rejected")
        if allow_root and raw == ".":
            if _is_symlink_or_reparse(self.root):
                raise ValueError("Sandbox root became a symlink or junction")
            return self.root
        if raw.startswith(("\\\\", "//", "/", "\\")):
            raise ValueError(f"Absolute or UNC path rejected: {raw!r}")
        if ":" in raw:
            raise ValueError(f"Drive letter or NTFS ADS ':' rejected: {raw!r}")
        if Path(raw).is_absolute():
            raise ValueError(f"Absolute path rejected: {raw!r}")

        parts = re.split(r"[\\/]", raw)
        if any(p == "" for p in parts):
            raise ValueError(f"Empty path segment rejected: {raw!r}")

        if _is_symlink_or_reparse(self.root):
            raise ValueError("Sandbox root became a symlink or junction")

        cur = self.root
        for seg in parts:
            self._validate_segment(seg)
            cur = cur / seg
            if _is_symlink_or_reparse(cur):
                raise ValueError(f"Symlink or NTFS junction rejected: {cur}")

        resolved = cur.resolve()
        if not resolved.is_relative_to(self.root):
            raise ValueError(f"Path escapes sandbox root: {raw!r}")
        if not allow_root and resolved == self.root:
            raise ValueError("Target path cannot be the sandbox root itself")
        return cur

    def list(self, subdir: str = "") -> dict[str, Any]:
        """List non-symlink entries in *subdir* (or sandbox root)."""
        target = self._resolve_fenced(subdir, allow_root=True)
        if not target.exists():
            raise FileNotFoundError(f"Directory not found: {target}")
        if not target.is_dir():
            raise ValueError(f"Path is not a directory: {target}")

        entries: list[dict[str, Any]] = []
        for child in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            if _is_symlink_or_reparse(child):
                continue
            is_dir = child.is_dir()
            size = 0 if is_dir else child.stat().st_size
            entries.append(
                {
                    "name": child.name,
                    "rel": child.relative_to(self.root).as_posix(),
                    "is_dir": is_dir,
                    "size": size,
                }
            )
        return {
            "ok": True,
            "root": str(self.root),
            "path": str(target),
            "entries": entries,
        }

    def mkdir(self, names: _NamesArg) -> dict[str, Any]:
        """Create one or more directories inside the sandbox without overwriting files."""
        items = _normalize_names_arg(names)
        targets = [self._resolve_fenced(item) for item in items]

        # Pre-validate all targets and their ancestors before mutating.
        for target in targets:
            cur = self.root
            for part in target.relative_to(self.root).parts:
                cur = cur / part
                if _is_symlink_or_reparse(cur):
                    raise ValueError(f"Symlink or NTFS junction rejected: {cur}")
                if cur.exists() and not cur.is_dir():
                    raise FileExistsError(f"Cannot create directory over existing file: {cur}")

        created: list[Path] = []
        already_existed: list[Path] = []
        for target in targets:
            if target.exists():
                already_existed.append(target)
                continue
            cur = self.root
            for part in target.relative_to(self.root).parts:
                cur = cur / part
                if not cur.exists():
                    cur.mkdir()
                    created.append(cur)

        undo_ops = [{"op": "recycle", "path": str(p)} for p in reversed(created)]
        return {
            "ok": True,
            "created": [str(p) for p in created],
            "already_existed": [str(p) for p in already_existed],
            "undo_ops": undo_ops,
        }

    def move(self, names: _NamesArg, dest: str) -> dict[str, Any]:
        """Move files/folders into *dest* inside the sandbox without overwriting."""
        items = _normalize_names_arg(names)
        dest_dir = self._resolve_fenced(dest, allow_root=True)
        if not dest_dir.exists() or not dest_dir.is_dir():
            raise FileNotFoundError(f"Destination directory does not exist: {dest_dir}")

        existing_folded = {child.name.casefold() for child in dest_dir.iterdir()}
        plan: list[tuple[Path, Path]] = []
        seen_dsts: set[str] = set()
        for item in items:
            src = self._resolve_fenced(item)
            if not src.exists():
                raise FileNotFoundError(f"Source path not found: {src}")
            dst = dest_dir / src.name
            dst_rel = dst.relative_to(self.root).as_posix()
            dst = self._resolve_fenced(dst_rel)
            if dst == src:
                raise ValueError(f"Source and destination are identical: {src}")
            if src.is_dir() and dest_dir.is_relative_to(src):
                raise ValueError(f"Cannot move directory into itself: {src} -> {dest_dir}")
            dst_folded = dst.name.casefold()
            if dst.exists() or _is_symlink_or_reparse(dst) or dst_folded in existing_folded:
                raise FileExistsError(f"Destination already exists (overwrite refused): {dst}")
            if dst_folded in seen_dsts:
                raise FileExistsError(f"Duplicate destination in move batch: {dst}")
            seen_dsts.add(dst_folded)
            plan.append((src, dst))

        moved: list[dict[str, str]] = []
        undo_ops: list[dict[str, str]] = []
        for src, dst in plan:
            os.rename(src, dst)
            moved.append({"from": str(src), "to": str(dst)})
            undo_ops.append({"op": "move", "src": str(dst), "dst": str(src)})

        return {
            "ok": True,
            "moved": moved,
            "undo_ops": list(reversed(undo_ops)),
        }

    def rename(self, name: str, new_name: str) -> dict[str, Any]:
        """Rename a file or directory within its parent folder without overwriting."""
        src = self._resolve_fenced(name)
        if not src.exists():
            raise FileNotFoundError(f"Source path not found: {src}")
        if "/" in new_name or "\\" in new_name:
            raise ValueError(f"rename new_name must not contain path separators: {new_name!r}")
        self._validate_segment(new_name)

        parent_rel = src.parent.relative_to(self.root)
        dst_rel = (parent_rel / new_name).as_posix() if str(parent_rel) != "." else new_name
        dst = self._resolve_fenced(dst_rel)
        if dst == src:
            raise ValueError("New name matches existing name")
        existing_siblings = {child.name.casefold() for child in src.parent.iterdir() if child != src}
        if dst.exists() or _is_symlink_or_reparse(dst) or dst.name.casefold() in existing_siblings:
            raise FileExistsError(f"Destination already exists (overwrite refused): {dst}")

        os.rename(src, dst)
        return {
            "ok": True,
            "old_path": str(src),
            "new_path": str(dst),
            "undo_ops": [{"op": "rename", "src": str(dst), "dst": str(src)}],
        }

    def recycle(self, names: _NamesArg) -> dict[str, Any]:
        """Send files/folders to the Recycle Bin via ``recycle_fn`` (never hard-deletes)."""
        items = _normalize_names_arg(names)
        targets: list[Path] = []
        for item in items:
            target = self._resolve_fenced(item)
            if not target.exists():
                raise FileNotFoundError(f"Target path not found: {target}")
            targets.append(target)

        recycled: list[str] = []
        failed: list[dict[str, str]] = []
        undo_ops: list[dict[str, str]] = []
        for target in targets:
            ok, detail = self._recycle_fn(target)
            if ok:
                recycled.append(str(target))
                undo_ops.append({"op": "restore_from_recycle_bin", "path": str(target)})
            else:
                failed.append({"path": str(target), "error": detail})

        return {
            "ok": len(failed) == 0,
            "recycled": recycled,
            "failed": failed,
            "undo_ops": list(reversed(undo_ops)),
        }
