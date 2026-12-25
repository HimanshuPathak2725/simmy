"""Comprehensive security, ABI, and functional tests for Wave 3 docs & diagrams.

Covers:
- ``simmy.docs_and_files``: OOXML ``.docx``/``.xlsx``/``.pptx`` read &
  preview-gated atomic edit, ZIP/XML security guards, pure-Python PDF text
  extractor, ``IFileOperation`` COM ABI + dedicated STA thread execution, and
  ``SafeExplorerFiles`` strict path fencing.
- ``simmy.diagram_paste``: flowchart & chart layout, Excalidraw clipboard JSON,
  draw.io ``mxGraphModel`` XML escaping, and pure-Python ``RawImage`` PNG
  rendering verified via ``simmy.win_wic.decode_image``.
- Static AST hygiene: forbids ``.emit`` / ``.request`` and banned third-party
  imports (Pillow, Office COM, external PDF/OOXML packages).
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest

from simmy import diagram_paste, docs_and_files
from simmy.diagram_paste import (
    detect_target_format,
    layout_diagram,
    prepare_diagram_paste,
    to_drawio_xml,
    to_excalidraw_json,
    to_png_bytes,
)
from simmy.docs_and_files import (
    BANNED_MACRO_EXTS,
    CLSID_FileOperation,
    COINIT_APARTMENTTHREADED,
    COINIT_DISABLE_OLE1DDE,
    FOF_ALLOWUNDO,
    FOF_NOCONFIRMATION,
    FOF_NOERRORUI,
    FOF_SILENT,
    FOFX_RECYCLEONDELETE,
    IID_IFileOperation,
    IID_IShellItem,
    MAX_CMAP_ENTRIES,
    MAX_DECOMPRESSED_BYTES,
    MAX_PDF_INFLATE_BYTES,
    MAX_ZIP_ENTRIES,
    SAFE_RECYCLE_FLAGS,
    VTABLE_FILEOP_COPY_ITEM,
    VTABLE_FILEOP_DELETE_ITEM,
    VTABLE_FILEOP_GET_ANY_OPERATIONS_ABORTED,
    VTABLE_FILEOP_MOVE_ITEM,
    VTABLE_FILEOP_PERFORM_OPERATIONS,
    VTABLE_FILEOP_RENAME_ITEM,
    VTABLE_FILEOP_SET_OPERATION_FLAGS,
    VTABLE_UNKNOWN_RELEASE,
    OOXMLDocumentEngine,
    SafeExplorerFiles,
    _extract_preceding_pdf_dict,
    _parse_tounicode_cmap,
    _parse_xml_safely,
    _recycle_via_ifileoperation_backend,
    _run_on_sta_thread,
    _validate_zip_safely,
    extract_pdf_text,
)
from simmy.win_wic import GUID, decode_image

# ===========================================================================
# Synthetic OOXML & PDF Builders (pure stdlib)
# ===========================================================================

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_X_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _make_docx(
    path: Path, paragraphs: list[str], tables: list[list[list[str]]] | None = None, *, split_first: bool = False
) -> Path:
    body_parts: list[str] = []
    for idx, para in enumerate(paragraphs):
        if split_first and idx == 0 and len(para) > 6:
            mid = len(para) // 2
            body_parts.append(
                f'<w:p><w:r><w:t xml:space="preserve">{para[:mid]}</w:t></w:r>'
                f'<w:r><w:t xml:space="preserve">{para[mid:]}</w:t></w:r></w:p>'
            )
        else:
            body_parts.append(f"<w:p><w:r><w:t>{para}</w:t></w:r></w:p>")
    for tbl in tables or []:
        tr_xml = []
        for row in tbl:
            tc_xml = "".join(f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>" for cell in row)
            tr_xml.append(f"<w:tr>{tc_xml}</w:tr>")
        body_parts.append(f"<w:tbl>{''.join(tr_xml)}</w:tbl>")
    body_parts.append("<w:sectPr/>")
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W_NS}"><w:body>{"".join(body_parts)}</w:body></w:document>'
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return path


def _make_xlsx(path: Path) -> Path:
    shared_strings = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<sst xmlns="{_X_NS}" count="2" uniqueCount="2">'
        f"<si><t>Quarter</t></si>"
        f"<si><t>Revenue</t></si>"
        f"</sst>"
    )
    workbook = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<workbook xmlns="{_X_NS}" xmlns:r="{_R_NS}">'
        f"<sheets>"
        f'<sheet name="Summary" sheetId="1" r:id="rId1"/>'
        f'<sheet name="Notes" sheetId="2" r:id="rId2"/>'
        f"</sheets>"
        f"</workbook>"
    )
    rels = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{_PKG_REL_NS}">'
        f'<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Target="worksheets/sheet2.xml"/>'
        f"</Relationships>"
    )
    sheet1 = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_X_NS}"><sheetData>'
        f'<row r="1">'
        f'<c r="A1" t="s"><v>0</v></c>'
        f'<c r="B1" t="s"><v>1</v></c>'
        f"</row>"
        f'<row r="2">'
        f'<c r="A2" t="inlineStr"><is><t>Q1</t></is></c>'
        f'<c r="B2"><v>120</v></c>'
        f'<c r="C2"><f>B2*2</f><v>240</v></c>'
        f"</row>"
        f"</sheetData></worksheet>"
    )
    sheet2 = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_X_NS}"><sheetData>'
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>Reviewed</t></is></c></row>'
        f"</sheetData></worksheet>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sharedStrings.xml", shared_strings.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", rels.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", sheet1.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet2.xml", sheet2.encode("utf-8"))
    return path


def _make_pptx(path: Path, slides: dict[int, list[str]]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        for slide_num, paras in slides.items():
            p_xml = "".join(f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in paras)
            xml_body = (
                f'<?xml version="1.0" encoding="UTF-8"?>'
                f'<p:sld xmlns:p="{_P_NS}" xmlns:a="{_A_NS}"><p:cSld><p:spTree>'
                f"<p:sp><p:txBody>{p_xml}</p:txBody></p:sp>"
                f"</p:spTree></p:cSld></p:sld>"
            )
            zf.writestr(f"ppt/slides/slide{slide_num}.xml", xml_body.encode("utf-8"))
    return path


def _build_pdf(streams: list[tuple[bytes, bytes]]) -> bytes:
    """Build a minimal valid PDF containing ``(dict_extra_bytes, stream_bytes)`` objects."""
    parts = [b"%PDF-1.4\n"]
    for idx, (extra_dict, payload) in enumerate(streams, start=1):
        hdr = f"{idx} 0 obj\n<< /Length {len(payload)} ".encode("ascii") + extra_dict + b" >>\nstream\n"
        parts.append(hdr + payload + b"\nendstream\nendobj\n")
    parts.append(b"%%EOF\n")
    return b"".join(parts)


# ===========================================================================
# 1. OOXML Functional Tests (.docx / .xlsx / .pptx Read + Preview/Apply Edit)
# ===========================================================================


def test_ooxml_read_docx_xlsx_pptx(tmp_path: Path) -> None:
    engine = OOXMLDocumentEngine()

    # .docx with paragraphs + table
    docx_path = _make_docx(
        tmp_path / "memo.docx",
        paragraphs=["Quarterly Report", "Revenue grew 25%."],
        tables=[[["Region", "Sales"], ["North", "500"], ["South", "700"]]],
    )
    doc = engine.read_document(docx_path)
    assert doc["ok"] is True
    assert doc["format"] == "docx"
    assert doc["paragraphs"] == ["Quarterly Report", "Revenue grew 25%."]
    assert doc["tables"] == [[["Region", "Sales"], ["North", "500"], ["South", "700"]]]
    assert "Region | Sales" in doc["text"]
    assert doc["truncated"] is False

    # .xlsx with shared strings, inline strings, numeric values, and formulas
    xlsx_path = _make_xlsx(tmp_path / "budget.xlsx")
    wb = engine.read_document(xlsx_path)
    assert wb["ok"] is True
    assert wb["format"] == "xlsx"
    assert [s["name"] for s in wb["sheets"]] == ["Summary", "Notes"]
    assert wb["sheets"][0]["cells"]["A1"] == "Quarter"
    assert wb["sheets"][0]["cells"]["B1"] == "Revenue"
    assert wb["sheets"][0]["cells"]["A2"] == "Q1"
    assert wb["sheets"][0]["cells"]["B2"] == "120"
    assert wb["sheets"][0]["formulas"]["C2"] == "B2*2"
    assert wb["sheets"][1]["cells"]["A1"] == "Reviewed"
    assert "=B2*2" in wb["text"]

    # .pptx verifying numeric slide sort (slide2 before slide10!)
    pptx_path = _make_pptx(
        tmp_path / "deck.pptx",
        {
            10: ["Slide Ten Closing"],
            1: ["Welcome Deck", "Agenda"],
            2: ["Slide Two Details"],
        },
    )
    deck = engine.read_document(pptx_path)
    assert deck["ok"] is True
    assert deck["format"] == "pptx"
    assert [s["index"] for s in deck["slides"]] == [1, 2, 10]
    assert deck["text"].index("[Slide 1]") < deck["text"].index("[Slide 2]") < deck["text"].index("[Slide 10]")

    # Truncation guard
    short = engine.read_document(docx_path, max_chars=12)
    assert short["truncated"] is True
    assert len(short["text"]) == 12


def test_ooxml_preview_and_apply_docx_xlsx_pptx_with_guards(tmp_path: Path) -> None:
    engine = OOXMLDocumentEngine()
    backups = tmp_path / "backups"

    # --- .docx: split-run replace_text + append_paragraph ---
    docx_path = _make_docx(tmp_path / "proposal.docx", ["Hello Old World"], split_first=True)
    orig_bytes = docx_path.read_bytes()
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()

    prev = engine.preview_edit(
        docx_path,
        [
            {"op": "replace_text", "old": "Old World", "new": "New World"},
            {"op": "append_paragraph", "text": "Approved by team."},
        ],
    )
    assert prev["ok"] is True
    assert prev["orig_sha256"] == orig_sha
    assert "-Hello Old World" in prev["diff"]
    assert "+Hello New World" in prev["diff"]
    assert "+Approved by team." in prev["diff"]
    # Original file MUST remain untouched during preview
    assert docx_path.read_bytes() == orig_bytes

    applied = engine.apply_edit(docx_path, prev["preview_token"], backup_dir=backups)
    assert applied["ok"] is True
    backup_file = Path(applied["backup_path"])
    assert backup_file.is_file()
    assert backup_file.read_bytes() == orig_bytes
    assert applied["undo_ops"][0]["op"] == "restore_backup"

    after = engine.read_document(docx_path)
    assert after["paragraphs"] == ["Hello New World", "Approved by team."]

    # Single-use token replay MUST be rejected
    with pytest.raises(ValueError, match="already-used|Invalid"):
        engine.apply_edit(docx_path, prev["preview_token"], backup_dir=backups)

    # Stale SHA-256 rejection if modified externally between preview and apply
    prev2 = engine.preview_edit(docx_path, [{"op": "append_paragraph", "text": "Extra"}])
    _make_docx(docx_path, ["Externally edited!"])
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        engine.apply_edit(docx_path, prev2["preview_token"], backup_dir=backups)

    # Wrong-path token rejection
    other_docx = _make_docx(tmp_path / "other.docx", ["Other doc"])
    prev3 = engine.preview_edit(docx_path, [{"op": "append_paragraph", "text": "Line"}])
    with pytest.raises(ValueError, match="does not match"):
        engine.apply_edit(other_docx, prev3["preview_token"], backup_dir=backups)

    # --- .xlsx: set_cell (numeric, string, formula) ---
    xlsx_path = _make_xlsx(tmp_path / "plan.xlsx")
    xprev = engine.preview_edit(
        xlsx_path,
        [
            {"op": "set_cell", "sheet": 1, "cell": "B2", "value": 999},
            {"op": "set_cell", "sheet": "Summary", "cell": "D2", "value": "Updated"},
            {"op": "set_cell", "sheet": 1, "cell": "E2", "value": "=B2+1"},
        ],
    )
    assert "+A2: Q1 | B2: 999" in xprev["diff"]
    xapp = engine.apply_edit(xlsx_path, xprev["preview_token"], backup_dir=backups)
    assert xapp["ok"] is True
    xread = engine.read_document(xlsx_path)
    assert xread["sheets"][0]["cells"]["B2"] == "999"
    assert xread["sheets"][0]["cells"]["D2"] == "Updated"
    assert xread["sheets"][0]["formulas"]["E2"] == "B2+1"

    # --- .pptx: replace_text ---
    pptx_path = _make_pptx(tmp_path / "slides.pptx", {1: ["Draft Title"], 2: ["Draft Footer"]})
    pprev = engine.preview_edit(pptx_path, [{"op": "replace_text", "old": "Draft", "new": "Final"}])
    assert "-Draft Title" in pprev["diff"]
    assert "+Final Title" in pprev["diff"]
    papp = engine.apply_edit(pptx_path, pprev["preview_token"], backup_dir=backups)
    assert papp["ok"] is True
    pread = engine.read_document(pptx_path)
    assert pread["slides"][0]["text"] == "Final Title"
    assert pread["slides"][1]["text"] == "Final Footer"


# ===========================================================================
# 2. OOXML Security Rejection Tests
# ===========================================================================


@pytest.mark.parametrize("ext", sorted(BANNED_MACRO_EXTS))
def test_ooxml_rejects_banned_macro_extensions(tmp_path: Path, ext: str) -> None:
    engine = OOXMLDocumentEngine()
    p = tmp_path / f"invoice{ext}"
    p.write_bytes(b"PK\x03\x04")
    with pytest.raises(ValueError, match="Macro-enabled"):
        engine.read_document(p)


@pytest.mark.parametrize(
    "bad_member",
    [
        "word/vbaProject.bin",
        "word/VBAPROJECT.BIN",
        "xl/activeX/activeX1.xml",
        "ppt/macros/payload.bin",
    ],
)
def test_ooxml_rejects_macro_and_activex_members(tmp_path: Path, bad_member: str) -> None:
    engine = OOXMLDocumentEngine()
    p = tmp_path / "infected.docx"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("word/document.xml", f'<w:document xmlns:w="{_W_NS}"><w:body/></w:document>')
        zf.writestr(bad_member, b"evil")
    with pytest.raises(ValueError, match="macro or ActiveX"):
        engine.read_document(p)


def test_ooxml_rejects_xxe_doctype_and_entity(tmp_path: Path) -> None:
    xxe_doctype = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><root>&xxe;</root>'
    with pytest.raises(ValueError, match="XXE"):
        _parse_xml_safely(xxe_doctype)

    xxe_entity = b"<?xml version='1.0'?><!entity secret 'boom'><root/>"
    with pytest.raises(ValueError, match="XXE"):
        _parse_xml_safely(xxe_entity)

    # UTF-16 smuggling check
    xxe_utf16 = '<?xml version="1.0"?><!DOCTYPE foo><root/>'.encode("utf-16")
    with pytest.raises(ValueError, match="XXE"):
        _parse_xml_safely(xxe_utf16)

    # Also verify through OOXMLDocumentEngine
    engine = OOXMLDocumentEngine()
    p = tmp_path / "xxe.docx"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("word/document.xml", xxe_doctype)
    with pytest.raises(ValueError, match="XXE"):
        engine.read_document(p)


@pytest.mark.parametrize(
    "bad_name",
    [
        "../evil.txt",
        "word/../../evil.txt",
        "/etc/passwd",
        "\\windows\\evil.txt",
        "D:evil.txt",
    ],
)
def test_ooxml_rejects_zipslip_paths(bad_name: str) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(bad_name, b"payload")
    buf.seek(0)
    with zipfile.ZipFile(buf, "r") as zf:
        with pytest.raises(ValueError, match="ZipSlip"):
            _validate_zip_safely(zf)


def test_ooxml_rejects_zip_symlink_entry() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zi = zipfile.ZipInfo("word/link.xml")
        zi.external_attr = 0o120777 << 16
        zf.writestr(zi, b"/etc/passwd")
    buf.seek(0)
    with zipfile.ZipFile(buf, "r") as zf:
        with pytest.raises(ValueError, match="symlink"):
            _validate_zip_safely(zf)


def test_ooxml_rejects_zip_entry_cap() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(MAX_ZIP_ENTRIES + 1):
            zf.writestr(f"entry_{i}.txt", b"x")
    buf.seek(0)
    with zipfile.ZipFile(buf, "r") as zf:
        with pytest.raises(ValueError, match="entry limit exceeded"):
            _validate_zip_safely(zf)


def test_ooxml_rejects_streaming_zip_bomb_ignoring_spoofed_header(tmp_path: Path) -> None:
    # 1. Real 21 MB deflated zip bomb (~21 KB on disk) rejected via OOXMLDocumentEngine
    bomb_bytes = b"\x00" * (MAX_DECOMPRESSED_BYTES + 1024 * 1024)
    bomb_docx = tmp_path / "bomb.docx"
    with zipfile.ZipFile(bomb_docx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", bomb_bytes)
    assert bomb_docx.stat().st_size < 100_000
    engine = OOXMLDocumentEngine()
    with pytest.raises(ValueError, match="OOXML zip bomb limit exceeded"):
        engine.read_document(bomb_docx)

    # 2. Prove _validate_zip_safely NEVER trusts ZipInfo.file_size header (spoofed to 0)
    class _SpoofedZip:
        def infolist(self) -> list[zipfile.ZipInfo]:
            zi = zipfile.ZipInfo("word/document.xml")
            zi.file_size = 0  # Lying header
            return [zi]

        def open(self, info: zipfile.ZipInfo, mode: str = "r") -> io.BytesIO:
            return io.BytesIO(bomb_bytes)

    with pytest.raises(ValueError, match="OOXML zip bomb limit exceeded"):
        _validate_zip_safely(_SpoofedZip())  # type: ignore[arg-type]


def test_ooxml_rejects_symlink_document(tmp_path: Path) -> None:
    real_doc = _make_docx(tmp_path / "real.docx", ["Hello"])
    link_doc = tmp_path / "link.docx"
    link_doc.symlink_to(real_doc)
    engine = OOXMLDocumentEngine()
    with pytest.raises(ValueError, match="Symlink"):
        engine.read_document(link_doc)


# ===========================================================================
# 3. Pure-Python PDF Text Extractor Tests
# ===========================================================================


def test_pdf_uncompressed_flate_and_tounicode_cmap(tmp_path: Path) -> None:
    # 1. Uncompressed PDF with Tj, TJ kerning, escapes, and quote operator
    uncomp_stream = (
        b"BT\n"
        b"/F1 12 Tf\n"
        b"72 720 Td\n"
        b"(Hello \\(World\\) \\101\\\\B) Tj\n"
        b"0 -14 Td\n"
        b"[(Fast) -200 (Reader)] TJ\n"
        b"(Next Line) '\n"
        b"ET"
    )
    p1 = tmp_path / "plain.pdf"
    p1.write_bytes(_build_pdf([(b"", uncomp_stream)]))
    r1 = extract_pdf_text(p1)
    assert r1["ok"] is True
    assert r1["format"] == "pdf"
    assert r1["stream_count"] == 1
    assert "Hello (World) A\\B" in r1["text"]
    assert "Fast Reader" in r1["text"]
    assert "Next Line" in r1["text"]

    # 2. FlateDecode compressed stream + corrupt stream skipped gracefully
    flate_content = zlib.compress(b"BT (Compressed PDF Text) Tj ET")
    corrupt_content = b"not-valid-zlib-bytes-at-all"
    p2 = tmp_path / "flate.pdf"
    p2.write_bytes(
        _build_pdf(
            [
                (b"/Filter /FlateDecode", corrupt_content),
                (b"/Filter /FlateDecode", flate_content),
            ]
        )
    )
    r2 = extract_pdf_text(p2)
    assert r2["ok"] is True
    assert "Compressed PDF Text" in r2["text"]
    assert r2["stream_count"] == 2

    # 3. /ToUnicode CMap (beginbfchar + beginbfrange) with hex strings
    cmap_stream = (
        b"/CIDInit /ProcSet findresource begin\n"
        b"begincmap\n"
        b"2 beginbfchar\n"
        b"<0001> <0048>\n"  # H
        b"<0002> <0069>\n"  # i
        b"endbfchar\n"
        b"1 beginbfrange\n"
        b"<0010> <0012> <0041>\n"  # A, B, C
        b"endbfrange\n"
        b"endcmap\n"
    )
    hex_content = zlib.compress(b"BT <00010002> Tj (<0010>) Tj [<001000110012>] TJ ET")
    p3 = tmp_path / "cmap.pdf"
    p3.write_bytes(
        _build_pdf(
            [
                (b"/Filter /FlateDecode", zlib.compress(cmap_stream)),
                (b"/Filter /FlateDecode", hex_content),
            ]
        )
    )
    r3 = extract_pdf_text(p3)
    assert r3["ok"] is True
    assert "Hi" in r3["text"]
    assert "ABC" in r3["text"]


def test_pdf_rejects_non_pdf_and_zlib_bomb(tmp_path: Path) -> None:
    not_pdf = tmp_path / "fake.pdf"
    not_pdf.write_bytes(b"Not a PDF document")
    with pytest.raises(ValueError, match="%PDF-"):
        extract_pdf_text(not_pdf)

    # FlateDecode decompression bomb (> 8 MB inflated)
    bomb_stream = zlib.compress(b"A" * (MAX_PDF_INFLATE_BYTES + 65536))
    bomb_pdf = tmp_path / "bomb.pdf"
    bomb_pdf.write_bytes(_build_pdf([(b"/Filter /FlateDecode", bomb_stream)]))
    with pytest.raises(ValueError, match="bomb limit exceeded"):
        extract_pdf_text(bomb_pdf)


# ===========================================================================
# 4. IFileOperation COM ABI, Dedicated STA Execution & SafeExplorerFiles
# ===========================================================================


def test_ifileoperation_abi_constants_and_flags() -> None:
    assert CLSID_FileOperation.to_bytes() == GUID.from_string("{3ad05575-8857-4850-9277-11b85bdb8e09}").to_bytes()
    assert IID_IFileOperation.to_bytes() == GUID.from_string("{947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8}").to_bytes()
    assert IID_IShellItem.to_bytes() == GUID.from_string("{43826d1e-e718-42ee-bc55-a1e261c37bfe}").to_bytes()

    assert VTABLE_UNKNOWN_RELEASE == 2
    assert VTABLE_FILEOP_SET_OPERATION_FLAGS == 5
    assert VTABLE_FILEOP_RENAME_ITEM == 12
    assert VTABLE_FILEOP_MOVE_ITEM == 14
    assert VTABLE_FILEOP_COPY_ITEM == 16
    assert VTABLE_FILEOP_DELETE_ITEM == 18
    assert VTABLE_FILEOP_PERFORM_OPERATIONS == 21
    assert VTABLE_FILEOP_GET_ANY_OPERATIONS_ABORTED == 22

    assert FOF_NOCONFIRMATION == 0x0010
    assert SAFE_RECYCLE_FLAGS == (
        FOF_ALLOWUNDO | FOF_SILENT | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOFX_RECYCLEONDELETE
    )
    assert SAFE_RECYCLE_FLAGS == 0x00080454


def test_ifileoperation_dedicated_sta_execution_and_com_hygiene(tmp_path: Path) -> None:
    caller_tid = threading.get_ident()
    events: list[tuple[Any, ...]] = []
    worker_tids: set[int] = set()

    FAKE_FILEOP_PTR = 0x1001
    FAKE_ITEM_PTR = 0x2002

    class MockOle32:
        def CoInitializeEx(self, reserved: Any, coinit: int) -> int:
            worker_tids.add(threading.get_ident())
            events.append(("CoInitializeEx", coinit))
            return 0

        def CoCreateInstance(self, rclsid: Any, outer: Any, ctx: int, riid: Any, ppv: Any) -> int:
            worker_tids.add(threading.get_ident())
            events.append(("CoCreateInstance", ctx))
            ppv._obj.value = FAKE_FILEOP_PTR
            return 0

        def CoUninitialize(self) -> None:
            worker_tids.add(threading.get_ident())
            events.append(("CoUninitialize",))

    class MockShell32:
        def SHCreateItemFromParsingName(self, path_str: str, pbc: Any, riid: Any, ppv: Any) -> int:
            worker_tids.add(threading.get_ident())
            events.append(("SHCreateItemFromParsingName", path_str))
            ppv._obj.value = FAKE_ITEM_PTR
            return 0

    def mock_vtable(ptr: int, slot: int, restype: Any, argtypes: tuple[Any, ...], *args: Any) -> int:
        worker_tids.add(threading.get_ident())
        events.append(("vcall", ptr, slot))
        if slot == VTABLE_FILEOP_SET_OPERATION_FLAGS:
            assert args[0] == SAFE_RECYCLE_FLAGS
        elif slot == VTABLE_FILEOP_GET_ANY_OPERATIONS_ABORTED:
            args[0]._obj.value = 0
        return 0

    target = tmp_path / "draft.txt"
    target.write_text("hello", encoding="utf-8")

    ok, msg = _recycle_via_ifileoperation_backend(
        target,
        ole32=MockOle32(),
        shell32=MockShell32(),
        vtable_caller=mock_vtable,
    )
    assert ok is True
    assert msg == "recycled"
    # Strictly ran on a SINGLE dedicated STA thread != caller thread
    assert len(worker_tids) == 1
    assert caller_tid not in worker_tids
    # Exact call sequence with Release BEFORE CoUninitialize
    assert events == [
        ("CoInitializeEx", COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE),
        ("CoCreateInstance", 1),
        ("SHCreateItemFromParsingName", str(target)),
        ("vcall", FAKE_FILEOP_PTR, VTABLE_FILEOP_SET_OPERATION_FLAGS),
        ("vcall", FAKE_FILEOP_PTR, VTABLE_FILEOP_DELETE_ITEM),
        ("vcall", FAKE_FILEOP_PTR, VTABLE_FILEOP_PERFORM_OPERATIONS),
        ("vcall", FAKE_FILEOP_PTR, VTABLE_FILEOP_GET_ANY_OPERATIONS_ABORTED),
        ("vcall", FAKE_ITEM_PTR, VTABLE_UNKNOWN_RELEASE),
        ("vcall", FAKE_FILEOP_PTR, VTABLE_UNKNOWN_RELEASE),
        ("CoUninitialize",),
    ]

    # Verify abort flag returns (False, ...) while still releasing everything before CoUninitialize
    events.clear()

    def mock_vtable_aborted(ptr: int, slot: int, restype: Any, argtypes: tuple[Any, ...], *args: Any) -> int:
        events.append(("vcall", ptr, slot))
        if slot == VTABLE_FILEOP_GET_ANY_OPERATIONS_ABORTED:
            args[0]._obj.value = 1
        return 0

    ok2, msg2 = _recycle_via_ifileoperation_backend(
        target,
        ole32=MockOle32(),
        shell32=MockShell32(),
        vtable_caller=mock_vtable_aborted,
    )
    assert ok2 is False
    assert "aborted" in msg2.lower()
    assert events[-3:] == [
        ("vcall", FAKE_ITEM_PTR, VTABLE_UNKNOWN_RELEASE),
        ("vcall", FAKE_FILEOP_PTR, VTABLE_UNKNOWN_RELEASE),
        ("CoUninitialize",),
    ]


def test_safe_explorer_files_operations_and_undo_metadata(tmp_path: Path) -> None:
    sandbox = tmp_path / "workspace"
    sandbox.mkdir()
    (sandbox / "alpha.txt").write_text("a", encoding="utf-8")
    (sandbox / "beta.txt").write_text("b", encoding="utf-8")

    recycled_paths: list[Path] = []

    def fake_recycle(p: Path) -> tuple[bool, str]:
        recycled_paths.append(p)
        return (True, "recycled")

    sef = SafeExplorerFiles(sandbox, recycle_fn=fake_recycle)

    # list
    listed = sef.list()
    assert listed["ok"] is True
    assert [e["name"] for e in listed["entries"]] == ["alpha.txt", "beta.txt"]

    # mkdir
    mk = sef.mkdir(["archive", "reports/q1"])
    assert mk["ok"] is True
    assert (sandbox / "archive").is_dir()
    assert (sandbox / "reports" / "q1").is_dir()
    assert len(mk["undo_ops"]) == 3

    # move
    mv = sef.move(["alpha.txt"], "archive")
    assert mv["ok"] is True
    assert (sandbox / "archive" / "alpha.txt").is_file()
    assert not (sandbox / "alpha.txt").exists()
    assert mv["undo_ops"][0]["op"] == "move"

    # rename
    rn = sef.rename("beta.txt", "beta_renamed.txt")
    assert rn["ok"] is True
    assert (sandbox / "beta_renamed.txt").is_file()
    assert rn["undo_ops"][0]["op"] == "rename"

    # recycle (ONLY via recycle_fn, NEVER hard-deletes)
    rc = sef.recycle(["beta_renamed.txt"])
    assert rc["ok"] is True
    assert recycled_paths == [sandbox.resolve() / "beta_renamed.txt"]
    assert (sandbox / "beta_renamed.txt").exists()  # mock recycle_fn didn't remove; SafeExplorerFiles never unlinks
    assert rc["undo_ops"][0]["op"] == "restore_from_recycle_bin"


def test_safe_explorer_files_security_fences(tmp_path: Path) -> None:
    sandbox = tmp_path / "safe_box"
    sandbox.mkdir()
    (sandbox / "a.txt").write_text("1", encoding="utf-8")
    (sandbox / "b.txt").write_text("2", encoding="utf-8")
    (sandbox / "folder").mkdir()
    (sandbox / "folder" / "a.txt").write_text("existing", encoding="utf-8")

    # Outside file + symlink inside sandbox
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("secret", encoding="utf-8")
    (sandbox / "link_file.txt").symlink_to(outside)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "nested.txt").write_text("nested", encoding="utf-8")
    (sandbox / "link_dir").symlink_to(outside_dir)

    sef = SafeExplorerFiles(sandbox, recycle_fn=lambda p: (True, "ok"))

    # Path traversal, absolute, UNC, ADS, reserved device names, empty, NUL
    bad_inputs = [
        "",
        "   ",
        "../outside_secret.txt",
        "folder/../../outside_secret.txt",
        "/tmp/escape",
        "\\\\server\\share\\file.txt",
        "\\\\?\\D:\\Temp\\file.txt",
        "D:\\Temp\\file.txt",
        "a.txt:hidden_ads",
        "folder:ads/x.txt",
        "CON",
        "NUL",
        "PRN.txt",
        "COM1",
        "LPT9.log",
        "bad\x00name.txt",
        "link_file.txt",
        "link_dir/nested.txt",
    ]
    for bad in bad_inputs:
        with pytest.raises(ValueError):
            sef.recycle([bad])

    # Symlinks are never listed
    listed_names = [e["name"] for e in sef.list()["entries"]]
    assert "link_file.txt" not in listed_names
    assert "link_dir" not in listed_names

    # Overwrite refusals
    with pytest.raises(FileExistsError):
        sef.mkdir(["a.txt"])
    with pytest.raises(FileExistsError):
        sef.move(["a.txt"], "folder")
    with pytest.raises(FileExistsError):
        sef.rename("a.txt", "b.txt")

    # Sensitive directory roots MUST be rejected
    for sensitive in (".ssh", ".aws", ".gnupg", ".kube", ".azure", ".docker", "AppData", "Windows", "Program Files"):
        sdir = tmp_path / sensitive
        sdir.mkdir(exist_ok=True)
        with pytest.raises(ValueError, match="sensitive directory"):
            SafeExplorerFiles(sdir)


# ===========================================================================
# 5. diagram_paste Tests (Layout, Excalidraw, draw.io, Charts & PNG Rendering)
# ===========================================================================


def _boxes_overlap(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return not (
        a["x"] + a["w"] <= b["x"] or b["x"] + b["w"] <= a["x"] or a["y"] + a["h"] <= b["y"] or b["y"] + b["h"] <= a["y"]
    )


def test_diagram_flowchart_layout_excalidraw_drawio_and_png() -> None:
    spec = {
        "title": "Simmy Zero-RCE Pipeline",
        "direction": "right",
        "nodes": [
            {"id": "start", "label": "User Request", "shape": "round", "group": "Ingress"},
            {"id": "guard", "label": "Security Guard Check", "shape": "diamond", "group": "Ingress"},
            {"id": "engine", "label": "Pure Stdlib Engine", "shape": "box", "group": "Core"},
            {"id": "done", "label": "Atomic Output", "shape": "round", "group": "Core"},
        ],
        "edges": [
            {"from": "start", "to": "guard", "label": "validate"},
            {"from": "guard", "to": "engine", "label": "ok"},
            {"from": "engine", "to": "done"},
            {"from": "done", "to": "start", "label": "retry"},  # cycle back-edge safety
        ],
    }

    laid = layout_diagram(spec)
    assert laid["kind"] == "flowchart"
    assert len(laid["nodes"]) == 4
    assert len(laid["edges"]) == 4
    assert len(laid["groups"]) == 2

    # Pairwise non-overlap check on all node bounding boxes
    nodes = laid["nodes"]
    for i in range(len(nodes)):
        for j in range(i + 1, len(nodes)):
            assert not _boxes_overlap(nodes[i], nodes[j]), f"Overlap between {nodes[i]['id']} and {nodes[j]['id']}"

    # Box-edge anchor check: arrow start must NOT be at node center
    node_by_id = {n["id"]: n for n in nodes}
    e0 = laid["edges"][0]
    src = node_by_id[e0["from"]]
    assert (e0["start"][0], e0["start"][1]) != (src["cx"], src["cy"])

    # --- Excalidraw JSON validation ---
    ex_json = to_excalidraw_json(laid)
    ex_data = json.loads(ex_json)
    assert ex_data["type"] == "excalidraw/clipboard"
    assert ex_data["files"] == {}
    elem_types = {el["type"] for el in ex_data["elements"]}
    assert {"rectangle", "diamond", "ellipse", "text", "arrow"} <= elem_types
    elem_by_id = {el["id"]: el for el in ex_data["elements"]}
    bound_texts = [el for el in ex_data["elements"] if el["type"] == "text" and el.get("containerId")]
    assert len(bound_texts) >= 4
    for bt in bound_texts:
        parent = elem_by_id[bt["containerId"]]
        assert any(b["id"] == bt["id"] for b in parent["boundElements"])
    arrows = [el for el in ex_data["elements"] if el["type"] == "arrow"]
    assert len(arrows) == 4
    for arr in arrows:
        assert arr["points"][0] == [0, 0]
        assert arr["startBinding"]["elementId"] in elem_by_id
        assert arr["endBinding"]["elementId"] in elem_by_id

    # --- draw.io XML validation & strict XSS/XML escaping ---
    evil_spec = {
        "title": 'Diagram <script>alert("xss")</script> & More',
        "nodes": [
            {"id": "a", "label": '<img src=x onerror="1"> & "quoted"', "shape": "box"},
            {"id": "b", "label": "Safe > Node", "shape": "diamond"},
        ],
        "edges": [{"from": "a", "to": "b", "label": "x < y & z"}],
    }
    evil_xml = to_drawio_xml(layout_diagram(evil_spec))
    assert "<script>" not in evil_xml
    assert "&lt;script&gt;" in evil_xml
    assert "html=0;" in evil_xml
    xml_root = ET.fromstring(evil_xml)
    assert xml_root.tag == "mxGraphModel"
    cells = xml_root.findall("./root/mxCell")
    vertex_ids = {c.attrib["id"] for c in cells if c.attrib.get("vertex") == "1"}
    edge_cells = [c for c in cells if c.attrib.get("edge") == "1"]
    assert len(edge_cells) == 1
    assert edge_cells[0].attrib["source"] in vertex_ids
    assert edge_cells[0].attrib["target"] in vertex_ids
    values = [c.attrib.get("value", "") for c in cells]
    assert '<img src=x onerror="1"> & "quoted"' in values

    # --- Flowchart PNG rendering verified via win_wic.decode_image ---
    png_bytes = to_png_bytes(laid)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    decoded = decode_image(png_bytes)
    assert decoded.width == laid["width"]
    assert decoded.height == laid["height"]
    assert len(set(decoded.data)) > 10  # high-contrast drawn content, not blank


@pytest.mark.parametrize(
    "chart_spec",
    [
        {
            "title": "Quarterly Revenue",
            "chart": {
                "type": "bar",
                "labels": ["Q1", "Q2", "Q3", "Q4"],
                "series": [
                    {"name": "2025", "values": [120, 150, 180, 210]},
                    {"name": "2026", "values": [140, 190, 220, 260]},
                ],
                "y_label": "USD (k)",
            },
        },
        {
            "title": "Latency Trend",
            "chart": {
                "type": "line",
                "labels": ["Mon", "Tue", "Wed", "Thu", "Fri"],
                "series": [
                    {"name": "P50", "values": [18, 16, 15, 14, 12]},
                    {"name": "P99", "values": [45, 42, 39, 36, 31]},
                ],
                "y_label": "ms",
            },
        },
        {
            "title": "Traffic Share",
            "chart": {
                "type": "pie",
                "labels": ["Direct", "Search", "Referral", "Social"],
                "series": [{"name": "Share", "values": [42, 31, 17, 10]}],
            },
        },
    ],
)
def test_diagram_charts_png_decode_and_exports(chart_spec: dict[str, Any]) -> None:
    laid = layout_diagram(chart_spec)
    assert laid["kind"] == "chart"
    png_bytes = to_png_bytes(laid)
    decoded = decode_image(png_bytes)
    assert decoded.size == (laid["width"], laid["height"])
    assert len(set(decoded.data)) > 12

    # Ensure charts also serialize cleanly to Excalidraw JSON and draw.io XML
    ex_obj = json.loads(to_excalidraw_json(laid))
    assert ex_obj["type"] == "excalidraw/clipboard"
    assert len(ex_obj["elements"]) >= 2
    xml_root = ET.fromstring(to_drawio_xml(laid))
    assert xml_root.tag == "mxGraphModel"


def test_detect_target_format_and_prepare_diagram_paste() -> None:
    assert detect_target_format("Chrome", "Untitled - Excalidraw") == "excalidraw"
    assert detect_target_format("Edge", "architecture.drawio - diagrams.net") == "drawio"
    assert detect_target_format("draw.io", "Flowchart") == "drawio"
    assert detect_target_format("POWERPNT.EXE", "Deck - PowerPoint") == "png"

    spec = {
        "nodes": [{"id": "a", "label": "Start"}, {"id": "b", "label": "Finish"}],
        "edges": [{"from": "a", "to": "b"}],
    }
    res_ex = prepare_diagram_paste(spec, app_name="Chrome", title="Board - Excalidraw")
    assert res_ex["ok"] is True
    assert res_ex["format"] == "excalidraw"
    assert res_ex["payload_text"] is not None
    assert res_ex["png_bytes"] is None
    assert res_ex["node_count"] == 2
    assert res_ex["edge_count"] == 1

    res_dio = prepare_diagram_paste(spec, title="diagram - draw.io")
    assert res_dio["format"] == "drawio"
    assert res_dio["payload_text"] is not None
    assert res_dio["png_bytes"] is None

    res_png = prepare_diagram_paste(spec, app_name="WINWORD.EXE", title="Report.docx")
    assert res_png["format"] == "png"
    assert res_png["payload_text"] is None
    assert res_png["png_bytes"] is not None
    assert decode_image(res_png["png_bytes"]).size == (res_png["width"], res_png["height"])

    with pytest.raises(ValueError, match="Unsupported diagram paste format"):
        prepare_diagram_paste(spec, fmt="svg")


# ===========================================================================
# 6. Static AST Hygiene (No .emit/.request, Zero Banned Dependencies)
# ===========================================================================


@pytest.mark.parametrize("mod", [docs_and_files, diagram_paste])
def test_ast_forbids_emit_request_and_banned_imports(mod: Any) -> None:
    src_path = Path(mod.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))

    banned_imports = {"PIL", "win32com", "pythoncom", "comtypes", "pypdf", "PyPDF2", "fitz", "docx", "openpyxl", "pptx"}

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.name not in ("emit", "request"), (
                f"Forbidden method name {node.name} in {src_path.name}:{node.lineno}"
            )
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in ("emit", "request"), (
                f"Forbidden .{node.func.attr}(...) call in {src_path.name}:{node.lineno}"
            )
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top not in banned_imports, f"Forbidden import {alias.name} in {src_path.name}"
        if isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".", 1)[0]
            assert top not in banned_imports, f"Forbidden from-import {node.module} in {src_path.name}"


def test_ooxml_preview_token_expiry(tmp_path: Path) -> None:
    engine = OOXMLDocumentEngine(preview_ttl_s=1.0)
    p = _make_docx(tmp_path / "exp.docx", ["Hello"])
    prev = engine.preview_edit(p, [{"op": "append_paragraph", "text": "Later"}])
    # Backdate created_at deterministically to avoid sleeping
    with engine._lock:
        engine._previews[prev["preview_token"]].created_at = time.monotonic() - 10.0
    with pytest.raises(ValueError, match="expired"):
        engine.apply_edit(p, prev["preview_token"])


# ===========================================================================
# 7. Adversarial Regression Tests (P1-4, P1-5, P1-6, P1-10, P2-4, P2-1)
# ===========================================================================


def test_safe_explorer_files_dos_variants_symlink_root_ancestor_and_case_collision(tmp_path: Path) -> None:
    sandbox = tmp_path / "workspace"
    sandbox.mkdir()
    (sandbox / "Report.txt").write_text("upper", encoding="utf-8")
    (sandbox / "other.txt").write_text("other", encoding="utf-8")
    (sandbox / "sub1").mkdir()
    (sandbox / "sub2").mkdir()
    (sandbox / "sub1" / "report.txt").write_text("lower", encoding="utf-8")
    (sandbox / "sub1" / "Note.txt").write_text("n1", encoding="utf-8")
    (sandbox / "sub2" / "note.txt").write_text("n2", encoding="utf-8")
    (sandbox / "dest").mkdir()

    sef = SafeExplorerFiles(sandbox, recycle_fn=lambda _p: (True, "recycled"))

    # 1. Reserved DOS names with spaces/tabs, CONIN$/CONOUT$/CLOCK$/COM0/LPT0, illegal Windows chars & ctrl chars
    for bad_name in (
        "CON .txt",
        "NUL\t.log",
        "CONIN$",
        "CONOUT$.txt",
        "CLOCK$",
        "COM0",
        "LPT0.dat",
        "a<b.txt",
        "a>b.txt",
        'a"b.txt',
        "a|b.txt",
        "a?b.txt",
        "a*b.txt",
        "ctrl\x07.txt",
        "ctrl\x1f.txt",
    ):
        with pytest.raises(ValueError):
            sef.rename("other.txt", bad_name)

    # 2. Symlink ancestor of sandbox root rejected in SafeExplorerFiles.__init__
    real_parent = tmp_path / "real_parent"
    real_parent.mkdir()
    (real_parent / "inner").mkdir()
    sym_parent = tmp_path / "sym_parent"
    sym_parent.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(ValueError, match="Symlink"):
        SafeExplorerFiles(sym_parent / "inner")

    # 3. Case-insensitive sibling collisions in move() and rename()
    with pytest.raises(FileExistsError):
        sef.move(["sub1/report.txt"], "")
    with pytest.raises(FileExistsError):
        sef.move(["sub1/Note.txt", "sub2/note.txt"], "dest")
    with pytest.raises(FileExistsError):
        sef.rename("other.txt", "report.txt")


def test_ooxml_rejects_macrosheets_embeddings_content_types_external_rels_and_symlink_ancestors(
    tmp_path: Path,
) -> None:
    engine = OOXMLDocumentEngine()

    # 1. macrosheets/ and embeddings/ members rejected
    for bad_member in ("xl/macrosheets/sheet1.xml", "word/embeddings/oleObject1.bin"):
        p = tmp_path / "bad_member.docx"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("word/document.xml", f'<w:document xmlns:w="{_W_NS}"><w:body/></w:document>')
            zf.writestr(bad_member, b"<payload/>")
        with pytest.raises(ValueError, match="macro or ActiveX"):
            engine.read_document(p)

    # 2. [Content_Types].xml with vbaProject / macroEnabled / xlMacrosheet rejected
    for ct in (
        "application/vnd.ms-office.vbaProject",
        "application/vnd.ms-word.document.macroEnabled.main+xml",
        "application/vnd.ms-excel.xlMacrosheet+xml",
    ):
        p_ct = tmp_path / "bad_ct.docx"
        with zipfile.ZipFile(p_ct, "w") as zf:
            zf.writestr(
                "[Content_Types].xml",
                f'<Types><Override PartName="/word/custom.bin" ContentType="{ct}"/></Types>',
            )
            zf.writestr("word/document.xml", f'<w:document xmlns:w="{_W_NS}"><w:body/></w:document>')
        with pytest.raises(ValueError, match="macro or ActiveX"):
            engine.read_document(p_ct)

    # 3. External template / OLE / externalLink relationships in *.rels rejected
    for rel_type in (
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/attachedTemplate",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLink",
    ):
        p_rel = tmp_path / "bad_rel.docx"
        with zipfile.ZipFile(p_rel, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("word/document.xml", f'<w:document xmlns:w="{_W_NS}"><w:body/></w:document>')
            zf.writestr(
                "word/_rels/settings.xml.rels",
                f'<Relationships xmlns="{_PKG_REL_NS}">'
                f'<Relationship Id="rId1" Type="{rel_type}" Target="http://evil.invalid/x" TargetMode="External"/>'
                f"</Relationships>",
            )
        with pytest.raises(ValueError, match="external template/OLE/link"):
            engine.read_document(p_rel)

    # Benign external hyperlink remains allowed
    p_link = tmp_path / "benign_link.docx"
    with zipfile.ZipFile(p_link, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{_W_NS}"><w:body><w:p><w:r><w:t>Hi</w:t></w:r></w:p></w:body></w:document>',
        )
        zf.writestr(
            "word/_rels/document.xml.rels",
            f'<Relationships xmlns="{_PKG_REL_NS}">'
            f'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            f'Target="https://example.com" TargetMode="External"/>'
            f"</Relationships>",
        )
    assert engine.read_document(p_link)["paragraphs"] == ["Hi"]

    # 4. Symlink parent directory rejected on read_document and apply_edit backup_dir
    real_dir = tmp_path / "real_docs"
    real_dir.mkdir()
    real_docx = _make_docx(real_dir / "memo.docx", ["Hello"])
    sym_dir = tmp_path / "sym_docs"
    sym_dir.symlink_to(real_dir, target_is_directory=True)

    with pytest.raises(ValueError, match="Symlink"):
        engine.read_document(sym_dir / "memo.docx")

    prev = engine.preview_edit(real_docx, [{"op": "append_paragraph", "text": "More"}])
    with pytest.raises(ValueError, match="Symlink"):
        engine.apply_edit(real_docx, prev["preview_token"], backup_dir=sym_dir / "nested_backups")


def test_pdf_bfrange_overflow_cmap_cap_flags_uncompressed_and_dict_scan_bound(tmp_path: Path) -> None:
    # 1. beginbfrange <0000> <0002> <FFFF> does NOT crash with OverflowError
    overflow_cmap = (
        b"begincmap\n"
        b"1 beginbfrange\n"
        b"<0000> <0002> <FFFF>\n"
        b"endbfrange\n"
        b"1 beginbfchar\n"
        b"<0005> <004F>\n"
        b"<0006> <004B>\n"
        b"endbfchar\n"
        b"endcmap\n"
    )
    pdf_ovf = tmp_path / "bfrange_overflow.pdf"
    pdf_ovf.write_bytes(
        _build_pdf(
            [
                (b"", overflow_cmap),
                (b"", b"BT <00050006> Tj ET"),
            ]
        )
    )
    res_ovf = extract_pdf_text(pdf_ovf)
    assert res_ovf["ok"] is True
    assert "OK" in res_ovf["text"]

    # 2. CMap total entries capped at MAX_CMAP_ENTRIES (65,536) across repeated giant ranges
    huge_cmap = (
        b"begincmap\n"
        b"3 beginbfrange\n"
        b"<0000> <FFFF> <0041>\n"
        b"<010000> <01FFFF> <0041>\n"
        b"<020000> <02FFFF> <0041>\n"
        b"endbfrange\n"
        b"endcmap\n"
    )
    cmap: dict[bytes, str] = {}
    _parse_tounicode_cmap(huge_cmap, cmap)
    assert len(cmap) == MAX_CMAP_ENTRIES

    # 3. /Flags and /Flatness in uncompressed stream dictionary MUST NOT falsely trigger FlateDecode
    pdf_flags = tmp_path / "flags_uncompressed.pdf"
    pdf_flags.write_bytes(
        _build_pdf(
            [
                (b"/Flags 4 /Flatness 1", b"BT (Uncompressed With Flags) Tj ET"),
            ]
        )
    )
    res_flags = extract_pdf_text(pdf_flags)
    assert res_flags["ok"] is True
    assert "Uncompressed With Flags" in res_flags["text"]

    # 4. _extract_preceding_pdf_dict backward scan is bounded to 16 KB
    far_dict = b"<< " + (b"A" * 20_000) + b" >>\nstream\n"
    stream_idx = far_dict.index(b"stream")
    assert _extract_preceding_pdf_dict(far_dict, stream_idx) == b""


def test_ifileoperation_sta_timeout_no_c_long_and_mixed_direct_split_run_replace(tmp_path: Path) -> None:
    # 1. Bounded timeout on _run_on_sta_thread
    release_evt = threading.Event()

    def _slow_sta() -> tuple[bool, str]:
        release_evt.wait(2.0)
        return (True, "done")

    try:
        ok, msg = _run_on_sta_thread(_slow_sta, timeout_s=0.05)
        assert ok is False
        assert "timed out" in msg.lower()
    finally:
        release_evt.set()

    # 2. AST check: docs_and_files.py forbids ctypes.windll, c_long, c_ulong and uses WinDLL + c_int32
    src_path = Path(docs_and_files.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    saw_windll = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("windll", "c_long", "c_ulong"), (
                f"Forbidden ctypes attribute .{node.attr} in {src_path.name}:{node.lineno}"
            )
            if node.attr == "WinDLL":
                saw_windll = True
    assert saw_windll is True

    # 3. Mixed direct + split-run replace in the same paragraph AND old-in-new single-pass safety
    mixed_docx = tmp_path / "mixed_runs.docx"
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W_NS}"><w:body>'
        f"<w:p>"
        f'<w:r><w:t xml:space="preserve">alpha </w:t></w:r>'
        f"<w:r><w:t>alp</w:t></w:r>"
        f"<w:r><w:t>ha</w:t></w:r>"
        f"</w:p>"
        f"<w:sectPr/>"
        f"</w:body></w:document>"
    )
    with zipfile.ZipFile(mixed_docx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))

    engine = OOXMLDocumentEngine()
    prev = engine.preview_edit(mixed_docx, [{"op": "replace_text", "old": "alpha", "new": "beta"}])
    assert prev["changes"] == 2
    assert "+beta beta" in prev["diff"]

    prev_self = engine.preview_edit(mixed_docx, [{"op": "replace_text", "old": "alpha", "new": "alpha2"}])
    assert prev_self["changes"] == 2
    assert "+alpha2 alpha2" in prev_self["diff"]


def test_diagram_paste_xml_ctrl_strip_negative_bars_nonfinite_canvas_cap_and_excalidraw_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. draw.io XML strips XML 1.0 illegal control characters so ET.fromstring parses cleanly
    ctrl_spec = {
        "title": "Bad\x00Title\x07\x0b\x0c\x1f",
        "nodes": [
            {"id": "n1", "label": "Node\x01One\x08", "group": "Grp\x0eA"},
            {"id": "n2", "label": "Node\x02Two"},
        ],
        "edges": [{"from": "n1", "to": "n2", "label": "Edge\x03Lbl"}],
    }
    xml_str = to_drawio_xml(layout_diagram(ctrl_spec))
    root = ET.fromstring(xml_str)
    values = [c.attrib.get("value", "") for c in root.findall("./root/mxCell")]
    assert "BadTitle" in values
    assert "NodeOne" in values
    assert "NodeTwo" in values
    assert "EdgeLbl" in values
    assert "GrpA" in values

    # 2. All-negative bar chart: zero_y at top of negative bars, bars extend downward proportionally
    neg_spec = {
        "title": "Drawdown",
        "chart": {
            "type": "bar",
            "labels": ["Q1", "Q2", "Q3"],
            "series": [{"name": "Delta", "values": [-10, -25, -40]}],
        },
    }
    laid_neg = layout_diagram(neg_spec)
    chart_neg = laid_neg["chart"]
    assert chart_neg["y_max"] == 0.0
    zero_y = chart_neg["zero_y"]
    bars = chart_neg["bars"]
    assert len(bars) == 3
    for bar in bars:
        assert bar["y0"] == zero_y
        assert bar["y1"] > zero_y
    assert bars[0]["y1"] < bars[1]["y1"] < bars[2]["y1"]
    png_neg = to_png_bytes(laid_neg)
    assert decode_image(png_neg).size == (laid_neg["width"], laid_neg["height"])

    # 3. Non-finite floats rejected with ValueError
    for bad_val in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="non-finite"):
            layout_diagram(
                {
                    "chart": {
                        "type": "line",
                        "labels": ["A", "B"],
                        "series": [{"name": "S", "values": [1.0, bad_val]}],
                    }
                }
            )

    # 4. Canvas dimensions capped at 4096x4096 before RawImage.new
    seen_sizes: list[tuple[int, int]] = []
    real_new = diagram_paste.RawImage.new

    def _spy_new(mode: str, size: tuple[int, int], color: Any = 0) -> Any:
        seen_sizes.append(size)
        return real_new(mode, (64, 64), color)

    monkeypatch.setattr(diagram_paste.RawImage, "new", staticmethod(_spy_new))
    to_png_bytes({"kind": "flowchart", "width": 50000, "height": 99999, "nodes": [], "edges": [], "groups": []})
    assert seen_sizes == [(4096, 4096)]

    # 5. Excalidraw chart line elements carry binding/arrowhead fields and skip <2-point lines
    line_laid = layout_diagram(
        {
            "chart": {
                "type": "line",
                "labels": ["A", "B", "C"],
                "series": [
                    {"name": "SinglePt", "values": [10]},
                    {"name": "MultiPt", "values": [10, 20, 30]},
                ],
            }
        }
    )
    ex_line = json.loads(to_excalidraw_json(line_laid))
    line_els = [el for el in ex_line["elements"] if el["type"] == "line"]
    line_ids = {el["id"] for el in line_els}
    assert "axis_x" in line_ids and "axis_y" in line_ids
    assert "line_0" not in line_ids  # <2 points skipped
    assert "line_1" in line_ids
    for lel in line_els:
        for required_key in ("startBinding", "endBinding", "startArrowhead", "endArrowhead"):
            assert required_key in lel
            assert lel[required_key] is None
