"""Offline tests for scripts/simmy-completion.ps1 (CLI parity and PowerShell syntax)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "simmy-completion.ps1"

SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from simmy.cli import build_parser  # noqa: E402


def _subparsers_action(parser: argparse.ArgumentParser) -> argparse._SubParsersAction:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    raise AssertionError(f"No subparsers found on parser {parser.prog!r}")


def _option_flags(parser: argparse.ArgumentParser) -> set[str]:
    return {flag for action in parser._actions for flag in action.option_strings}


def _cli_schema() -> dict:
    parser = build_parser()
    top = _subparsers_action(parser)
    subcommands = {}
    for name, sub in top.choices.items():
        nested = {}
        try:
            nested_action = _subparsers_action(sub)
        except AssertionError:
            nested_action = None
        if nested_action is not None:
            for nname, nsub in nested_action.choices.items():
                nested[nname] = {"flags": sorted(_option_flags(nsub)), "choices": _option_choices(nsub)}
        subcommands[name] = {
            "flags": sorted(_option_flags(sub)),
            "choices": _option_choices(sub),
            "nested": nested,
        }
    return {"flags": sorted(_option_flags(parser)), "subcommands": subcommands}


def _option_choices(parser: argparse.ArgumentParser) -> dict[str, list[str]]:
    out = {}
    for action in parser._actions:
        if action.option_strings and action.choices:
            for flag in action.option_strings:
                out[flag] = [str(c) for c in action.choices]
    return out


def _available_shells() -> list[tuple[str, str]]:
    shells = []
    pwsh = shutil.which("pwsh")
    if pwsh:
        shells.append(("pwsh", pwsh))
    if sys.platform == "win32":
        powershell = shutil.which("powershell")
        if powershell:
            shells.append(("powershell", powershell))
    return shells


def _run_ps(exe: str, code: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command", code],
        cwd=str(cwd or ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _complete_with_shell(exe: str, cases: list[tuple[str, int]], cwd: Path | None = None) -> list[list[dict]]:
    cases_json = json.dumps([{"line": line, "cursor": cursor} for line, cursor in cases])
    script_literal = str(SCRIPT).replace("'", "''")
    cases_literal = cases_json.replace("'", "''")
    ps_code = (
        "$ErrorActionPreference = 'Stop'\n"
        f". '{script_literal}'\n"
        f"$cases = ConvertFrom-Json '{cases_literal}'\n"
        "$all = @()\n"
        "foreach ($c in $cases) {\n"
        "  $res = [System.Management.Automation.CommandCompletion]::CompleteInput($c.line, [int]$c.cursor, $null)\n"
        "  $items = @($res.CompletionMatches | ForEach-Object {\n"
        "    [PSCustomObject]@{\n"
        "      text = $_.CompletionText\n"
        "      list = $_.ListItemText\n"
        "      type = $_.ResultType.ToString()\n"
        "      tip  = $_.ToolTip\n"
        "    }\n"
        "  })\n"
        "  $all += ,$items\n"
        "}\n"
        "ConvertTo-Json -InputObject $all -Depth 4 -Compress\n"
    )
    proc = _run_ps(exe, ps_code, cwd=cwd)
    assert proc.returncode == 0, f"{exe} failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    parsed = json.loads(proc.stdout.strip())
    return parsed


def test_script_exists_and_uses_native_argument_completer():
    assert SCRIPT.is_file()
    raw = SCRIPT.read_bytes()
    text = raw.decode("ascii")  # keeps Windows PowerShell 5.1 BOM-free parsing safe
    assert "Register-ArgumentCompleter" in text
    assert "-Native" in text
    assert "@('simmy', 'simmy.exe')" in text
    assert "[System.Management.Automation.CompletionResult]" in text
    assert "$PROFILE" in text
    assert "simmy-completion.ps1" in text


def test_script_is_offline_self_contained_and_leaves_caller_state_clean():
    text = SCRIPT.read_text(encoding="ascii")
    forbidden_patterns = (
        r"\bInvoke-WebRequest\b",
        r"\bInvoke-RestMethod\b",
        r"\bWebClient\b",
        r"\bHttpClient\b",
        r"\bStart-BitsTransfer\b",
        r"\bImport-Module\b",
        r"\bInstall-Module\b",
        r"\bFind-Module\b",
        r"\bAdd-Type\b",
        r"https?://",
        r"\.dll\b",
    )
    for pattern in forbidden_patterns:
        assert not re.search(pattern, text, flags=re.IGNORECASE), f"Forbidden pattern {pattern!r} found"

    # Must not mutate the caller's shell preferences when dot-sourced.
    assert not re.search(r"^\s*Set-StrictMode\b", text, flags=re.MULTILINE)
    assert not re.search(r"^\s*\$ErrorActionPreference\s*=", text, flags=re.MULTILINE)


def test_script_mentions_every_cli_command_nested_command_and_flag():
    text = SCRIPT.read_text(encoding="ascii")
    schema = _cli_schema()

    for flag in schema["flags"]:
        assert re.search(rf"'{re.escape(flag)}'", text), f"Missing top-level flag {flag}"

    for name, info in schema["subcommands"].items():
        assert re.search(rf"'{re.escape(name)}'", text), f"Missing subcommand {name}"
        for flag in info["flags"]:
            assert re.search(rf"'{re.escape(flag)}'", text), f"Missing flag {flag} for {name}"
        for flag, choices in info["choices"].items():
            for choice in choices:
                assert re.search(rf"'{re.escape(choice)}'", text), f"Missing choice {choice} for {name} {flag}"
        for nname, ninfo in info["nested"].items():
            assert re.search(rf"'{re.escape(nname)}'", text), f"Missing nested subcommand {name} {nname}"
            for flag in ninfo["flags"]:
                assert re.search(rf"'{re.escape(flag)}'", text), f"Missing flag {flag} for {name} {nname}"
            for flag, choices in ninfo["choices"].items():
                for choice in choices:
                    assert re.search(rf"'{re.escape(choice)}'", text), (
                        f"Missing choice {choice} for {name} {nname} {flag}"
                    )


SHELLS = _available_shells()


@pytest.mark.skipif(not shutil.which("pwsh"), reason="pwsh is not installed in this environment")
def test_pwsh_ast_syntax_is_valid():
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    script_literal = str(SCRIPT).replace("'", "''")
    ps_code = (
        "$tokens = $null; $errors = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{script_literal}', [ref]$tokens, [ref]$errors); "
        "if ($errors.Count -gt 0) { $errors | ForEach-Object { $_.ToString() }; exit 1 }"
    )
    proc = _run_ps(pwsh, ps_code)
    assert proc.returncode == 0, f"pwsh parse failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.skipif(
    sys.platform != "win32" or not shutil.which("powershell"),
    reason="Windows PowerShell 5.1 is not installed in this environment",
)
def test_windows_powershell_51_ast_syntax_is_valid():
    powershell = shutil.which("powershell")
    assert powershell is not None
    script_literal = str(SCRIPT).replace("'", "''")
    ps_code = (
        "$tokens = $null; $errors = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{script_literal}', [ref]$tokens, [ref]$errors); "
        "if ($errors.Count -gt 0) { $errors | ForEach-Object { $_.ToString() }; exit 1 }"
    )
    proc = _run_ps(powershell, ps_code)
    assert proc.returncode == 0, f"Windows PowerShell 5.1 parse failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.skipif(not SHELLS, reason="No PowerShell executable available")
@pytest.mark.parametrize("shell_name,shell_exe", SHELLS)
def test_live_completion_parity_with_cli_parser(shell_name, shell_exe):
    schema = _cli_schema()
    cases: list[tuple[str, int]] = []
    index: dict[str, int] = {}

    def add_case(key: str, line: str, cursor: int | None = None) -> None:
        index[key] = len(cases)
        cases.append((line, len(line) if cursor is None else cursor))

    add_case("top_subcommands", "simmy ")
    add_case("top_subcommands_exe", "simmy.exe ")
    add_case("top_flag_help", "simmy --h")
    add_case("top_flag_version", "simmy --v")
    add_case("prefix_doctor", "simmy d")
    add_case("midline_doctor", "simmy d --ping", cursor=7)
    add_case("replay_flag_help", "simmy replay --h")

    # Windows PowerShell 5.1 does not invoke native argument completers for bare
    # '-', '--', or single-dash flags; trailing space completes all flags on both
    # shells, while pwsh additionally dispatches bare '-' and '--' prefixes.
    flag_suffix = "-" if shell_name == "pwsh" else ""
    if shell_name == "pwsh":
        add_case("top_flags_double_dash", "simmy --")
        add_case("top_flags_single_dash", "simmy -")

    for name, info in schema["subcommands"].items():
        if info["nested"]:
            add_case(f"sub:{name}:nested", f"simmy {name} ")
            if shell_name == "pwsh":
                add_case(f"sub:{name}:flags", f"simmy {name} -")
            else:
                add_case(f"sub:{name}:flags", f"simmy {name} --h")
            for nname in info["nested"]:
                add_case(f"nested:{name}:{nname}:flags", f"simmy {name} {nname} {flag_suffix}")
                for flag, choices in info["nested"][nname]["choices"].items():
                    if choices:
                        add_case(f"choice:{name}:{nname}:{flag}", f"simmy {name} {nname} {flag} ")
        else:
            add_case(f"sub:{name}:flags", f"simmy {name} {flag_suffix}")
            for flag, choices in info["choices"].items():
                if choices:
                    add_case(f"choice:{name}:{flag}", f"simmy {name} {flag} ")

    results = _complete_with_shell(shell_exe, cases)

    def texts(key: str) -> set[str]:
        items = results[index[key]]
        for item in items:
            assert item["tip"], f"[{shell_name}] Empty tooltip for {key}: {item}"
        return {item["text"] for item in items}

    expected_top = set(schema["subcommands"].keys())
    assert texts("top_subcommands") == expected_top
    assert texts("top_subcommands_exe") == expected_top
    assert texts("top_flag_help") == {"--help"}
    assert texts("top_flag_version") == {"--version"}
    assert texts("prefix_doctor") == {"doctor"}
    assert texts("midline_doctor") == {"doctor"}
    assert texts("replay_flag_help") == {"--help"}
    if shell_name == "pwsh":
        assert texts("top_flags_double_dash") == {f for f in schema["flags"] if f.startswith("--")}
        assert texts("top_flags_single_dash") == set(schema["flags"])

    for name, info in schema["subcommands"].items():
        if info["nested"]:
            assert texts(f"sub:{name}:nested") == set(info["nested"].keys()), (
                f"[{shell_name}] nested mismatch for {name}"
            )
            if shell_name == "pwsh":
                assert texts(f"sub:{name}:flags") == set(info["flags"]), f"[{shell_name}] flag mismatch for {name}"
            else:
                assert texts(f"sub:{name}:flags") == {"--help"}, f"[{shell_name}] flag mismatch for {name}"
            for nname, ninfo in info["nested"].items():
                assert texts(f"nested:{name}:{nname}:flags") == set(ninfo["flags"]), (
                    f"[{shell_name}] flag mismatch for {name} {nname}"
                )
                for flag, choices in ninfo["choices"].items():
                    assert texts(f"choice:{name}:{nname}:{flag}") == set(choices), (
                        f"[{shell_name}] choice mismatch for {name} {nname} {flag}"
                    )
        else:
            if name == "replay" and shell_name != "pwsh":
                # Trailing space on replay offers 'runs' (and matching paths), not flags.
                assert "runs" in texts(f"sub:{name}:flags")
            else:
                assert texts(f"sub:{name}:flags") == set(info["flags"]), f"[{shell_name}] flag mismatch for {name}"
            for flag, choices in info["choices"].items():
                assert texts(f"choice:{name}:{flag}") == set(choices), (
                    f"[{shell_name}] choice mismatch for {name} {flag}"
                )


@pytest.mark.skipif(not SHELLS, reason="No PowerShell executable available")
@pytest.mark.parametrize("shell_name,shell_exe", SHELLS)
def test_replay_and_path_completion_and_no_scope_pollution(shell_name, shell_exe, tmp_path):
    (tmp_path / "session.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("ignore\n", encoding="utf-8")
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    (tmp_path / "sample.wav").write_bytes(b"RIFF")
    (tmp_path / "logs dir").mkdir()

    sep = os.sep
    cases = [
        ("replay", "simmy replay "),
        ("config", "simmy run --config "),
        ("voice_file", "simmy run --voice-file "),
        ("runs_dir", "simmy run --runs-dir "),
        ("update_to", "simmy update download --to "),
    ]
    results = _complete_with_shell(shell_exe, [(line, len(line)) for _, line in cases], cwd=tmp_path)
    by_key = {key: {item["text"] for item in items} for (key, _), items in zip(cases, results)}

    assert "runs" in by_key["replay"]
    assert "session.jsonl" in by_key["replay"]
    assert f"'logs dir{sep}'" in by_key["replay"]
    assert "notes.txt" not in by_key["replay"]

    assert "config.toml" in by_key["config"]
    assert "notes.txt" not in by_key["config"]

    assert "sample.wav" in by_key["voice_file"]
    assert "notes.txt" not in by_key["voice_file"]

    assert f"'logs dir{sep}'" in by_key["runs_dir"]
    assert "config.toml" not in by_key["runs_dir"]

    assert f"'logs dir{sep}'" in by_key["update_to"]
    assert "session.jsonl" not in by_key["update_to"]

    # Dot-sourcing must not add variables or functions, nor change $ErrorActionPreference.
    script_literal = str(SCRIPT).replace("'", "''")
    probe = (
        "$ErrorActionPreference = 'Continue'\n"
        "$varsBefore = @(Get-Variable -Scope Local | Select-Object -ExpandProperty Name)\n"
        "$funcsBefore = @(Get-ChildItem Function: | Select-Object -ExpandProperty Name)\n"
        f". '{script_literal}'\n"
        "$varsAfter = @(Get-Variable -Scope Local | Select-Object -ExpandProperty Name)\n"
        "$funcsAfter = @(Get-ChildItem Function: | Select-Object -ExpandProperty Name)\n"
        "$newVars = @($varsAfter | Where-Object { $varsBefore -notcontains $_ -and $_ -ne 'varsBefore' -and $_ -ne 'funcsBefore' })\n"
        "$newFuncs = @($funcsAfter | Where-Object { $funcsBefore -notcontains $_ })\n"
        "Write-Output ([PSCustomObject]@{ eap = $ErrorActionPreference.ToString(); vars = $newVars; funcs = $newFuncs } | ConvertTo-Json -Compress)\n"
    )
    proc = _run_ps(shell_exe, probe, cwd=tmp_path)
    assert proc.returncode == 0, f"[{shell_name}] probe failed:\n{proc.stdout}\n{proc.stderr}"
    state = json.loads(proc.stdout.strip())
    assert state["eap"] == "Continue"
    assert state["vars"] == []
    assert state["funcs"] == []
