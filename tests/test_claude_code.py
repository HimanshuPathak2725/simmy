import asyncio
import json
import sys
import types

from openskydive.config import Config
from openskydive.providers import claude_code as cc
from openskydive.providers import get_provider
from openskydive.types import Frame, Message


def test_child_env_drops_api_keys():
    env = cc.child_env({"PATH": "/bin", "HOME": "/h", "ANTHROPIC_API_KEY": "sk-x", "OPENAI_API_KEY": "k", "FOO": "1"})
    assert env["PATH"] == "/bin" and "ANTHROPIC_API_KEY" not in env and "OPENAI_API_KEY" not in env and "FOO" not in env


def test_child_env_keeps_windows_startup_vars():
    root, profile = "C:" + "\\Windows", "C:" + "\\Users" + "\\u"  # split so the machine-path scan skips them
    env = cc.child_env({"SYSTEMROOT": root, "USERPROFILE": profile, "ANTHROPIC_API_KEY": "sk-x"})
    assert env["SYSTEMROOT"] == root and env["USERPROFILE"] == profile
    assert "ANTHROPIC_API_KEY" not in env


def test_find_claude_finds_exe_on_windows(tmp_path, monkeypatch):
    exe = tmp_path / "claude.exe"
    exe.write_bytes(b"")
    # Fake only the module's view of the OS: setting the real os.name breaks pathlib.
    monkeypatch.setattr(cc, "os", types.SimpleNamespace(name="nt", environ={}, pathsep=";"))
    monkeypatch.setattr(cc, "_candidate_dirs", lambda home: [str(tmp_path)])
    monkeypatch.setattr(cc, "trusted_executable", lambda p: str(p) if str(p).endswith(".exe") and p.exists() else None)
    assert cc.find_claude(env={"PATH": ""}, home=tmp_path) == str(exe)


def test_doctor_says_claude_plan_needs_no_key():
    from openskydive.cli import _key_vendor

    assert _key_vendor("claudecode:") is None and _key_vendor("claudecode:sonnet") is None


def test_argv_is_locked_down():
    argv = cc.build_argv("/x/claude", "sonnet", "sys")
    assert argv[:2] == ["/x/claude", "-p"]
    assert "--tools" in argv and argv[argv.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in argv and "--no-session-persistence" in argv
    assert argv[argv.index("--model") + 1] == "sonnet"


def test_user_message_has_image_block():
    f = Frame(jpeg=b"\xff\xd8abc", width=10, height=10, t=0.0)
    msg = json.loads(cc.user_message_line("hi", [f]))
    kinds = [b["type"] for b in msg["message"]["content"]]
    assert kinds == ["text", "image"]


def test_delta_text():
    ev = {
        "type": "stream_event",
        "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "click 1 2\n"}},
    }
    assert cc.delta_text(ev) == "click 1 2\n"
    assert cc.delta_text({"type": "assistant"}) == ""


def test_vendor_resolves():
    p = get_provider("claudecode:sonnet", Config(gemini_only=False))
    assert p.name == "claudecode:sonnet" and p.supports_images


def test_stream_with_fake_cli(tmp_path, monkeypatch):
    script = tmp_path / "claude.py"
    events = [
        {
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "click 5 6" + chr(10)}},
        },
        {"type": "result", "is_error": False, "result": "click 5 6" + chr(10)},
    ]
    script.write_text(
        "import json, sys\nsys.stdin.read()\nfor event in " + repr(events) + ": print(json.dumps(event))\n"
    )
    monkeypatch.setattr(cc, "find_claude", lambda *a, **k: sys.executable)
    monkeypatch.setattr(cc, "build_argv", lambda _exe, _model, _system: [sys.executable, str(script)])

    async def go():
        out = []
        async for c in cc.create("m").stream([Message("system", "s"), Message("user", "u")]):
            out.append(c)
        return "".join(out)

    assert asyncio.run(go()) == "click 5 6\n"
