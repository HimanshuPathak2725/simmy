"""The CI gate's own checks (scripts/ci/gate.py) and manifest renderer."""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GATE_PATH = ROOT / "scripts" / "ci" / "gate.py"

pytestmark = pytest.mark.skipif(sys.version_info < (3, 11), reason="gate.py needs tomllib")


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("ci_gate", GATE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GOOD = """\
name: x
on:
  pull_request:
permissions:
  contents: read
jobs:
  a:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
      - run: echo ok
"""


def problems_of(gate, tmp_path, text):
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    path = wf / "w.yml"
    path.write_text(text)
    gate.ROOT = tmp_path
    try:
        return gate.workflow_problems(path)
    finally:
        gate.ROOT = ROOT


def test_a_clean_workflow_passes(gate, tmp_path):
    assert problems_of(gate, tmp_path, GOOD) == []


@pytest.mark.parametrize(
    "change, expected",
    [
        (("  pull_request:", "  pull_request_target:"), "pull_request_target"),
        (("@3d3c42e5aac5ba805825da76410c181273ba90b1", "@v7"), "not pinned by full commit SHA"),
        (("    timeout-minutes: 5\n", ""), "has no timeout-minutes"),
        (("  contents: read", "  contents: write"), "top-level permissions must be read-only"),
        (("permissions:\n  contents: read\n", ""), "no top-level permissions"),
        (("    timeout-minutes: 5\n", "    timeout-minutes: 5\n    continue-on-error: true\n"), "continue-on-error"),
    ],
)
def test_each_policy_rule_is_enforced(gate, tmp_path, change, expected):
    problems = problems_of(gate, tmp_path, GOOD.replace(*change))
    assert any(expected in p for p in problems), problems


def test_local_actions_need_no_pin(gate, tmp_path):
    assert (
        problems_of(
            gate,
            tmp_path,
            GOOD.replace("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "./.github/actions/local"),
        )
        == []
    )


def test_the_repo_workflows_pass_the_policy(gate):
    assert gate.workflows() == []


def test_every_python_dependency_is_pinned_exactly(gate, tmp_path):
    out = tmp_path / "pins.txt"
    assert gate.pins(out) == []
    lines = out.read_text().splitlines()
    assert lines and all("==" in line and ";" not in line for line in lines)


def test_leak_patterns(gate):
    home = "/" + "Users/" + "someone/project"
    assert gate.MACHINE_PATH.search(home)
    assert gate.MACHINE_PATH.search("/" + "home/" + "someone")
    assert not gate.MACHINE_PATH.search("/" + "Users/" + "Shared/x")
    mail = "someone" + "@" + "mail.test"
    assert gate.EMAIL.search(mail) and not gate.EMAIL_OK.search(mail)
    for ok in ("a" + "@" + "example.com", "1+a" + "@" + "users.noreply.github.com"):
        assert gate.EMAIL_OK.search(gate.EMAIL.search(ok).group(0))
    assert not gate.EMAIL.search("cargo-deny" + "@" + "0.22.1")  # a version, not an address


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "ci" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_render_manifests_generates_valid_winget_and_scoop(tmp_path):
    rm = load_script("render_manifests")
    msi_sha = "a" * 64
    zip_sha = "b" * 64
    product_code = "{981FD690-B3CC-461C-87FB-E013004F4140}"
    rc = rm.main(
        [
            "--version",
            "0.2.0",
            "--msi-sha256",
            msi_sha,
            "--zip-sha256",
            zip_sha,
            "--product-code",
            product_code,
            "--release-date",
            "2026-12-20",
            "--out-dir",
            str(tmp_path),
        ]
    )
    assert rc == 0
    winget_dir = tmp_path / "winget" / "h" / "HimanshuPathak2725" / "Simmy" / "0.2.0"
    installer_yaml = (winget_dir / "HimanshuPathak2725.Simmy.installer.yaml").read_text(encoding="utf-8")
    assert "PackageVersion: 0.2.0" in installer_yaml
    assert "ManifestVersion: 1.28.0" in installer_yaml
    assert f"InstallerSha256: {msi_sha.upper()}" in installer_yaml
    assert f"ProductCode: '{product_code}'" in installer_yaml
    assert "Simmy-0.2.0-x64.msi" in installer_yaml
    assert "__VERSION__" not in installer_yaml
    assert "__PRODUCT_CODE__" not in installer_yaml

    scoop = json.loads((tmp_path / "simmy.json").read_text(encoding="utf-8"))
    assert scoop["version"] == "0.2.0"
    assert scoop["architecture"]["64bit"]["hash"] == zip_sha
    assert scoop["architecture"]["64bit"]["url"].endswith("/v0.2.0/Simmy-0.2.0-x64-portable.zip")


def test_render_manifests_rejects_bad_inputs(tmp_path):
    rm = load_script("render_manifests")
    pc = "{981FD690-B3CC-461C-87FB-E013004F4140}"
    for bad_args in (
        [
            "--version",
            "v0.2.0",
            "--msi-sha256",
            "a" * 64,
            "--zip-sha256",
            "b" * 64,
            "--product-code",
            pc,
            "--out-dir",
            str(tmp_path),
        ],
        [
            "--version",
            "0.2.0",
            "--msi-sha256",
            "xyz",
            "--zip-sha256",
            "b" * 64,
            "--product-code",
            pc,
            "--out-dir",
            str(tmp_path),
        ],
        [
            "--version",
            "0.2.0",
            "--msi-sha256",
            "a" * 64,
            "--zip-sha256",
            "b" * 32,
            "--product-code",
            pc,
            "--out-dir",
            str(tmp_path),
        ],
        [
            "--version",
            "0.2.0",
            "--msi-sha256",
            "a" * 64,
            "--zip-sha256",
            "b" * 64,
            "--product-code",
            "not-a-guid",
            "--out-dir",
            str(tmp_path),
        ],
    ):
        with pytest.raises(SystemExit):
            rm.main(bad_args)


def test_windows_skip_list_names_only_tests_that_exist():
    """A stale entry would silently skip nothing; a typo would never skip. Both fail here."""
    conftest = ROOT / "tests" / "conftest.py"
    spec = importlib.util.spec_from_file_location("tests_conftest", conftest)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    missing = []
    for node_id, reason in mod.WINDOWS_KNOWN_FAILURES.items():
        assert reason.strip(), node_id
        rel, name = node_id.split("::")
        tree = ast.parse((ROOT / rel).read_text())
        names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        if name not in names:
            missing.append(node_id)
    assert missing == []
