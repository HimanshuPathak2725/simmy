"""Offline tests for the local speech model catalog and installer."""

import asyncio
import array
import hashlib
import sys
import types
from pathlib import Path

import httpx
import pytest

from openskydive.audio import local_speech as speech


def local_model(files=None, *, languages=()):
    files = files or {"model.bin": b"speech model"}
    entries = {name: (f"remote/{name}", len(data), hashlib.sha256(data).hexdigest()) for name, data in files.items()}
    return speech.LocalModel("tiny", "example/model", "revision", entries, "whisper", "int8", languages)


class Response:
    def __init__(self, data, error=None):
        self.data = data
        self.error = error

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def raise_for_status(self):
        if self.error:
            raise self.error

    def iter_bytes(self, _chunk_size):
        yield self.data[:3]
        yield self.data[3:]


class Client:
    def __init__(self, files, error=None):
        self.files, self.error, self.urls, self.closed = files, error, [], False

    def stream(self, method, url):
        self.urls.append((method, url))
        remote = url.split("/resolve/", 1)[1].split("/", 1)[1]
        return Response(self.files.get(remote, b""), self.error)

    def close(self):
        self.closed = True


def setup_model(monkeypatch, tmp_path, files=None, languages=()):
    model = local_model(files, languages=languages)
    monkeypatch.setattr(speech, "MODELS", {"test:model": model})
    monkeypatch.setenv("OPENSKYDIVE_MODELS_DIR", str(tmp_path / "models"))
    return model


def test_local_catalog_and_runtime_readiness(monkeypatch, tmp_path):
    setup_model(monkeypatch, tmp_path)
    assert speech.is_local("test:model")
    assert not speech.is_local("openai:whisper")
    assert speech.models_root() == tmp_path / "models"
    assert speech.model_dir("test:model") == tmp_path / "models" / "tiny"
    assert not speech.installed("test:model")
    monkeypatch.setattr(speech, "python_supported", lambda: False)
    assert "Python 3.12 or 3.13" in speech.problem("test:model")
    monkeypatch.setattr(speech, "python_supported", lambda: True)
    monkeypatch.setattr(speech, "runtime_available", lambda: False)
    assert "local-stt extra" in speech.problem("test:model")
    monkeypatch.setattr(speech, "runtime_available", lambda: True)
    assert "not downloaded" in speech.problem("test:model")


def test_default_model_location_and_missing_optional_runtime(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENSKYDIVE_MODELS_DIR", raising=False)
    monkeypatch.setattr(speech.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(speech.sys, "platform", "darwin")
    assert speech.models_root() == tmp_path / "Library/Application Support/OpenSkydive/models"
    monkeypatch.setattr(
        speech.importlib.metadata,
        "distribution",
        lambda _name: (_ for _ in ()).throw(speech.importlib.metadata.PackageNotFoundError()),
    )
    assert not speech.runtime_available()


def test_downloaded_fallback_skips_excluded_and_unavailable_models(monkeypatch):
    monkeypatch.setattr(
        speech,
        "MODELS",
        {"one": local_model(), "two": local_model()},
    )
    monkeypatch.setattr(speech, "problem", lambda spec: None if spec == "two" else "not ready")
    assert speech.downloaded() == "two"
    assert speech.downloaded("two") is None


def test_installed_checks_each_file_size(monkeypatch, tmp_path):
    model = setup_model(monkeypatch, tmp_path, {"a.bin": b"abc", "b.bin": b"xy"})
    folder = speech.model_dir("test:model")
    folder.mkdir(parents=True)
    (folder / "a.bin").write_bytes(b"abc")
    (folder / "b.bin").write_bytes(b"wrong")
    assert not speech.installed("test:model")
    (folder / "b.bin").write_bytes(b"xy")
    assert speech.installed("test:model")
    assert set(model.files) == {"a.bin", "b.bin"}


def test_install_downloads_and_verifies_every_model_file(monkeypatch, tmp_path):
    files = {"config.json": b"{}", "model.onnx": b"correct onnx bytes"}
    model = setup_model(monkeypatch, tmp_path, files)
    client = Client({remote: files[name] for name, (remote, _, _) in model.files.items()})
    progress = []
    folder = speech.install("test:model", progress.append, http=client)

    assert speech.installed("test:model")
    assert {p.name for p in folder.iterdir()} == set(files)
    assert client.closed is False  # the caller owns a supplied client
    assert len(client.urls) == len(files)
    assert progress[-1] == 1.0
    assert not list(folder.glob("*.part"))


def test_install_can_copy_a_verified_model_from_another_folder(monkeypatch, tmp_path):
    files = {"model.bin": b"copy me"}
    model = setup_model(monkeypatch, tmp_path, files)
    copy = tmp_path / "backup" / model.folder
    copy.mkdir(parents=True)
    (copy / "remote/model.bin").parent.mkdir()
    (copy / "remote/model.bin").write_bytes(files["model.bin"])
    client = Client({})

    folder = speech.install("test:model", copies=[tmp_path / "backup"], http=client)
    assert (folder / "model.bin").read_bytes() == files["model.bin"]
    assert client.urls == []


@pytest.mark.parametrize("data", [b"wrong hash", b"longer than expected"])
def test_install_rejects_unverified_or_oversized_download_and_cleans_temp(monkeypatch, tmp_path, data):
    setup_model(monkeypatch, tmp_path, {"model.bin": b"right"})
    # Keep the expected size the same for the bad-hash case; exercise the size guard separately.
    client = Client({"model.bin": data})
    if len(data) > 5:
        altered = local_model({"model.bin": b"right"})
        monkeypatch.setattr(speech, "MODELS", {"test:model": altered})
        client = Client({"model.bin": data})
    with pytest.raises(speech.LocalSpeechError, match="not the expected one"):
        speech.install("test:model", http=client)
    assert not list(speech.model_dir("test:model").glob("*.part"))
    assert not (speech.model_dir("test:model") / "model.bin").exists()


def test_install_wraps_network_errors_and_closes_its_own_client(monkeypatch, tmp_path):
    setup_model(monkeypatch, tmp_path)
    owned = Client({}, httpx.ConnectError("offline"))
    monkeypatch.setattr(speech.httpx, "Client", lambda **_kwargs: owned)
    with pytest.raises(speech.LocalSpeechError, match=r"Download failed \(ConnectError\)"):
        speech.install("test:model")
    assert owned.closed


def test_install_wraps_directory_errors(monkeypatch, tmp_path):
    setup_model(monkeypatch, tmp_path)
    monkeypatch.setattr(Path, "mkdir", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("denied")))
    with pytest.raises(speech.LocalSpeechError, match="Cannot create the speech model folder"):
        speech.install("test:model", http=Client({}))


def test_install_wraps_file_write_errors(monkeypatch, tmp_path):
    setup_model(monkeypatch, tmp_path)
    monkeypatch.setattr(Path, "replace", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(speech.LocalSpeechError, match="Cannot save the speech model"):
        speech.install("test:model", http=Client({"remote/model.bin": b"speech model"}))


def test_remove_is_idempotent_and_reports_other_errors(monkeypatch, tmp_path):
    setup_model(monkeypatch, tmp_path)
    speech.remove("test:model")
    folder = speech.model_dir("test:model")
    folder.mkdir(parents=True)
    (folder / "model.bin").write_bytes(b"data")
    speech.remove("test:model")
    assert not folder.exists()
    monkeypatch.setattr(speech.shutil, "rmtree", lambda *_a: (_ for _ in ()).throw(OSError("denied")))
    with pytest.raises(speech.LocalSpeechError, match="Cannot remove the speech model"):
        speech.remove("test:model")


def test_language_prefers_explicit_user_language_then_system_locale(monkeypatch):
    monkeypatch.setenv("OPENSKYDIVE_SPEECH_LANGUAGE", "de-DE")
    monkeypatch.setenv("LANG", "fr_FR.UTF-8")
    assert speech.language(("en", "de", "fr")) == "de"
    monkeypatch.delenv("OPENSKYDIVE_SPEECH_LANGUAGE")
    monkeypatch.setattr(speech.sys, "platform", "linux")
    assert speech.language(("en", "fr")) == "fr"
    monkeypatch.setattr(speech.sys, "platform", "darwin")
    locale = types.SimpleNamespace(preferredLanguages=lambda: ["de-DE"])
    monkeypatch.setitem(sys.modules, "Foundation", types.SimpleNamespace(NSLocale=locale))
    assert speech.language(("en", "de")) == "de"


def test_model_transcription_resamples_and_selects_supported_language(monkeypatch, tmp_path):
    setup_model(monkeypatch, tmp_path, languages=("en", "es"))
    calls = []

    class Samples(list):
        def astype(self, _dtype):
            return self

        def __mul__(self, value):
            return Samples(item * value for item in self)

        def __truediv__(self, value):
            return Samples(item / value for item in self)

    class Numpy:
        int16 = "int16"
        float32 = float

        @staticmethod
        def frombuffer(pcm, _dtype):
            values = array.array("h")
            values.frombytes(pcm)
            return Samples(values)

        @staticmethod
        def arange(size):
            return Samples(range(size))

        @staticmethod
        def interp(at, _xp, _fp):
            return Samples([0] * len(at))

    monkeypatch.setitem(sys.modules, "numpy", Numpy)

    class Options:
        intra_op_num_threads = None
        log_severity_level = None

    class Asr:
        def recognize(self, samples, **kwargs):
            calls.append((samples, kwargs))
            return "  recognized words  "

    monkeypatch.setitem(sys.modules, "onnx_asr", types.SimpleNamespace(load_model=lambda *_a, **_kw: Asr()))
    monkeypatch.setitem(sys.modules, "onnxruntime", types.SimpleNamespace(SessionOptions=Options))
    monkeypatch.setattr(speech, "model_dir", lambda _spec: tmp_path)
    instance = speech.Model("test:model")
    assert instance.transcribe(b"\x01\x00" * 1600, 8000, "es") == "recognized words"
    assert calls[0][1] == {"sample_rate": speech.RATE, "language": "es"}
    assert len(calls[0][0]) == 3200
    assert instance.transcribe(b"\x00\x00" * 1600, 16000, "unsupported") == "recognized words"
    assert calls[1][1]["language"] == "en"
    assert instance.transcribe(b"\x00\x00" * 100, 16000) == ""
    assert instance.np is Numpy


def test_local_transcription_async_warm_and_transcribe(monkeypatch):
    calls = []

    def run(*args):
        calls.append(args)
        return "words"

    monkeypatch.setattr(speech, "_run", run)
    transcription = speech.LocalTranscription("test:model", "es")
    asyncio.run(transcription.warm())
    assert asyncio.run(transcription.transcribe(b"audio", 8000)) == "words"
    assert calls == [("test:model", None), ("test:model", b"audio", 8000, "es")]
    assert transcription.last_ms >= 0


def test_run_reuses_loaded_model_and_preload_only_starts_when_ready(monkeypatch):
    loaded = []

    class FakeModel:
        def __init__(self, spec):
            self.spec = spec
            loaded.append(spec)

        def transcribe(self, pcm, rate, hint):
            return f"{pcm}:{rate}:{hint}"

    monkeypatch.setattr(speech, "Model", FakeModel)
    monkeypatch.setattr(speech, "problem", lambda _spec: None)
    monkeypatch.setattr(speech, "_model", None)
    assert speech._run("test:model", b"x", 8000, "en") == "b'x':8000:en"
    assert speech._run("test:model", b"y") == "b'y':16000:"
    assert loaded == ["test:model"]
    monkeypatch.setattr(
        speech.threading, "Thread", lambda **kw: types.SimpleNamespace(start=lambda: loaded.append(kw["args"][0]))
    )
    speech.preload("test:model")
    assert loaded[-1] == "test:model"
    monkeypatch.setattr(speech, "problem", lambda _spec: "not ready")
    speech.preload("test:model")
    assert loaded == ["test:model", "test:model"]


def test_run_reports_unavailable_model(monkeypatch):
    monkeypatch.setattr(speech, "_model", None)
    monkeypatch.setattr(speech, "problem", lambda _spec: "model is not downloaded")
    with pytest.raises(speech.LocalSpeechError, match="not downloaded"):
        speech._run("test:model", None)


def test_cli_speech_model_status_dispatches(monkeypatch, capsys):
    from openskydive import cli

    monkeypatch.setattr(speech, "python_supported", lambda: True)
    monkeypatch.setattr(speech, "runtime_available", lambda: True)
    monkeypatch.setattr(speech, "installed", lambda _spec: False)
    assert cli.main(["speech-model", "status"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines == [f"{spec} missing" for spec in speech.MODELS]
