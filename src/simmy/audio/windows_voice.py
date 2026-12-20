"""Windows voice commands. Keep one mic stream and isolate each planner task."""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import aclosing

from ..act.windows import focused_notepad, notepad_editors, packaged_apps, write_blank_notepad
from ..decide.local import imperative
from ..commands import Command, describe_command, parse_line, quote
from .sources import mic_chunks, wav_chunks
from .stt import make_stt
from .utterance import is_stop
from .voice import VoicePipeline

_PREFIX = r"(?:(?:can|could|would) you )?(?:please )?"
_APP = re.compile(_PREFIX + r"(open|launch|start|close)[, ]+(?:the )?(.+)", re.I)
_LAUNCH_FIRST = re.compile(
    _PREFIX + r"(?:open|launch|start)[, ]+(?:the )?"
    r"(what['’]?s ?app(?: desktop)?|(?:google )?chrome|browser|(?:microsoft )?edge|"
    r"firefox|notepad|calculator|paint|file explorer|visual studio code|spotify)"
    r"(?:[, ]+(?:and(?: then)?|then)\s+|,\s*)(.+)",
    re.I,
)
_EDITOR = re.compile(
    _PREFIX + r"(?:(?:open|launch|start)[, ]+(?:the )?notepad[, .]+(?:(?:and|then|and then) )?)?"
    r"(type|write)[: ,]+(.+)",
    re.I,
)
_INCOMPLETE = re.compile(
    _PREFIX + r"(?:(?:open|launch|start|close|type|write|search|click|press)(?: the)?|(?:let['’]s )?go to)",
    re.I,
)
_MORE = re.compile(r"[,;:?!]|\b(?:and|then|after|with|to|from|in|on|for|into|using|type|write|search|find)\b", re.I)


class SpeechFragments:
    """Join a short pause after an unfinished command before judging who it addresses."""

    def __init__(self, out):
        self.out = out
        self.pending = ""
        self.deadline = 0.0

    def __call__(self, text: str) -> str:
        now = time.monotonic()
        previous, self.pending = self.pending, ""
        if is_stop(text) or text.casefold().rstrip(".!?") == "stop listening":
            return text
        if previous and now <= self.deadline:
            continuation = re.search(r"\b(?:and|then)$", previous, re.I)
            if not imperative(text) or continuation:
                text = f"{previous} {text}"
        phrase = text.rstrip(".!? ,…")
        if (
            _INCOMPLETE.fullmatch(phrase)
            or text.endswith(("...", "…"))
            or re.search(r"\b(?:and|then|send (?:a )?message to|go to|search for|write (?:a|an|the))$", phrase, re.I)
        ):
            self.pending = phrase
            self.deadline = now + 5
            self.out(f"Heard an unfinished request: {text} Continue speaking or repeat the full command.")
            return ""
        return text


def local_plan(text: str) -> list[str] | None:
    """Return only unambiguous local actions. None delegates the entire request."""
    phrase = text.strip().rstrip(".!? ,")
    if re.fullmatch(_PREFIX + r"stop (?:playing|playback|the music|the video)", phrase, re.I):
        return ["press mediastop"]
    if _INCOMPLETE.fullmatch(phrase) or re.search(r"\b(?:and|then)(?: (?:type|write|open|close))?$", phrase, re.I):
        return []
    editor = _EDITOR.fullmatch(phrase)
    if editor:
        content = editor[2].strip()
        quoted = len(content) > 1 and content[0] == content[-1] and content[0] in "\"'"
        if not quoted and (
            _MORE.search(content)
            or len(content.split()) > 12
            or re.match(r"(?:a|an|the|me|some|about|my|your|this|that)\b", content, re.I)
        ):
            return None
        launch = bool(_APP.fullmatch(phrase))
        if not launch and focused_notepad() is None:
            return None
        if quoted:
            content = content[1:-1]
        return (['open "Notepad"'] if launch else []) + ["type " + quote(content)]
    app = _APP.fullmatch(phrase)
    if app and not _MORE.search(app[2]) and re.fullmatch(r"[\w .+'()-]{1,80}", app[2]):
        verb = app[1].lower()
        target = app[2].removesuffix(" please").strip()
        if verb == "start" and target.lower().startswith(("a ", "an ", "my ")):
            return None
        return [("close " if verb == "close" else "open ") + quote(target)]
    return None


def launch_first(text: str) -> tuple[str, str] | None:
    """Separate only an explicit launch and keep the rest of the request intact."""
    match = _LAUNCH_FIRST.fullmatch(text.strip())
    if not match:
        return None
    name, rest = match.groups()
    name = name.replace("’", "'")
    if re.match(r"(?:no\b|actually\b|instead\b|never mind\b|don['’]?t\b|cancel\b)", rest, re.I):
        return None
    return name, rest


async def run_local(lines, brain, text, out):
    """Check each command and target immediately before dispatch."""
    if not lines:
        out("Incomplete command, please repeat the full request.")
        return False

    async def execute(line, editor=None, blank=None):
        cmd = parse_line(line)
        if not isinstance(cmd, Command):
            raise ValueError("Invalid command")
        verdict = await brain.gate.check(cmd, context=text)
        if verdict.action != "allow":
            raise ValueError(verdict.reason)
        if brain.killswitch.stopped or brain.interrupted.is_set():
            raise ValueError("Interrupted by user input")
        if editor is not None and focused_notepad() != editor:
            raise ValueError("Notepad focus changed")
        if blank is not None:
            write_blank_notepad(blank, cmd.args["text"])
            return
        result = await brain.executor.execute(cmd, None, wait_for_app=False)
        if result.error:
            raise ValueError(result.error)

    async def new_editor(previous):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and not brain.killswitch.stopped and not brain.interrupted.is_set():
            targets = [h for h, length in notepad_editors().items() if h not in previous and length == 0]
            if len(targets) == 1:
                return targets[0]
            await asyncio.sleep(0.04)
        raise ValueError("No new blank Notepad tab. Nothing typed.")

    try:
        previous = notepad_editors() if len(lines) > 1 else None
        for line in lines:
            if line.startswith("type "):
                if previous is not None:
                    await execute(line, blank=await new_editor(previous))
                    out("Verified text in the new Notepad document.")
                else:
                    editor = focused_notepad()
                    if not editor:
                        raise ValueError("Notepad focus changed")
                    await execute(line, editor)
                    out("Typed in Notepad.")
            else:
                await execute(line)
                out(f"Requested {line}")
        return True
    except (OSError, ValueError) as exc:
        out(f"Command stopped: {exc}")
        return False


async def listen(args, cfg, brain, new_brain, voice_plan, out):
    """Only final, addressed speech starts work. A stop request cancels pending action."""
    if args.voice_model:
        from .fast_english import FastEnglish

        stt = FastEnglish(args.voice_model, args.voice_review_model)
    else:
        stt = make_stt(cfg.stt, cfg)
    continuous = args.voice_loop
    current = None
    complete = asyncio.Event()
    status = 1
    active_text = ""

    async def confirm(cmd, verdict):
        # A blocking input() in a worker thread keeps reading after cancellation
        # and can consume the next task's answer. Poll the console instead.
        import msvcrt

        while msvcrt.kbhit():
            msvcrt.getwch()
        out(f"Task: {active_text}")
        out(f"Confirm {describe_command(cmd)}? Press Y to allow or N to cancel (15 seconds).")
        deadline = time.monotonic() + 15
        try:
            while time.monotonic() < deadline and not brain.killswitch.stopped:
                if msvcrt.kbhit():
                    key = msvcrt.getwch().casefold()
                    if key == "y":
                        return True
                    if key in {"n", "\r", "\x1b"}:
                        break
                await asyncio.sleep(0.05)
        except OSError:
            pass
        out("No approval. Cancelling this task.")
        if current:
            current.cancel()
        return False

    if continuous and not args.voice_file:
        brain.gate.confirm = confirm

    async def run(text):
        nonlocal status
        started = time.monotonic()
        brain.interrupted.clear()
        try:
            plan = local_plan(text)
            if plan is None:
                launch = launch_first(text)
                if launch:
                    name, rest = launch
                    # Gate the launch as its own operation. The subsequent
                    # actions still receive the entire request for risk checks.
                    if not await run_local(["open " + quote(name)], brain, f"Open {name}", out):
                        status = 1
                        return
                    out(f"Launch requested after {time.monotonic() - started:.2f}s")
                    if re.fullmatch(r"(?:search|search for|send (?:a )?message(?: to)?)[.?! ]*", rest, re.I):
                        out("Missing details. Please say the complete search or message request.")
                        return
                    brain.hints.append(
                        f"Already requested launch of {name}. Check the new screen and allow it to load. "
                        "Do not repeat the launch. Complete the remaining steps only. "
                        "Ask if the target or message is unclear."
                    )
                out(f"Planning: {text}")
                result = await voice_plan(text)
                out(f"Result: {result.status} {result.error or result.summary or ''}")
                status = 0 if result.status in {"done", "asked"} else 1
            else:
                status = 0 if await run_local(plan, brain, text, out) else 1
            out(f"Action time: {time.monotonic() - started:.2f}s")
        except Exception as exc:
            status = 1
            out(f"Task failed: {exc}")
        finally:
            brain.executor.release_all()
            if not continuous:
                complete.set()

    def finished(worker):
        if brain.killswitch.stopped or not continuous or current is not worker:
            return
        out("Listening...")

    async def on_final(text):
        nonlocal current, brain, active_text
        out(f"Heard ({getattr(stt, 'last_ms', 0):.0f} ms): {text}")
        phrase = text.casefold().rstrip(".!?")
        if phrase == "stop listening" or (is_stop(text) and phrase not in {"cancel", "cancel that", "cancel it"}):
            brain.killswitch.trigger("voice stop")
            complete.set()
            return
        if complete.is_set() or brain.killswitch.stopped:
            return
        if current and not current.done():
            if not continuous or text.casefold() == active_text.casefold():
                out("That command is already running.")
                return
            out("Cancelling previous task.")
            brain.interrupt("new voice command")
            current.cancel()
            await asyncio.gather(current, return_exceptions=True)
        if is_stop(text) or brain.killswitch.stopped:
            return
        if current:
            brain = new_brain()
        active_text = text
        current = asyncio.create_task(run(text))
        current.add_done_callback(finished)

    def on_error(reason):
        nonlocal status
        status = 3
        out(f"Speech recognition failed: {reason}")
        if not continuous:
            complete.set()

    pipe = VoicePipeline(
        stt,
        brain.decider,
        partial_every_s=None,
        hangover_ms=810,
        keep_history=False,
        decode_after_ms=210 if args.voice_model else None,
        prepare_final=SpeechFragments(out),
        on_final=on_final,
        on_error=on_error,
    )
    source = wav_chunks(args.voice_file) if args.voice_file else mic_chunks()

    async def hear():
        async with aclosing(source):
            await pipe.run(source)
        if current:
            await current
        complete.set()

    async def prepare_planner():
        warmup = getattr(brain.provider, "warmup", None)
        if warmup is not None:
            try:
                await warmup()
            except Exception as exc:
                out(f"Planner startup failed, will retry on demand: {exc}")

    async def prepare_apps():
        try:
            await asyncio.to_thread(packaged_apps)
        except Exception as exc:
            out(f"Store app lookup unavailable, will retry on demand: {type(exc).__name__}")

    out(f"Listening with {stt.name}. Say stop or press Esc twice to exit.")
    listener = asyncio.create_task(hear())
    planner = asyncio.create_task(prepare_planner()) if continuous else None
    apps = asyncio.create_task(prepare_apps()) if continuous else None
    try:
        while not complete.is_set() and not brain.killswitch.stopped:
            done, _ = await asyncio.wait([listener], timeout=0.1)
            if done:
                await listener
                break
        return 0 if brain.killswitch.stopped else status
    finally:
        workers = [worker for worker in (listener, current, planner, apps) if worker is not None]
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
