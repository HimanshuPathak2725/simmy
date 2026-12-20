"""Offline regressions for FixtureApp benchmark setup (no Mac, capture, or input)."""

import asyncio
import array
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openskydive import bench_live
from openskydive.audio import write_wav
from openskydive.commands import Command, parse_all
from openskydive.config import Config


class StubProcess:
    def __init__(self, output=b"", returncode=0):
        self.output = output
        self.returncode = returncode

    async def communicate(self):
        return self.output, b""

    async def wait(self):
        return self.returncode


def make_bench(tmp_path):
    return bench_live.Bench(
        Config(), openskydive=tmp_path / "openskydive", fixture=tmp_path / "fixture", out_dir=tmp_path
    )


def test_calibration_uses_target_crop_only_for_scripts(monkeypatch, tmp_path):
    calls = []

    async def subprocess(_binary, subcommand, *args, **_kwargs):
        calls.append((subcommand, *args))
        if subcommand == "locate":
            ident = args[args.index("--id") + 1]
            positions = {"search-field": (b"1000 565", b"42 54"), "result-2": (b"940 623", b"28 151")}
            return StubProcess(positions[ident]["--in-app-frame" in args])
        if subcommand == "read":
            assert args == ("--app", "FixtureApp", "--id", "result-label")
            return StubProcess(bench_live.EXPECT_SEARCH.encode())
        return StubProcess()

    monkeypatch.setattr(bench_live.asyncio, "create_subprocess_exec", subprocess)
    monkeypatch.setattr(bench_live.asyncio, "sleep", AsyncMock())
    bench = make_bench(tmp_path)
    monkeypatch.setattr(bench, "fixture_up", AsyncMock())

    scripts = asyncio.run(bench.calibrate())
    # The preparatory local operation still uses display pixels.
    assert [call for call in calls if call[0] == "act"] == [
        ("act", "--mode", "background", "--app", "FixtureApp", "click 1000 565", 'type "Jev"', "press enter")
    ]
    assert all(call[1:3] == ("--app", "FixtureApp") for call in calls if call[0] == "locate")
    commands = [parse_all(script, width=436, height=356) for script in scripts]
    assert all(isinstance(command, Command) for turn in commands for command in turn)
    assert [turn[0].raw for turn in commands] == ["click 42 54", "click 28 151"]


@pytest.mark.parametrize(("output", "returncode"), [(b"", 1), (b"not coords", 0), (b"11 23", 1)])
def test_calibration_does_not_act_without_valid_lookup(monkeypatch, tmp_path, output, returncode):
    calls = []

    async def subprocess(_binary, subcommand, *_args, **_kwargs):
        calls.append(subcommand)
        return StubProcess(output, returncode)

    monkeypatch.setattr(bench_live.asyncio, "create_subprocess_exec", subprocess)
    monkeypatch.setattr(bench_live.asyncio, "sleep", AsyncMock())
    bench = make_bench(tmp_path)
    monkeypatch.setattr(bench, "fixture_up", AsyncMock())

    with pytest.raises(RuntimeError, match="calibration failed"):
        asyncio.run(bench.calibrate())
    assert "act" not in calls


def test_calibration_reports_failed_fixture_preparation(monkeypatch, tmp_path):
    calls = []

    async def subprocess(_binary, subcommand, *_args, **_kwargs):
        calls.append(subcommand)
        return StubProcess(b"1000 565") if subcommand == "locate" else StubProcess(returncode=1)

    monkeypatch.setattr(bench_live.asyncio, "create_subprocess_exec", subprocess)
    monkeypatch.setattr(bench_live.asyncio, "sleep", AsyncMock())
    bench = make_bench(tmp_path)
    monkeypatch.setattr(bench, "fixture_up", AsyncMock())

    with pytest.raises(RuntimeError, match="could not prepare FixtureApp"):
        asyncio.run(bench.calibrate())
    assert calls == ["locate", "act"]


def test_calibration_requires_fixture_readback_even_after_zero_exit(monkeypatch, tmp_path):
    calls = []

    async def subprocess(_binary, subcommand, *args, **_kwargs):
        calls.append((subcommand, *args))
        if subcommand == "locate":
            return StubProcess(b"1000 565")
        if subcommand == "act":
            # The native act prints individual command failures but exits zero.
            return StubProcess(b"  FAIL press enter  via=ax error=not handled")
        return StubProcess(b"No search yet")

    monkeypatch.setattr(bench_live.asyncio, "create_subprocess_exec", subprocess)
    monkeypatch.setattr(bench_live.asyncio, "sleep", AsyncMock())
    bench = make_bench(tmp_path)
    monkeypatch.setattr(bench, "fixture_up", AsyncMock())

    with pytest.raises(RuntimeError, match="FixtureApp did not show"):
        asyncio.run(bench.calibrate())
    assert [call[0] for call in calls] == ["locate", "act", "read"]


@pytest.mark.parametrize("override", [False, True])
def test_bench_picks_bundled_native_client_or_override(monkeypatch, tmp_path, override):
    from openskydive.cli import build_parser

    root = tmp_path / "repo"
    monkeypatch.setattr(bench_live, "__file__", str(root / "src/openskydive/bench_live.py"))
    build = root / "app/build"
    build.mkdir(parents=True)
    (build / "FixtureApp.app").mkdir()
    # Spelled as one path so the public export renames it with the default.
    expected = tmp_path / "chosen-client" if override else root / "app/build/openskydive-client"
    expected.touch()
    argv = ["bench", "live", "--wav", "synthetic.wav", "--out-dir", str(tmp_path)]
    if override:
        argv.extend(["--openskydive", str(expected)])
    args = build_parser().parse_args(argv)
    monkeypatch.setattr(bench_live, "read_wav", lambda _path: (b"\x00\x00" * 480, 24000))

    class NativeClientSelected(Exception):
        pass

    def bench(_cfg, *, openskydive: Path, fixture, out_dir):
        assert openskydive == expected
        assert fixture == build / "FixtureApp.app"
        raise NativeClientSelected

    monkeypatch.setattr(bench_live, "Bench", bench)
    with pytest.raises(NativeClientSelected):
        asyncio.run(bench_live.bench_live(args, Config()))


def test_audio_helpers_make_and_validate_wav_without_macos_tools(monkeypatch, tmp_path):
    calls = []

    def run(args, check):
        calls.append(args)
        if args[0] == "say":
            Path(args[args.index("-o") + 1]).write_bytes(b"aiff")
        else:
            write_wav(args[-1], b"\x00\x00" * 800, 24000)
        assert check

    monkeypatch.setattr(bench_live.subprocess, "run", run)
    output = bench_live.make_wav("spoken words", tmp_path / "request.wav")
    assert output.exists() and not output.with_suffix(".aiff").exists()
    assert calls[0][:3] == ["say", "-o", str(tmp_path / "request.aiff")]
    assert bench_live.read_wav(output) == (b"\x00\x00" * 800, 24000)

    invalid = tmp_path / "stereo.wav"
    with wave.open(str(invalid), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(b"\x00\x00" * 4)
    with pytest.raises(ValueError, match="16-bit mono WAV"):
        bench_live.read_wav(invalid)


def test_voiced_span_handles_silence_edges_and_audio_with_no_voice():
    pcm = array.array("h", [0] * 100 + [4000] * 100 + [0] * 100).tobytes()
    assert bench_live.voiced_span(pcm, 5000, threshold_db=-30) == (0.02, 0.04)
    silence = array.array("h", [0] * 50).tobytes()
    assert bench_live.voiced_span(silence, 5000) == (0.0, 0.01)


def test_counting_decider_and_bench_cost_account_for_screenshots():
    class Inner:
        name = "fake-decider"

        async def decide(self, questions, **kwargs):
            return questions + kwargs.get("extra", [])

    counter = {"calls": 0, "images": 0}
    wrapped = bench_live.CountingDecider(Inner(), counter)
    assert wrapped.name == "fake-decider"
    assert asyncio.run(wrapped.decide(["answer"], images=[1, 2])) == ["answer"]
    assert counter == {"calls": 1, "images": 2}
    assert bench_live.decision_cost(counter) == pytest.approx(0.00035)


def test_bench_result_table_formats_empty_and_multiple_modes():
    assert bench_live.median([None, 7, 3]) == 5
    assert bench_live.median([None]) is None
    assert bench_live._fmt(None) == "-" and bench_live._fmt(1.234, 2) == "1.23"
    result = bench_live.RunResult("live", 1, ok=True, end_to_first_ms=125, guard_passed=3, guard_blocked=1)
    text = bench_live.table([result, bench_live.RunResult("planner", 2)])
    assert "| live | planner |" in text
    assert "1/1" in text and "0/1" in text and "125" in text
    assert "Frames checked by the guard (total) | 4 | 0 |" in text


def test_live_bench_reports_missing_build_products(tmp_path):
    args = SimpleNamespace(openskydive=tmp_path / "missing-client", fixture=tmp_path / "missing-fixture", out_dir=None)
    assert asyncio.run(bench_live.bench_live(args, Config())) == 2


def test_guard_watchdog_stops_the_session_once():
    class Guard:
        def held_too_long(self):
            return True

    class Session:
        guard_stopped = False
        stopped = 0

        async def stop_for_guard(self):
            self.stopped += 1

    session = Session()
    asyncio.run(bench_live.guard_watchdog(session, Guard()))
    asyncio.run(bench_live.guard_watchdog(session, Guard()))
    assert session.guard_stopped and session.stopped == 1
