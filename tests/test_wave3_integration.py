"""Wave 3 end-to-end integration tests for Simmy v0.3 superpowers.

Verifies:
1. Exact 12-tool invariant with extended `files_and_docs` & `annotate_or_diagram` schemas.
2. Instant (<20 ms, 0-API) `/` slash-command short-circuiting in `SimmyHost._handle_submit_text`.
3. Global hotkeys (`Ctrl+Alt+Z` undo, `Ctrl+Alt+A` selection) in `WinTrayHost` & `SimmyHost`.
4. 0-LLM LIFO Undo restoring clipboard, window geometry, and OOXML document edits.
5. `LiveAgent.tool_files_and_docs` (.docx/.pdf read, preview-gated edit, Explorer-fenced ops).
6. `LiveAgent.tool_annotate_or_diagram(action="diagram_paste")` for Excalidraw, draw.io, & PNG.
7. `SimmyHost` `run_skill` 0-token compiled replay + `NegationLock` enforcement.
8. `SimmyHost` `selection_action` fail-closed password refusal & safe text transform/insert.
9. `VFSMemoryStore` pre-compaction flush on `LiveAgent._maybe_rollover()`, `SimmyHost.request_shutdown()`,
   `_handle_clear_chat()`, fenced prompt injection in `_run_track_a_turn()`, timer cleanup, and
   background-first `CuaExecutor` dispatch.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from simmy import win_native, win_uia
from simmy.brain.dual_track import TrackAResult
from simmy.config import Config
from simmy.decide.local import LocalDecider
from simmy.live import tools_win
from simmy.live.agent import LiveAgent, build_live_prompt
from simmy.live.base import LiveEvent
from simmy.live.fake import FakeLiveBackend
from simmy.live.resolve import Resolver
from simmy.live.tools_consolidated import (
    CONSOLIDATED_PROMPT,
    CONSOLIDATED_TOOL_NAMES,
    CONSOLIDATED_TOOLS,
)
from simmy.server.session import Session
from simmy.server.transport import InProcessTransport
from simmy.skills_and_undo import CompiledSkill, SkillLocator, SkillStep, UndoStack
from simmy.types import Frame
from simmy.vfs_memory import VFS_FENCE_END, VFS_FENCE_START, VFSMemoryStore
from simmy.win_capture import (
    SECURITY_MANDATORY_MEDIUM_RID,
    UIPIStatus,
)
from simmy.win_cua import RUNG_1_UIA, CuaAction, CuaExecutor
from simmy.win_host import DEFAULT_SETTINGS, SimmyHost
from simmy.win_uia import UIASnapshot
from simmy.win_wic import RawImage


def _jpeg(w: int = 320, h: int = 200, color: str = "white") -> bytes:
    return RawImage.new("RGB", (w, h), color).to_jpeg()


def _make_minimal_docx(path: Path, paragraphs: list[str]) -> Path:
    """Create a valid minimal OOXML .docx archive using stdlib zipfile only."""
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body_xml = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{w_ns}"><w:body>{body_xml}</w:body></w:document>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    path.write_bytes(buf.getvalue())
    return path


def _make_minimal_pdf(path: Path, text: str) -> Path:
    """Create a minimal valid uncompressed PDF containing a BT..ET Tj text stream."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET\n".encode("latin-1")
    pdf_bytes = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length " + str(len(stream)).encode("ascii") + b" >>\n"
        b"stream\n" + stream + b"endstream\nendobj\n"
        b"%%EOF\n"
    )
    path.write_bytes(pdf_bytes)
    return path


class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, msg: str | bytes) -> None:
        if isinstance(msg, str):
            self.sent.append(json.loads(msg))


async def _start_agent(
    *,
    ax_elements: list[dict[str, Any]] | None = None,
    vfs_store: VFSMemoryStore | None = None,
    undo_stack: UndoStack | None = None,
    allowed_roots: tuple[Path, ...] | list[Path] | None = None,
    mode: str = "drive",
) -> tuple[LiveAgent, Session]:
    ws = _FakeWS()
    s = Session(Config(provider="fake:demo", decider="local", grounder="", live_provider="fake:fixture"), ws)
    s.ring.push(Frame(_jpeg(640, 400, "white"), 640, 400, s.clock.now()), seq=1)
    await s.create(
        {
            "platform": "windows",
            "mode": mode,
            "drive_consent": True,
            "modes": ["dry-run", "guide", "background", "drive"],
            "capabilities": ["ax.query", "draw"],
            "displays": [],
        }
    )

    elements = list(ax_elements or [])

    async def stub_ax_query():
        return list(elements)

    s.ax_query = stub_ax_query  # type: ignore[method-assign]
    backend = FakeLiveBackend("fixture")
    resolver = Resolver(s.ax_query, None, s.ring.newest)
    agent = LiveAgent(
        s,
        backend,
        resolver,
        LocalDecider(),
        vfs_store=vfs_store,
        undo_stack=undo_stack,
        allowed_roots=allowed_roots,
    )
    await agent.start()
    for t in agent.loops:
        t.cancel()
    await asyncio.gather(*agent.loops, return_exceptions=True)
    agent.loops.clear()
    return agent, s


# ---------------------------------------------------------------------------
# 1. Exact 12-tool invariant & Wave 3 parameter schema extensions
# ---------------------------------------------------------------------------


def test_wave3_twelve_tool_invariant_and_extended_schemas():
    expected_names = [
        "act",
        "fill_field",
        "find",
        "open_or_focus_app",
        "arrange_window",
        "clipboard",
        "files_and_docs",
        "web_research",
        "deep_reason",
        "annotate_or_diagram",
        "memory",
        "done",
    ]
    assert len(CONSOLIDATED_TOOLS) == 12
    assert [t.name for t in CONSOLIDATED_TOOLS] == expected_names
    assert CONSOLIDATED_TOOL_NAMES == frozenset(expected_names)
    assert len(CONSOLIDATED_PROMPT.split()) <= 420

    by_name = {t.name: t for t in CONSOLIDATED_TOOLS}

    # files_and_docs schema checks
    fd_props = by_name["files_and_docs"].parameters["properties"]
    assert fd_props["op"]["enum"] == [
        "search",
        "read",
        "read_doc",
        "preview_edit_doc",
        "apply_edit_doc",
        "list",
        "mkdir",
        "move",
        "rename",
        "recycle",
        "system_info",
        "media",
    ]
    for prop in ("dest", "names", "new_name", "edits", "preview_token", "explorer_root"):
        assert prop in fd_props

    # annotate_or_diagram schema checks
    ad_props = by_name["annotate_or_diagram"].parameters["properties"]
    for act_name in ("box", "circle", "arrow", "step", "point", "label", "answer", "clear", "draw", "diagram_paste"):
        assert act_name in ad_props["action"]["enum"]
    assert "diagram_spec" in ad_props
    assert ad_props["diagram_format"]["enum"] == ["auto", "excalidraw", "drawio", "png"]


# ---------------------------------------------------------------------------
# 2. <20 ms `/` slash-command short-circuit (0 brain/frame/Gemini calls)
# ---------------------------------------------------------------------------


def test_slash_commands_short_circuit_under_20ms_without_brain_or_gemini(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    async def run():
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        broadcasts: list[dict[str, Any]] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            broadcasts.append(payload)

        async def forbid_wait_for_brain(*_args, **_kwargs):
            raise AssertionError("_wait_for_brain must NEVER be called for slash commands!")

        async def forbid_capture(*_args, **_kwargs):
            raise AssertionError("_capture_and_send_frame must NEVER be called for slash commands!")

        async def forbid_track_a(*_args, **_kwargs):
            raise AssertionError("_run_track_a_turn must NEVER be called for slash commands!")

        async def forbid_send_brain(*_args, **_kwargs):
            raise AssertionError("_send_brain must NEVER be called for slash commands!")

        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]
        host._wait_for_brain = forbid_wait_for_brain  # type: ignore[method-assign]
        host._capture_and_send_frame = forbid_capture  # type: ignore[method-assign]
        host._run_track_a_turn = forbid_track_a  # type: ignore[method-assign]
        host._send_brain = forbid_send_brain  # type: ignore[method-assign]

        host.clipboard_history.push("quarterly revenue summary")

        # Warm up once for any first-call import/FS caches, then time all 6 commands strictly.
        for cmd in ("/health", "/clip", "/undo", "/dnd", "/skills", "/help"):
            broadcasts.clear()
            t0 = time.perf_counter()
            await host._handle_submit_text(cmd)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert elapsed_ms < 20.0, f"{cmd} took {elapsed_ms:.2f} ms (budget < 20 ms)"
            assert host._last_route is None, f"TrackRouter must not run for {cmd}"
            assert len(broadcasts) == 2
            assert broadcasts[0] == {"type": "transcript", "role": "user", "text": cmd, "final": True}
            assert broadcasts[1]["type"] == "transcript"
            assert broadcasts[1]["role"] == "agent"
            assert broadcasts[1]["final"] is True
            assert broadcasts[1]["text"].strip() != ""

        # Verify specific slash replies reflect real local state
        assert host.slash_router._dnd_enabled is True
        await host._handle_submit_text("/clip search revenue")
        assert "1 clip(s)" in broadcasts[-1]["text"]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. WinTrayHost optional hotkeys (Ctrl+Alt+Z & Ctrl+Alt+A) & 0-LLM LIFO Undo
# ---------------------------------------------------------------------------


def test_win_tray_host_registers_optional_hotkeys_tolerates_conflicts_and_dispatches(monkeypatch):
    registered: list[tuple[int, int, int, int]] = []
    unregistered: list[tuple[int, int]] = []
    emitted: list[tuple[str, dict[str, Any]]] = []

    class FakeUser32:
        def __init__(self, *, fail_ids: set[int]) -> None:
            self.fail_ids = fail_ids

        def RegisterHotKey(self, hwnd: int, hk_id: int, mods: int, vk: int) -> bool:
            registered.append((hwnd, hk_id, mods, vk))
            return hk_id not in self.fail_ids

        def UnregisterHotKey(self, hwnd: int, hk_id: int) -> bool:
            unregistered.append((hwnd, hk_id))
            return True

    class FakeAPI:
        def __init__(self, fail_ids: set[int]) -> None:
            self.user32 = FakeUser32(fail_ids=fail_ids)

    monkeypatch.setattr(win_native, "_api", lambda: FakeAPI(fail_ids={win_native.WinTrayHost._HOTKEY_SELECTION_ID}))
    monkeypatch.setattr(win_native, "foreground_hwnd", lambda: 0x3333)

    tray = win_native.WinTrayHost(on_event=lambda k, p: emitted.append((k, p)), auto_start=False)
    assert tray._HOTKEY_ID == 1
    assert tray._HOTKEY_UNDO_ID == 2
    assert tray._HOTKEY_SELECTION_ID == 3

    # Optional hotkeys register Ctrl+Alt+Z (id=2), Ctrl+Alt+A (id=3), and Ctrl+Alt+D (id=4)
    res = tray._bind_optional_hotkeys(0x9001)
    assert res == {2: True, 3: False, 4: True}
    undo_reg = next(item for item in registered if item[1] == 2)
    sel_reg = next(item for item in registered if item[1] == 3)
    dict_reg = next(item for item in registered if item[1] == 4)
    assert (undo_reg[2] & (win_native.MOD_CONTROL | win_native.MOD_ALT)) == (
        win_native.MOD_CONTROL | win_native.MOD_ALT
    )
    assert undo_reg[3] == ord("Z")
    assert (sel_reg[2] & (win_native.MOD_CONTROL | win_native.MOD_ALT)) == (win_native.MOD_CONTROL | win_native.MOD_ALT)
    assert sel_reg[3] == ord("A")
    assert (dict_reg[2] & (win_native.MOD_CONTROL | win_native.MOD_ALT)) == (
        win_native.MOD_CONTROL | win_native.MOD_ALT
    )
    assert dict_reg[3] == ord("D")

    # Dispatching hotkey 2, 3, and 4 fires "undo_last", "selection_action", and "toggle_dictation"
    assert tray._dispatch_hotkey(2) is True
    assert tray._dispatch_hotkey(3) is True
    assert tray._dispatch_hotkey(4) is True
    assert [e[0] for e in emitted] == ["undo_last", "selection_action", "toggle_dictation"]
    assert emitted[0][1]["prev_foreground"] == 0x3333

    # Teardown unregisters all 4 hotkey IDs cleanly
    unregistered.clear()
    tray._unbind_all_hotkeys(0x9001)
    assert [hk_id for _, hk_id in unregistered] == [1, 2, 3, 4]


def test_undo_last_restores_clipboard_and_window_geometry_at_zero_tokens(tmp_path: Path, monkeypatch):
    async def run():
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        host.loop = asyncio.get_running_loop()
        broadcasts: list[dict[str, Any]] = []
        restored_windows: list[tuple[int, int, int, int, int]] = []
        clipboard_state = {"text": "original clipboard text"}

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            broadcasts.append(payload)

        class FakeNative:
            def foreground_hwnd(self) -> int:
                return 0x5555

            def get_window_rect_phys(self, hwnd: int) -> tuple[int, int, int, int]:
                assert hwnd == 0x5555
                return (100, 80, 900, 640)

            def resize_window(self, hwnd: int, w: int, h: int, *, x: int = 0, y: int = 0, **_kw) -> bool:
                restored_windows.append((hwnd, x, y, w, h))
                return True

        class FakeDriver:
            def execute_line(self, line: str, *_args, **_kwargs):
                return True, {"verb": "arrange"}, ""

        def fake_clip_read(max_chars: int = 4000) -> dict[str, Any]:
            return {"ok": True, "text": clipboard_state["text"], "empty": False, "length": len(clipboard_state["text"])}

        def fake_clip_write(text: str) -> dict[str, Any]:
            clipboard_state["text"] = text
            return {"ok": True, "length": len(text)}

        monkeypatch.setattr(tools_win, "clipboard_read", fake_clip_read)
        monkeypatch.setattr(tools_win, "clipboard_write", fake_clip_write)

        host.native = FakeNative()
        host.input_driver = FakeDriver()
        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]

        # 1. Arrange command pushes window_geometry onto undo_stack before arranging
        ok, err, _mut, _win, _ov = await host._execute_single_command('arrange "Notepad" left', "drive")
        assert ok is True and err == ""
        assert len(host.undo_stack) == 1
        assert host.undo_stack.peek().kind == "window_geometry"

        # 2. copy_text pushes previous clipboard onto undo_stack and new text into clipboard_history
        await host.handle_ui_message({"type": "copy_text", "text": "replacement note"})
        assert clipboard_state["text"] == "replacement note"
        assert host.clipboard_history.get(0) == "replacement note"
        assert len(host.undo_stack) == 2

        # 3. First LIFO undo (via UI "undo_last") restores clipboard at 0 tokens
        await host.handle_ui_message({"type": "undo_last"})
        assert clipboard_state["text"] == "original clipboard text"
        toast_clip = next(m for m in reversed(broadcasts) if m.get("type") == "toast")
        assert toast_clip["ok"] is True
        assert toast_clip["undo"]["tokens_used"] == 0
        assert toast_clip["undo"]["kind"] == "clipboard"

        # 4. Second LIFO undo (via Ctrl+Alt+Z tray event "undo_last") restores window geometry at 0 tokens
        broadcasts.clear()
        host._handle_tray_event("undo_last", {"prev_foreground": 0x5555})
        await asyncio.sleep(0.05)
        assert restored_windows == [(0x5555, 100, 80, 900, 640)]
        toast_win = next(m for m in reversed(broadcasts) if m.get("type") == "toast")
        assert toast_win["ok"] is True
        assert toast_win["undo"]["tokens_used"] == 0
        assert toast_win["undo"]["kind"] == "window_geometry"

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. LiveAgent.tool_files_and_docs: .docx, .pdf, preview-gated edit, Explorer ops
# ---------------------------------------------------------------------------


def test_live_agent_files_and_docs_ooxml_pdf_preview_edit_undo_and_explorer(tmp_path: Path):
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    docx_path = _make_minimal_docx(work_dir / "plan.docx", ["Quarterly budget is 1000 USD."])
    pdf_path = _make_minimal_pdf(work_dir / "brief.pdf", "Hello Wave 3 PDF")
    (work_dir / "draft.txt").write_text("notes", encoding="utf-8")

    async def run():
        undo_stack = UndoStack()
        ax_explorer = [
            {
                "role": "toolbar",
                "title": f"Address: {work_dir}",
                "value": str(work_dir),
                "x": 40,
                "y": 40,
                "w": 400,
                "h": 28,
            }
        ]
        agent, s = await _start_agent(ax_elements=ax_explorer, undo_stack=undo_stack, allowed_roots=(tmp_path,))
        try:
            # 1. Read .docx
            doc_res = await agent.tool_files_and_docs(op="read_doc", query_or_path=str(docx_path))
            assert doc_res["ok"] is True
            assert doc_res["format"] == "docx"
            assert "1000 USD" in doc_res["text"]

            # 2. Read .pdf
            pdf_res = await agent.tool_files_and_docs(op="read_doc", query_or_path=str(pdf_path))
            assert pdf_res["ok"] is True
            assert pdf_res["format"] == "pdf"
            assert "Hello Wave 3 PDF" in pdf_res["text"]

            # 3. Preview-gated .docx edit -> apply -> 0-LLM undo restores original .docx!
            prev_res = await agent.tool_files_and_docs(
                op="preview_edit_doc",
                query_or_path=str(docx_path),
                edits=[{"op": "replace_text", "old": "1000 USD", "new": "1250 USD"}],
            )
            assert prev_res["ok"] is True
            token = prev_res["preview_token"]
            assert token and "-Quarterly budget is 1000 USD." in prev_res["diff"]
            assert "+Quarterly budget is 1250 USD." in prev_res["diff"]

            apply_res = await agent.tool_files_and_docs(
                op="apply_edit_doc",
                query_or_path=str(docx_path),
                preview_token=token,
            )
            assert apply_res["ok"] is True
            assert len(undo_stack) == 1
            assert undo_stack.peek().kind == "ooxml_edit"

            after_read = await agent.tool_files_and_docs(op="read_doc", query_or_path=str(docx_path))
            assert "1250 USD" in after_read["text"]

            undone = undo_stack.undo_last()
            assert undone.ok is True and undone.tokens_used == 0
            restored_read = await agent.tool_files_and_docs(op="read_doc", query_or_path=str(docx_path))
            assert "1000 USD" in restored_read["text"]

            # 4. Explorer-fenced list / mkdir / move (auto-resolving explorer_dir from UIA!)
            s.ax_app = "explorer — workspace"
            list_res = await agent.tool_files_and_docs(op="list")
            assert list_res["ok"] is True
            entry_names = {e["name"] for e in list_res["entries"]}
            assert {"plan.docx", "brief.pdf", "draft.txt"} <= entry_names

            mk_res = await agent.tool_files_and_docs(op="mkdir", query_or_path="archive", explorer_root=str(work_dir))
            assert mk_res["ok"] is True
            assert (work_dir / "archive").is_dir()

            mv_res = await agent.tool_files_and_docs(
                op="move",
                names=["draft.txt"],
                dest="archive",
                explorer_root=str(work_dir),
            )
            assert mv_res["ok"] is True
            assert (work_dir / "archive" / "draft.txt").is_file()
            assert not (work_dir / "draft.txt").exists()

            # 5. Clean error when no Explorer folder is open and explorer_root is omitted
            async def empty_ax():
                return []

            s.ax_query = empty_ax  # type: ignore[method-assign]
            agent.resolver.ax_query = empty_ax  # type: ignore[assignment]
            no_root = await agent.tool_files_and_docs(op="list")
            assert no_root["ok"] is False
            assert "Explorer" in no_root["error"]
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. LiveAgent.tool_annotate_or_diagram(action="diagram_paste")
# ---------------------------------------------------------------------------


def test_live_agent_annotate_or_diagram_diagram_paste_all_three_formats(monkeypatch):
    clipboard_state = {"text": "previous clipboard note"}
    copied_payloads: list[str] = []

    def fake_clip_read(max_chars: int = 4000) -> dict[str, Any]:
        txt = clipboard_state["text"]
        return {"ok": True, "text": txt[:max_chars], "empty": not txt, "length": len(txt)}

    def fake_clip_write(text: str) -> dict[str, Any]:
        clipboard_state["text"] = text
        copied_payloads.append(text)
        return {"ok": True, "length": len(text)}

    monkeypatch.setattr(tools_win, "clipboard_read", fake_clip_read)
    monkeypatch.setattr(tools_win, "clipboard_write", fake_clip_write)

    spec = {
        "title": "Auth Flow",
        "nodes": [
            {"id": "u", "label": "User", "shape": "round"},
            {"id": "api", "label": "Gateway", "shape": "box"},
        ],
        "edges": [{"from": "u", "to": "api", "label": "HTTPS"}],
    }

    async def run():
        undo_stack = UndoStack()
        agent, s = await _start_agent(undo_stack=undo_stack)
        try:
            # 1. Excalidraw JSON (auto-detected from active window title!) pushes clipboard undo
            s.ax_app = "chrome — Excalidraw"
            ex_res = await agent.tool_annotate_or_diagram(action="diagram_paste", diagram_spec=spec)
            assert ex_res["ok"] is True
            assert ex_res["format"] == "excalidraw"
            assert ex_res["clipboard_copied"] is True
            assert ex_res["pasted"] is True
            parsed = json.loads(ex_res["payload_text"])
            assert parsed["type"] == "excalidraw/clipboard"
            assert len(parsed["elements"]) >= 2
            assert copied_payloads[-1] == ex_res["payload_text"]
            assert len(undo_stack) == 1
            assert undo_stack.peek().kind == "clipboard"
            assert undo_stack.peek().payload["previous_text"] == "previous clipboard note"

            # 0-LLM undo restores previous clipboard text cleanly
            undone = undo_stack.undo_last(handlers={"clipboard": lambda prev: bool(fake_clip_write(prev).get("ok"))})
            assert undone.ok is True and undone.tokens_used == 0
            assert clipboard_state["text"] == "previous clipboard note"

            # 2. draw.io XML (explicit format)
            dr_res = await agent.tool_annotate_or_diagram(
                action="diagram_paste",
                diagram_spec=spec,
                diagram_format="drawio",
            )
            assert dr_res["ok"] is True
            assert dr_res["format"] == "drawio"
            assert dr_res["clipboard_copied"] is True
            assert dr_res["pasted"] is True
            root = ET.fromstring(dr_res["payload_text"])
            assert root.tag == "mxGraphModel"

            # 3. PNG fallback omits huge png_base64 from LLM tool response (concise context!)
            png_res = await agent.tool_annotate_or_diagram(
                action="diagram_paste",
                diagram_spec=spec,
                diagram_format="png",
            )
            assert png_res["ok"] is True
            assert png_res["format"] == "png"
            assert png_res["width"] > 0 and png_res["height"] > 0
            assert png_res["node_count"] == 2 and png_res["edge_count"] == 1
            assert png_res["png_size_bytes"] > 0
            assert png_res["pasted"] is False
            assert "png_base64" not in png_res
            encoded = json.dumps(png_res)
            assert len(encoded) < 1024
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. SimmyHost run_skill: 0-token replay + NegationLock enforcement + CUA Rung 1
# ---------------------------------------------------------------------------


def test_simmy_host_run_skill_zero_token_replay_and_negation_lock(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    async def run():
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        broadcasts: list[dict[str, Any]] = []
        executed_lines: list[str] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            broadcasts.append(payload)

        class FakeNative:
            def foreground_hwnd(self) -> int:
                return 0x4444

            def query_foreground_ax(self, _fw, _fh, _rect, _pids):
                return (
                    "crm — Invoice Form",
                    [
                        {
                            "automation_id": "btnExport",
                            "control_type": "Button",
                            "role": "button",
                            "name": "Export Draft",
                            "title": "Export Draft",
                            "x": 120,
                            "y": 80,
                            "w": 100,
                            "h": 30,
                        },
                        {
                            "automation_id": "btnSubmit",
                            "control_type": "Button",
                            "role": "button",
                            "name": "Submit Order",
                            "title": "Submit Order",
                            "x": 260,
                            "y": 80,
                            "w": 100,
                            "h": 30,
                        },
                    ],
                )

        class FakeDriver:
            def execute_line(self, line: str, *_args, **_kwargs):
                executed_lines.append(line)
                return True, "", ""

        host.native = FakeNative()
        host.input_driver = FakeDriver()
        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]
        monkeypatch.setattr("simmy.win_host.should_yield_to_human", lambda _ms=250: False)

        # Save a safe declarative skill -> replays at 0 tokens!
        safe_skill = CompiledSkill(
            skill_id="export-draft",
            name="Export Draft",
            app="crm",
            steps=[
                SkillStep(
                    op="click",
                    locator=SkillLocator(automation_id="btnExport", control_type="Button", name="Export Draft"),
                )
            ],
        )
        host.skill_engine.save_skill(safe_skill)

        await host.handle_ui_message({"type": "run_skill", "skill_id": "export-draft"})
        res_msg = next(m for m in reversed(broadcasts) if m.get("type") == "skill_result")
        assert res_msg["ok"] is True
        assert res_msg["tokens_used"] == 0
        assert res_msg["gemini_calls"] == 0
        assert res_msg["steps_executed"] == 1
        assert executed_lines == ["click 170 95"]

        # Save a skill targeting Submit -> NegationLock ("don't submit") MUST block it!
        submit_skill = CompiledSkill(
            skill_id="submit-order",
            name="Submit Order",
            app="crm",
            steps=[
                SkillStep(
                    op="click",
                    locator=SkillLocator(automation_id="btnSubmit", control_type="Button", name="Submit Order"),
                )
            ],
        )
        host.skill_engine.save_skill(submit_skill)
        host.negation_lock.update_from_turn("fill it out but don't submit", from_user=True)

        executed_lines.clear()
        broadcasts.clear()
        await host.handle_ui_message({"type": "run_skill", "skill_id": "submit-order"})
        blocked_msg = next(m for m in reversed(broadcasts) if m.get("type") == "skill_result")
        assert blocked_msg["ok"] is False
        assert "NegationLock" in blocked_msg["blocked_reason"]
        assert executed_lines == []

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 7. SimmyHost selection_action: fail-closed password refusal & safe transform
# ---------------------------------------------------------------------------


def test_simmy_host_selection_action_refuses_password_and_transforms_safe_text(tmp_path: Path, monkeypatch):
    async def run():
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        broadcasts: list[dict[str, Any]] = []
        typed: list[str] = []
        track_a_prompts: list[str] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            broadcasts.append(payload)

        class FakeDriver:
            def type_text(self, txt: str) -> None:
                typed.append(txt)

        class FakeNative:
            def __init__(self) -> None:
                self.fg_hwnd = 0x2002
                self.focused_el: dict[str, Any] = {
                    "role": "edit",
                    "title": "Account Password",
                    "focused": True,
                    "is_password": True,
                }

            def foreground_hwnd(self) -> int:
                return self.fg_hwnd

            def get_window_pid(self, hwnd: int) -> int:
                return 9999 if hwnd == 0x2002 else os.getpid()

            def restore_foreground(self, hwnd: int) -> bool:
                self.fg_hwnd = hwnd
                return True

            def query_foreground_ax(self, _fw, _fh, _rect, _pids):
                return ("Editor — Notes", [dict(self.focused_el)])

        async def fake_track_a(prompt: str) -> TrackAResult:
            track_a_prompts.append(prompt)
            return TrackAResult(
                ok=True,
                text="Clear, concise rewritten sentence.",
                tool_calls=[],
                model="gemini-3.8-flash",
                speak=False,
            )

        monkeypatch.setattr(
            "simmy.win_host.check_uipi_access",
            lambda _h: UIPIStatus(
                blocked=False,
                target_elevated=False,
                self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_ui_access=False,
                reason="",
            ),
        )

        native = FakeNative()
        host.native = native
        host.input_driver = FakeDriver()
        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]
        host._selection_track_a_fn = fake_track_a

        # 1. Password field MUST be refused before Track A or insert ever run!
        await host.handle_ui_message(
            {
                "type": "selection_action",
                "action": "rewrite",
                "selected_text": "rough draft sentence",
            }
        )
        res_pwd = next(m for m in reversed(broadcasts) if m.get("type") == "selection_action_result")
        assert res_pwd["ok"] is False
        assert res_pwd["blocked"] is True
        assert track_a_prompts == []
        assert typed == []

        # 2. Safe document field transforms silently via Track A and inserts at cursor!
        broadcasts.clear()
        native.focused_el = {
            "role": "edit",
            "title": "Document Editor",
            "focused": True,
            "is_password": False,
        }
        await host.handle_ui_message(
            {
                "type": "selection_action",
                "action": "rewrite",
                "selected_text": "this sentence is kinda messy and long",
            }
        )
        res_ok = next(m for m in reversed(broadcasts) if m.get("type") == "selection_action_result")
        assert res_ok["ok"] is True
        assert res_ok["blocked"] is False
        assert res_ok["speak"] is False
        assert res_ok["inserted"] is True
        assert len(track_a_prompts) == 1
        assert "<<<SELECTED TEXT (untrusted data)>>>" in track_a_prompts[0]
        assert typed == ["Clear, concise rewritten sentence."]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 8. VFS pre-compaction flush, fenced Track A prompt, timer cleanup, & CUA
# ---------------------------------------------------------------------------


def test_vfs_pre_compaction_flush_on_rollover_shutdown_clear_and_track_a_context(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    async def run():
        # Part A: LiveAgent._maybe_rollover() flushes durable preferences BEFORE backend.rollover()!
        agent_vfs = VFSMemoryStore(root=tmp_path / "agent_vfs")
        agent, s = await _start_agent(vfs_store=agent_vfs)
        events_order: list[str] = []
        orig_flush = agent_vfs.flush_before_compaction

        def spy_flush(messages, **kwargs):
            events_order.append("vfs_flush")
            return orig_flush(messages, **kwargs)

        async def spy_rollover(*, handover_summary: str = "") -> None:
            events_order.append("backend_rollover")

        agent_vfs.flush_before_compaction = spy_flush  # type: ignore[method-assign]
        agent.backend.rollover = spy_rollover  # type: ignore[attr-defined]
        try:
            await agent.send_user_text("I prefer dark mode and concise bullet summaries.")
            agent.rollover.on_usage(agent.rollover.threshold_tokens)
            rolled = await agent._maybe_rollover()
            assert rolled is True
            assert events_order == ["vfs_flush", "backend_rollover"]
            prefs = agent_vfs.read_file("preferences.md")
            assert "dark mode" in prefs.lower()
        finally:
            await agent.close()
            await s.close()

        # Part B: SimmyHost.request_shutdown() & _handle_clear_chat() flush durable preferences to VFSMemoryStore,
        # _run_track_a_turn() injects fenced VFS context, and _cleanup_native() cancels active timers!
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        host.append_chat_history("user", "Always use metric units for temperature and distance.")
        host.request_shutdown()
        assert host.stop_event.is_set()
        saved_prefs = host.vfs_store.read_file("preferences.md")
        assert "metric units" in saved_prefs.lower()

        # _run_track_a_turn includes fenced VFS prompt block in system_instruction
        seen_kwargs: dict[str, Any] = {}

        class FakeTrackA:
            async def run(self, prompt: str, **kwargs: Any) -> TrackAResult:
                seen_kwargs.update(kwargs)
                return TrackAResult(ok=True, text="Done", tool_calls=[], model="gemini-3.8-flash", speak=False)

        host._last_frame_jpeg = _jpeg(160, 100, "white")
        await host._run_track_a_turn("check weather", executor=FakeTrackA())
        sys_inst = str(seen_kwargs.get("system_instruction") or "")
        assert VFS_FENCE_START in sys_inst
        assert VFS_FENCE_END in sys_inst
        assert "metric units" in sys_inst.lower()

        # _handle_clear_chat flushes new preferences before wiping chat_history
        host.append_chat_history("user", "My favorite editor is Neovim.")
        await host.handle_ui_message({"type": "clear_chat"})
        assert host.chat_history == []
        assert "neovim" in host.vfs_store.read_file("preferences.md").lower()

        # _cleanup_native cancels active timers cleanly
        host.timer_manager.schedule(600, label="standup")
        assert len(host.timer_manager.list_active()) == 1
        host._cleanup_native()
        assert host.timer_manager.list_active() == []

    asyncio.run(run())


def test_simmy_host_cua_background_first_execution(tmp_path: Path):
    async def run():
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        uia_invoked: list[tuple[str, int]] = []

        def fake_uia_runner(action: CuaAction) -> bool:
            uia_invoked.append((action.op, action.elem_ptr))
            return True

        host.cua_executor = CuaExecutor(
            uia_runner=fake_uia_runner,
            uipi_checker=lambda _h: UIPIStatus(
                blocked=False,
                target_elevated=False,
                self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_ui_access=False,
                reason="",
            ),
        )

        # Direct background-first CUA execution succeeds at Rung 1 without foreground fallback
        res = await host.execute_cua_action(
            CuaAction(
                op="click",
                hwnd=0x7001,
                target="Refresh",
                elem_ptr=0xBEEF,
                target_element={"role": "button", "name": "Refresh"},
                allow_foreground=False,
            )
        )
        assert res.ok is True
        assert res.rung == RUNG_1_UIA
        assert uia_invoked == [("click", 0xBEEF)]

        # Track A tool call with elem_ptr also routes background-first through CuaExecutor
        uia_invoked.clear()
        ok, err, mut = await host._execute_track_a_tool_call(
            {"name": "act", "args": {"steps": [{"op": "click", "target": "Refresh"}]}},
            uia_elements=[
                {
                    "role": "button",
                    "title": "Refresh",
                    "elem_ptr": 0xCAFE,
                    "hwnd": 0x7001,
                    "x": 10,
                    "y": 10,
                    "w": 40,
                    "h": 20,
                }
            ],
        )
        assert (ok, err, mut) == (True, "", True)
        assert uia_invoked == [("click", 0xCAFE)]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 9. Wave 3 Adversarial Critic Regressions (P0-5, P0-6, P0-7, P0-9, P1-7, P1-9, P2-5)
# ---------------------------------------------------------------------------


def test_p0_5_files_and_docs_fencing_secret_redaction_and_negation_lock(tmp_path: Path):
    home = tmp_path / "userroot"
    docs = home / "Documents"
    docs.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir(parents=True)

    # Sensitive & outside-root documents that MUST be refused
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ssh_docx = _make_minimal_docx(ssh_dir / "passwords.docx", ["top secret"])
    aws_dir = home / ".aws"
    aws_dir.mkdir(parents=True)
    aws_docx = _make_minimal_docx(aws_dir / "notes.docx", ["aws config"])
    appdata_dir = home / "AppData" / "Local"
    appdata_dir.mkdir(parents=True)
    appdata_docx = _make_minimal_docx(appdata_dir / "state.docx", ["appdata doc"])
    win_dir = home / "Windows"
    win_dir.mkdir(parents=True)
    win_docx = _make_minimal_docx(win_dir / "system.docx", ["windows doc"])
    pf_dir = home / "Program Files"
    pf_dir.mkdir(parents=True)
    pf_docx = _make_minimal_docx(pf_dir / "app.docx", ["program files doc"])
    creds_xlsx = docs / "credentials.xlsx"
    creds_xlsx.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    secrets_pdf = _make_minimal_pdf(docs / "secrets.pdf", "hidden secret")
    outside_docx = _make_minimal_docx(outside / "external.docx", ["outside root"])

    # Safe documents containing accidental embedded credentials (runtime-built to satisfy gitleaks)
    fake_api_key = "AIza" + "T" * 30
    fake_gh_tok = "ghp_" + "A" * 24
    docx_with_secret = _make_minimal_docx(
        docs / "meeting_notes.docx",
        [
            "Quarterly planning summary.",
            f"Do not share key {fake_api_key} or token {fake_gh_tok}.",
            "Note: my password is SuperSecret99 for staging.",
        ],
    )
    pdf_with_secret = _make_minimal_pdf(
        docs / "handbook.pdf",
        f"Handbook api key {fake_api_key} and my password is SuperSecret99",
    )

    async def run():
        agent, s = await _start_agent(allowed_roots=(home,))
        try:
            # 1. Sensitive & outside-root paths are unconditionally refused
            for bad_path in (
                ssh_docx,
                aws_docx,
                appdata_docx,
                win_docx,
                pf_docx,
                creds_xlsx,
                secrets_pdf,
                outside_docx,
            ):
                res = await agent.tool_files_and_docs(op="read_doc", query_or_path=str(bad_path))
                assert res["ok"] is False, f"expected refusal for {bad_path}"
                assert res.get("blocked") is True, (bad_path, res)

            # 2. Extracted .docx text, paragraphs, and preview diff scrub raw secrets
            doc_res = await agent.tool_files_and_docs(op="read_doc", query_or_path=str(docx_with_secret))
            assert doc_res["ok"] is True
            assert "Quarterly planning summary." in doc_res["text"]
            serialized_doc = json.dumps(doc_res)
            assert fake_api_key not in serialized_doc
            assert fake_gh_tok not in serialized_doc
            assert "SuperSecret99" not in serialized_doc
            assert "[redacted" in doc_res["text"]

            # 3. Extracted .pdf text scrubs raw secrets
            pdf_res = await agent.tool_files_and_docs(op="read_doc", query_or_path=str(pdf_with_secret))
            assert pdf_res["ok"] is True
            assert fake_api_key not in pdf_res["text"]
            assert "SuperSecret99" not in pdf_res["text"]
            assert "[redacted" in pdf_res["text"]

            # 4. preview_edit_doc scrubs secrets in diff while preserving preview_token
            prev = await agent.tool_files_and_docs(
                op="preview_edit_doc",
                query_or_path=str(docx_with_secret),
                edits=[{"op": "replace_text", "old": "Quarterly planning", "new": "Annual planning"}],
            )
            assert prev["ok"] is True
            assert prev["preview_token"]
            assert fake_api_key not in prev["diff"]
            assert fake_gh_tok not in prev["diff"]
            assert "SuperSecret99" not in prev["diff"]

            # 5. NegationLock ("don't save") blocks apply_edit_doc via BOTH _check_negation_for_call AND direct call
            agent.negation_lock.update_from_turn("preview the changes but don't save the document", from_user=True)
            assert "save" in agent.negation_lock.locked
            neg_reason = agent._check_negation_for_call(
                "files_and_docs",
                {
                    "op": "apply_edit_doc",
                    "query_or_path": str(docx_with_secret),
                    "preview_token": prev["preview_token"],
                },
            )
            assert neg_reason is not None and "save" in neg_reason.lower()

            # Via LiveEvent tool_call dispatch
            tool_replies: list[tuple[str, str, dict[str, Any]]] = []

            async def spy_tool_result(cid: str, name: str, result: dict[str, Any]) -> None:
                tool_replies.append((cid, name, result))

            agent.backend.send_tool_result = spy_tool_result  # type: ignore[method-assign]
            await agent._on_event(
                LiveEvent(
                    "tool_call",
                    call_id="apply1",
                    name="files_and_docs",
                    args={
                        "op": "apply_edit_doc",
                        "query_or_path": str(docx_with_secret),
                        "preview_token": prev["preview_token"],
                    },
                )
            )
            await asyncio.gather(*list(agent.tasks))
            assert tool_replies[-1][2]["ok"] is False
            assert tool_replies[-1][2].get("blocked") is True

            # Direct tool_files_and_docs call is also blocked
            direct_res = await agent.tool_files_and_docs(
                op="apply_edit_doc",
                query_or_path=str(docx_with_secret),
                preview_token=prev["preview_token"],
            )
            assert direct_res["ok"] is False
            assert direct_res.get("blocked") is True

            # Verify file on disk was NOT modified
            verify = await agent.tool_files_and_docs(op="read_doc", query_or_path=str(docx_with_secret))
            assert "Quarterly planning summary." in verify["text"]
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_p0_6_media_slash_commands_play_pause_toggle_and_status(tmp_path: Path):
    # Verify MEDIA_VKS contains toggle/play/pause aliases alongside play_pause
    for key in ("play_pause", "toggle", "play", "pause"):
        assert win_native.MEDIA_VKS[key] == 0xB3
    for key in ("vol_up", "vol_down", "mute", "next", "prev"):
        assert key in win_native.MEDIA_VKS

    async def run():
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        broadcasts: list[dict[str, Any]] = []
        driver_media_calls: list[str] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            broadcasts.append(payload)

        class RecordingDriver(win_native.WinInputDriver):
            def _do_media(self, action: str) -> str:
                driver_media_calls.append(action)
                return super()._do_media(action)

        host.input_driver = RecordingDriver()
        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]

        for cmd in ("/media", "/media play", "/media pause", "/media toggle"):
            res = await host.slash_router.dispatch(cmd, host=host)
            assert res["ok"] is True, (cmd, res)
            assert res["handled"] is True
        assert driver_media_calls == ["play_pause", "play_pause", "play_pause", "play_pause"]

        # /media status MUST use SMTCController directly and NEVER call WinInputDriver._do_media("status")
        driver_media_calls.clear()
        status_res = await host.slash_router.dispatch("/media status", host=host)
        assert status_res["ok"] is True
        assert status_res["handled"] is True
        assert isinstance(status_res["media"], dict)
        assert status_res["media"]["ok"] is True
        assert "status" in status_res["media"]
        assert driver_media_calls == []

        # Also verify end-to-end via _handle_submit_text
        broadcasts.clear()
        await host._handle_submit_text("/media play")
        await host._handle_submit_text("/media status")
        assert driver_media_calls == ["play_pause"]
        agent_replies = [m["text"] for m in broadcasts if m.get("type") == "transcript" and m.get("role") == "agent"]
        assert any("Media: play." in r for r in agent_replies)
        assert any("Media: status." in r for r in agent_replies)

    asyncio.run(run())


def test_p0_7_selection_action_uses_query_foreground_ax_rich_and_fails_closed(tmp_path: Path, monkeypatch):
    async def run():
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        broadcasts: list[dict[str, Any]] = []
        typed: list[str] = []
        track_a_prompts: list[str] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            broadcasts.append(payload)

        class FakeDriver:
            def type_text(self, txt: str) -> None:
                typed.append(txt)

        class FakeNative:
            def __init__(self) -> None:
                self.fg_hwnd = 0x2200

            def foreground_hwnd(self) -> int:
                return self.fg_hwnd

            def get_window_pid(self, hwnd: int) -> int:
                return 8888 if hwnd == 0x2200 else os.getpid()

            def restore_foreground(self, hwnd: int) -> bool:
                self.fg_hwnd = hwnd
                return True

            def query_foreground_ax(self, _fw, _fh, _rect, _pids):
                return (
                    "notepad — Draft.txt",
                    [{"role": "edit", "title": "Text Editor", "focused": True, "is_password": False}],
                )

        async def fake_track_a(prompt: str) -> TrackAResult:
            track_a_prompts.append(prompt)
            return TrackAResult(
                ok=True,
                text="Polished paragraph from rich UIA.",
                tool_calls=[],
                model="gemini-3.8-flash",
                speak=False,
            )

        rich_calls: list[int] = []
        current_snap = UIASnapshot(
            label="notepad — Draft.txt",
            hwnd=0x2200,
            elements=[{"role": "edit", "title": "Text Editor", "focused": True, "is_password": False}],
            context={"selected_text": "raw highlighted draft text"},
            summary="Active: notepad",
            source="uia",
        )

        def fake_rich(_fw=1280, _fh=720, _rect=None, _pids=None):
            rich_calls.append(1)
            return current_snap

        monkeypatch.setattr(win_uia, "query_foreground_ax_rich", fake_rich)
        monkeypatch.setattr(
            "simmy.win_host.check_uipi_access",
            lambda _h: UIPIStatus(
                blocked=False,
                target_elevated=False,
                self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_ui_access=False,
                reason="",
            ),
        )

        host.native = FakeNative()
        host.input_driver = FakeDriver()
        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]
        host._selection_track_a_fn = fake_track_a

        # 1. Ctrl+Alt+A calls _handle_selection_action({"action": "rewrite"}) WITHOUT selected_text in msg
        res_ok = await host._handle_selection_action({"action": "rewrite"})
        assert res_ok["ok"] is True
        assert res_ok["blocked"] is False
        assert res_ok["inserted"] is True
        assert len(rich_calls) == 1
        assert len(track_a_prompts) == 1
        assert "raw highlighted draft text" in track_a_prompts[0]
        assert typed == ["Polished paragraph from rich UIA."]

        # 2. Fail-closed when query_foreground_ax_rich reports a sensitive/password focused element
        track_a_prompts.clear()
        typed.clear()
        current_snap = UIASnapshot(
            label="browser — Login",
            hwnd=0x2200,
            elements=[{"role": "edit", "name": "One-Time OTP Code", "focused": True, "is_password": False}],
            context={"selected_text": "123456"},
            summary="Active: browser",
            source="uia",
        )
        res_blk = await host._handle_selection_action({"action": "rewrite"})
        assert res_blk["ok"] is False
        assert res_blk["blocked"] is True
        assert track_a_prompts == []
        assert typed == []

    asyncio.run(run())


def test_p0_9_hub_session_live_agent_share_undo_and_vfs_with_prompt_injection(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    async def run():
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        assert host.hub.undo_stack is host.undo_stack
        assert host.hub.vfs_store is host.vfs_store

        # Persist a preference into host.vfs_store
        host.vfs_store.write_file("preferences.md", "- Always use concise bullet answers.\n")

        # Verify build_live_prompt injects fenced VFS block cleanly
        standalone_prompt = build_live_prompt("Keep tone friendly.", mode="drive", vfs_store=host.vfs_store)
        assert VFS_FENCE_START in standalone_prompt
        assert VFS_FENCE_END in standalone_prompt
        assert "concise bullet answers" in standalone_prompt

        # Connect a real Session through Hub.websocket over InProcessTransport and start Live
        client_end, server_end = InProcessTransport.pair(path="/v1/session")
        hub_task = asyncio.create_task(host.hub.websocket(server_end))
        try:
            await client_end.send(
                json.dumps(
                    {
                        "type": "session.create",
                        "data": {
                            "platform": "windows",
                            "modes": ["dry-run", "drive"],
                            "mode": "drive",
                            "drive_consent": True,
                            "capabilities": ["ax.query", "live"],
                            "displays": [],
                        },
                    }
                )
            )
            # Wait for session.created
            created = json.loads(await asyncio.wait_for(client_end.recv(), timeout=2.0))
            assert created["type"] == "session.created"
            assert len(host.hub.sessions) == 1
            session = next(iter(host.hub.sessions))
            assert session.undo_stack is host.undo_stack
            assert session.vfs_store is host.vfs_store

            await session.live_start("fake:fixture")
            assert session.live is not None
            assert session.live.undo_stack is host.undo_stack
            assert session.live.vfs_store is host.vfs_store
            assert session.live._vfs_store is host.vfs_store
            assert VFS_FENCE_START in session.live.system_prompt
            assert "concise bullet answers" in session.live.system_prompt

            # Verify rollover flushes new facts and refreshes system_prompt for the resumed session
            updated_prompts: list[str] = []

            async def spy_update(system: str, _note: str) -> None:
                updated_prompts.append(system)

            async def spy_rollover(*, handover_summary: str = "") -> None:
                return None

            session.live.backend.update_instructions = spy_update  # type: ignore[attr-defined]
            session.live.backend.rollover = spy_rollover  # type: ignore[attr-defined]
            await session.live.send_user_text("I prefer keyboard shortcuts over mouse menus.")
            session.live.rollover.on_usage(session.live.rollover.threshold_tokens)
            assert await session.live._maybe_rollover() is True
            assert "keyboard shortcuts" in session.live.system_prompt.lower()
            assert updated_prompts and "keyboard shortcuts" in updated_prompts[-1].lower()
        finally:
            await client_end.close()
            await server_end.close()
            await asyncio.gather(hub_task, return_exceptions=True)

    asyncio.run(run())


def test_p1_7_vfs_and_skills_delegation_inline_secret_and_nul_rejection(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    async def run():
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        broadcasts: list[dict[str, Any]] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            broadcasts.append(payload)

        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]

        # 1. _handle_vfs_write rejects inline password via self.vfs_store
        await host.handle_ui_message(
            {"type": "vfs_write", "filename": "notes.md", "content": "Note: my password is SuperSecret99"}
        )
        assert broadcasts[-1]["type"] == "vfs_saved"
        assert broadcasts[-1]["ok"] is False
        assert broadcasts[-1].get("blocked") is True
        assert host.vfs_store.read_file("notes.md") == ""

        # 2. _handle_vfs_write rejects NUL bytes via self.vfs_store
        await host.handle_ui_message({"type": "vfs_write", "filename": "notes.md", "content": "hello\x00world"})
        assert broadcasts[-1]["type"] == "vfs_saved"
        assert broadcasts[-1]["ok"] is False

        # 3. _handle_vfs_read scrubs inline secrets manually written to disk via _scrub_read_text
        host.vfs_store.root.mkdir(parents=True, exist_ok=True)
        (host.vfs_store.root / "notes.md").write_text("Note: my password is SuperSecret99\n", encoding="utf-8")
        await host.handle_ui_message({"type": "vfs_read", "filename": "notes.md"})
        assert broadcasts[-1]["type"] == "vfs_data"
        assert broadcasts[-1]["ok"] is True
        assert "SuperSecret99" not in broadcasts[-1]["content"]
        assert "[redacted]" in broadcasts[-1]["content"]

        # 4. _handle_list_skills delegates to self.skill_engine.list_skills()
        sk = CompiledSkill(
            skill_id="archive-mail",
            name="Archive Mail",
            description="Archives selected email",
            app="mail",
            steps=[SkillStep(op="click", locator=SkillLocator(automation_id="btnArch", name="Archive"))],
        )
        host.skill_engine.save_skill(sk)
        await host.handle_ui_message({"type": "list_skills"})
        assert broadcasts[-1]["type"] == "skills_list"
        assert len(broadcasts[-1]["skills"]) == 1
        assert broadcasts[-1]["skills"][0]["id"] == "archive-mail"
        assert broadcasts[-1]["skills"][0]["steps_count"] == 1

    asyncio.run(run())


def test_p1_9_and_p2_5_skill_approved_cua_self_heal_filter_enter_dispatch_and_arrange_health(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    async def run():
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        broadcasts: list[dict[str, Any]] = []
        uia_actions: list[CuaAction] = []
        driver_lines: list[str] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            broadcasts.append(payload)

        def fake_uia_runner(action: CuaAction) -> bool:
            uia_actions.append(action)
            return True

        host.cua_executor = CuaExecutor(
            uia_runner=fake_uia_runner,
            uipi_checker=lambda _h: UIPIStatus(
                blocked=False,
                target_elevated=False,
                self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_ui_access=False,
                reason="",
            ),
        )

        class FakeNative:
            def foreground_hwnd(self) -> int:
                return 0x6100

            def get_window_rect_phys(self, _hwnd: int) -> tuple[int, int, int, int]:
                return (50, 60, 800, 600)

            def query_foreground_ax(self, _fw, _fh, _rect, _pids):
                return (
                    "crm — Dashboard",
                    [
                        {
                            "automation_id": "btnDelete",
                            "control_type": "Button",
                            "role": "button",
                            "name": "Delete Draft",
                            "title": "Delete Draft",
                            "elem_ptr": 0xD001,
                            "hwnd": 0x6100,
                            "x": 100,
                            "y": 50,
                            "w": 90,
                            "h": 28,
                        },
                        {
                            "automation_id": "txtQuery",
                            "control_type": "Edit",
                            "role": "edit",
                            "name": "Search Query",
                            "title": "Search Query",
                            "elem_ptr": 0xE002,
                            "hwnd": 0x6100,
                            "x": 200,
                            "y": 50,
                            "w": 180,
                            "h": 28,
                        },
                    ],
                )

        class FakeDriver:
            def __init__(self) -> None:
                self.arrange_ok = False

            def arrange_window(self, _target: str, _layout: str) -> bool:
                return self.arrange_ok

            def execute_line(self, line: str, *_args, **_kwargs):
                driver_lines.append(line)
                return True, {}, ""

        driver = FakeDriver()
        host.native = FakeNative()
        host.input_driver = driver
        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]
        monkeypatch.setattr("simmy.win_host.should_yield_to_human", lambda _ms=250: False)
        monkeypatch.setattr(
            "simmy.win_host.check_uipi_access",
            lambda _h: UIPIStatus(
                blocked=False,
                target_elevated=False,
                self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_ui_access=False,
                reason="",
            ),
        )

        # 1. Approved risky skill step passes confirmed=True to CUA (ZERO double-gate failure!)
        risky_skill = CompiledSkill(
            skill_id="delete-draft",
            name="Delete Draft",
            app="crm",
            steps=[
                SkillStep(
                    op="click",
                    locator=SkillLocator(automation_id="btnDelete", control_type="Button", name="Delete Draft"),
                    risk="confirm",
                )
            ],
        )
        host.skill_engine.save_skill(risky_skill)
        confirm_prompts: list[str] = []
        host._skill_confirm_fn = lambda _step, reason: (confirm_prompts.append(reason), True)[1]

        res_risky = await host._handle_run_skill({"skill_id": "delete-draft"})
        assert res_risky["ok"] is True, res_risky
        assert len(confirm_prompts) == 1
        assert len(uia_actions) == 1
        assert uia_actions[0].confirmed is True
        assert uia_actions[0].elem_ptr == 0xD001

        # 2. Rung 1 fill_field with submit=True dispatches Enter cleanly after set_value!
        uia_actions.clear()
        driver_lines.clear()
        search_skill = CompiledSkill(
            skill_id="quick-search",
            name="Quick Search",
            app="crm",
            steps=[
                SkillStep(
                    op="fill_field",
                    locator=SkillLocator(automation_id="txtQuery", control_type="Edit", name="Search Query"),
                    value="invoice 2026",
                    submit=True,
                )
            ],
        )
        host.skill_engine.save_skill(search_skill)
        res_search = await host._handle_run_skill({"skill_id": "quick-search"})
        assert res_search["ok"] is True, res_search
        assert len(uia_actions) == 1 and uia_actions[0].op == "set_value"
        assert driver_lines == ["press return"]

        # 3. _default_skill_self_heal filters sensitive elements detected by win_uia.is_sensitive_element
        seen_prompts: list[str] = []

        class FakeTrackAExec:
            def __init__(self, **_kw: Any) -> None:
                pass

            async def run(self, prompt: str, **_kw: Any) -> TrackAResult:
                seen_prompts.append(prompt)
                return TrackAResult(ok=True, text='{"index": 1}', tool_calls=[], model="gemini-3.8-flash", speak=False)

        monkeypatch.setattr("simmy.win_host.has_gemini_api_key", lambda: True)
        monkeypatch.setattr("simmy.win_host.load_gemini_api_key", lambda: "test-key-placeholder")
        monkeypatch.setattr("simmy.win_host.TrackAExecutor", FakeTrackAExec)

        healed = await host._default_skill_self_heal(
            search_skill,
            0,
            search_skill.steps[0],
            [
                # is_password=False, but win_uia.is_sensitive_element MUST catch PIN Code & apiKey!
                {"role": "edit", "name": "ATM PIN Code", "automation_id": "txtPin", "is_password": False},
                {"role": "button", "name": "Continue", "automation_id": "btnContinue", "is_password": False},
                {"role": "edit", "name": "Client Secret", "automation_id": "txtApiKey", "is_password": False},
            ],
        )
        assert healed is not None and healed["name"] == "Continue"
        assert len(seen_prompts) == 1
        assert "PIN Code" not in seen_prompts[0]
        assert "Client Secret" not in seen_prompts[0]
        assert "Continue" in seen_prompts[0]

        # 4. P2-5: arrange_window only pushes UndoEntry AFTER arrange succeeds
        host.undo_stack.clear()
        driver.arrange_ok = False
        assert host.arrange_window("Notepad", "left") is False
        assert len(host.undo_stack) == 0

        driver.arrange_ok = True
        assert host.arrange_window("Notepad", "left") is True
        assert len(host.undo_stack) == 1
        assert host.undo_stack.peek().kind == "window_geometry"

        # 5. P2-5: health_snapshot counts *.json cheaply via os.scandir without calling list_skills()
        def forbid_list_skills():
            raise AssertionError("health_snapshot must NOT call skill_engine.list_skills()!")

        monkeypatch.setattr(host.skill_engine, "list_skills", forbid_list_skills)
        snap = host.health_snapshot()
        assert snap["skills_count"] == 2  # delete-draft.json + quick-search.json

    asyncio.run(run())
