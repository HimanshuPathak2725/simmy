import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "dmg_brain", Path(__file__).resolve().parents[1] / "scripts" / "dmg_brain.py"
)
dmg_brain = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dmg_brain)

SP = "Contents/Resources/brain/python/lib/python3.13/site-packages"


def _put(app: Path, rel: str, data: bytes) -> None:
    p = app / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def test_leak_check_ignores_third_party_wheels_but_not_our_files(tmp_path):
    runner_home = b"/Users/" + b"runner"
    needle = [runner_home]
    _put(tmp_path, f"{SP}/PIL/_imaging.so", b"built in " + runner_home + b"/work")
    _put(tmp_path, f"{SP}/cryptography-51.dist-info/sboms/x.json", runner_home)
    _put(tmp_path, f"{SP}/openskydive/cli.py", runner_home)
    _put(tmp_path, f"{SP}/openskydive-0.1.0.dist-info/RECORD", runner_home)
    _put(tmp_path, "Contents/MacOS/OpenSkydive", runner_home)
    assert set(dmg_brain.leaks(tmp_path, needle)) == {
        "Contents/MacOS/OpenSkydive",
        f"{SP}/openskydive-0.1.0.dist-info/RECORD",
        f"{SP}/openskydive/cli.py",
    }
