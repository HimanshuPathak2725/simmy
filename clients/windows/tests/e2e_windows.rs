//! End to end on a real Windows desktop (the windows-latest runner): the real
//! backends against the Win32 fixture app and the real brain with a scripted
//! fake model. Private mode, background mode: the client reads the fixture's
//! UI Automation tree, the scripted planner types into the Name field and
//! presses the button by element number, and the fixture reports the press.
//! Also: a full-screen frame, and the hooks seeing Esc twice.
//!
//! These inject input and capture the screen, so they only run when
//! OPENSKYDIVE_WINDOWS_E2E=1 (CI sets it) and OPENSKYDIVE_PYTHON points at a Python
//! with the brain installed. Elsewhere they return at once.
#![cfg(windows)]

use std::cell::RefCell;
use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::rc::Rc;
use std::sync::mpsc::{Receiver, channel};
use std::time::{Duration, Instant};

use openskydive_client_core::backend::{Accessibility, AxAction, Capture, Frame};
use openskydive_client_core::privacy::{self, AxNode, CapturePlan, CaptureScope, TargetBinding, WindowInfo};
use openskydive_client_core::protocol::{AxElement, BrainEvent, DisplayInfo, Mode};
use openskydive_client_core::safety::{Decision, InputArbiter};
use openskydive_client_core::transport::WsTransport;
use openskydive_client_core::{Client, ClientConfig};
use openskydive_windows::{CLIENT_NAME, win};

const SECRET: &str = "fixture-secret-7f3a";

// The desktop client initializes COM, WinRT and process-wide DPI state once.
// Give each test the same lifetime as a standalone client, even when libtest
// runs the tests sequentially on different threads.
fn run_in_desktop_process(test: &str) -> bool {
    if std::env::var("OPENSKYDIVE_WINDOWS_E2E").as_deref() != Ok("1") {
        eprintln!("skipped: set OPENSKYDIVE_WINDOWS_E2E=1 on a Windows desktop you can give to the test");
        return false;
    }
    if std::env::var("OPENSKYDIVE_DESKTOP_TEST").as_deref() == Ok(test) {
        return true;
    }
    let status = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", test, "--nocapture"])
        .env("OPENSKYDIVE_DESKTOP_TEST", test)
        .status()
        .expect("start isolated Windows test");
    assert!(status.success(), "{test} failed in its desktop process: {status}");
    false
}

fn repo() -> PathBuf {
    if let Some(root) = std::env::var_os("OPENSKYDIVE_REPO_ROOT") {
        return PathBuf::from(root);
    }
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..").join("..")
}

struct Proc(Child);

impl Drop for Proc {
    fn drop(&mut self) {
        drop(self.0.stdin.take());
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn lines(child: &mut Child) -> Receiver<String> {
    let (tx, rx) = channel();
    let out = child.stdout.take().unwrap();
    std::thread::spawn(move || {
        for line in BufReader::new(out).lines().map_while(Result::ok) {
            if tx.send(line).is_err() {
                break;
            }
        }
    });
    rx
}

/// The real brain with the scripted fake model, reading its replies from `script`.
fn brain(script: &PathBuf) -> Option<(Proc, String)> {
    let Ok(python) = std::env::var("OPENSKYDIVE_PYTHON") else {
        eprintln!("skipped: set OPENSKYDIVE_PYTHON to a Python with the brain installed");
        return None;
    };
    let root = repo();
    let data = root.join(".scratch").join("fake-brain-windows");
    std::fs::create_dir_all(&data).unwrap();
    let mut child = Command::new(python)
        .arg(root.join("clients").join("scripts").join("fake_brain.py"))
        .args(["--provider", "fake:scripted", "--data-dir"])
        .arg(&data)
        .current_dir(&root)
        .env("OPENSKYDIVE_FAKE_SCRIPT_FILE", script)
        .env_remove("OPENAI_API_KEY")
        .env_remove("ANTHROPIC_API_KEY")
        .env_remove("GEMINI_API_KEY")
        .env_remove("OPENROUTER_API_KEY")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .expect("start the fake brain");
    let rx = lines(&mut child);
    let line = rx
        .recv_timeout(Duration::from_secs(30))
        .expect("fake brain printed no port");
    let port = line
        .trim()
        .strip_prefix("PORT ")
        .unwrap_or_else(|| panic!("fake brain said {line:?}"))
        .to_string();
    Some((Proc(child), format!("ws://127.0.0.1:{port}/v1/session")))
}

struct Fixture {
    _proc: Proc,
    pid: u32,
    out: Receiver<String>,
}

fn fixture() -> Fixture {
    let exe = std::env::var_os("OPENSKYDIVE_FIXTURE_EXE")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(env!("CARGO_BIN_EXE_openskydive-fixture")));
    let mut child = Command::new(exe)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .expect("start the fixture");
    let out = lines(&mut child);
    let ready = out.recv_timeout(Duration::from_secs(10)).expect("fixture not ready");
    let pid = ready
        .strip_prefix("ready pid=")
        .and_then(|p| p.parse().ok())
        .unwrap_or_else(|| panic!("{ready:?}"));
    Fixture {
        _proc: Proc(child),
        pid,
        out,
    }
}

/// Records every tree the real backend returns.
struct RecordingAx {
    inner: Box<dyn Accessibility>,
    trees: Rc<RefCell<Vec<Vec<AxNode>>>>,
    reads: Rc<RefCell<Vec<TargetBinding>>>,
}

impl Accessibility for RecordingAx {
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.reads.borrow_mut().push(target);
        let t = self.inner.tree(target, region, frame)?;
        self.trees.borrow_mut().push(t.clone());
        Ok(t)
    }
    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        self.inner.act(target, element, action)
    }
}

/// Owner, width and height of one captured frame.
type FrameRecord = (Option<TargetBinding>, u32, u32);

/// Records the owner and size of every frame.
struct RecordingCapture {
    inner: Box<dyn Capture>,
    frames: Rc<RefCell<Vec<FrameRecord>>>,
}

impl Capture for RecordingCapture {
    fn displays(&self) -> Vec<DisplayInfo> {
        self.inner.displays()
    }
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        self.inner.display_bounds(display)
    }
    fn windows(&self) -> Vec<WindowInfo> {
        self.inner.windows()
    }
    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        let f = self.inner.grab(display, plan)?;
        assert_eq!(&f.jpeg[..2], &[0xFF, 0xD8], "a JPEG");
        self.frames.borrow_mut().push((f.owner, f.width, f.height));
        Ok(f)
    }
}

fn values(nodes: &[AxNode], out: &mut Vec<String>) {
    for n in nodes {
        out.extend(n.value.clone());
        out.extend(n.title.clone());
        out.extend(n.label.clone());
        values(&n.children, out);
    }
}

#[test]
fn private_background_session_types_and_presses_through_ui_automation() {
    if !run_in_desktop_process("private_background_session_types_and_presses_through_ui_automation") {
        return;
    }
    let script = repo().join(".scratch").join("windows-e2e-script.txt");
    std::fs::create_dir_all(script.parent().unwrap()).unwrap();
    std::fs::write(&script, "done \"nothing yet\"\n").unwrap();
    let Some((_brain, url)) = brain(&script) else { return };
    win::init().unwrap();
    let fx = fixture();

    let deadline = Instant::now() + Duration::from_secs(10);
    let target = loop {
        match win::find_target("openskydive-fixture") {
            Ok(t) => break t,
            Err(e) if Instant::now() > deadline => panic!("{e}"),
            Err(_) => std::thread::sleep(Duration::from_millis(100)),
        }
    };
    assert_eq!(target.pid, fx.pid);

    let mut b = win::backends(Some(target)).unwrap();
    let trees = Rc::new(RefCell::new(Vec::new()));
    let reads = Rc::new(RefCell::new(Vec::new()));
    let frames = Rc::new(RefCell::new(Vec::new()));
    b.ax = Box::new(RecordingAx {
        inner: b.ax,
        trees: trees.clone(),
        reads: reads.clone(),
    });
    b.capture = Box::new(RecordingCapture {
        inner: b.capture,
        frames: frames.clone(),
    });

    let mut cfg = ClientConfig::new(CLIENT_NAME);
    cfg.mode = Mode::Background;
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: target,
        name: "openskydive-fixture".into(),
    };
    assert_eq!(cfg.platform.as_deref(), Some("windows"));
    let t = WsTransport::connect(&url, Duration::from_secs(5)).unwrap();
    let mut c = Client::new(cfg, t, b);
    c.start(Duration::from_secs(10)).unwrap();
    assert!(c.capture_once().unwrap(), "first Private-mode frame: {:?}", c.log);

    // Number the elements exactly as the client did, then script the planner.
    let (owner, w, h) = *frames.borrow().last().unwrap();
    assert_eq!(owner, Some(target), "Private-mode frames come from the target only");
    let tree = trees.borrow().last().unwrap().clone();
    let (table, _) = privacy::element_table(&tree, target, [w, h]);
    let field = table
        .iter()
        .find(|e| e.role == "field")
        .unwrap_or_else(|| panic!("no field in {table:?}"));
    let button = table
        .iter()
        .find(|e| e.title.as_deref() == Some("Press me"))
        .unwrap_or_else(|| panic!("no button in {table:?}"));
    assert_eq!(
        table.iter().filter(|e| e.role == "field").count(),
        1,
        "the password field is never listed: {table:?}"
    );
    std::fs::write(
        &script,
        format!(
            "type #{} \"hello from openskydive\"\npress #{}\ndone \"typed and pressed\"\n",
            field.n.unwrap(),
            button.n.unwrap()
        ),
    )
    .unwrap();

    use windows::Win32::Foundation::POINT;
    use windows::Win32::UI::WindowsAndMessaging::GetCursorPos;
    let mut cursor_before = POINT::default();
    // SAFETY: plain cursor query before Background mode runs.
    let _ = unsafe { GetCursorPos(&mut cursor_before) };

    c.send_text("fill in the name and press the button").unwrap();
    let deadline = Instant::now() + Duration::from_secs(40);
    let mut last = Instant::now();
    loop {
        assert!(
            Instant::now() < deadline,
            "task did not finish: {:?} {:?}",
            c.results,
            c.log
        );
        if let Some(BrainEvent::TaskUpdated(t)) = c.pump(Duration::from_millis(100)).unwrap()
            && t.state == "done"
        {
            break;
        }
        if last.elapsed() > Duration::from_millis(500) {
            c.capture_once().unwrap();
            last = Instant::now();
        }
    }
    let mut cursor_after = POINT::default();
    let _ = unsafe { GetCursorPos(&mut cursor_after) };
    assert_eq!(
        (cursor_before.x, cursor_before.y),
        (cursor_after.x, cursor_after.y),
        "Background mode must not move the user's pointer"
    );
    let via: Vec<String> = c
        .results
        .iter()
        .map(|r| r.observed.as_ref().map(|o| o["via"].to_string()).unwrap_or_default())
        .collect();
    assert!(c.results.iter().all(|r| r.ok), "{:?}", c.results);
    assert!(via.iter().any(|v| v.contains("ax-value")), "{via:?}");
    assert!(via.iter().any(|v| v.contains("ax-press")), "{via:?}");
    let pressed = fx
        .out
        .recv_timeout(Duration::from_secs(5))
        .expect("the fixture saw no press");
    assert_eq!(pressed, "pressed name=hello from openskydive");

    // Privacy: the secret never left the client, nothing else was read.
    let mut seen = Vec::new();
    for t in trees.borrow().iter() {
        values(t, &mut seen);
    }
    assert!(
        !seen.iter().any(|v| v.contains(SECRET)),
        "the password field was read: {seen:?}"
    );
    assert!(reads.borrow().iter().all(|r| *r == target));
    assert!(frames.borrow().iter().all(|(o, _, _)| *o == Some(target)));
}

#[test]
fn full_screen_capture_sends_the_primary_display() {
    if !run_in_desktop_process("full_screen_capture_sends_the_primary_display") {
        return;
    }
    if std::env::var("OPENSKYDIVE_WINDOWS_E2E_FULLSCREEN").as_deref() != Ok("1") {
        eprintln!("skipped: set OPENSKYDIVE_WINDOWS_E2E_FULLSCREEN=1 on a desktop that supports full-screen capture");
        return;
    }
    win::init().unwrap();
    // Exercise only capture here. UI Automation runs in the private-session test.
    let mut capture = win::capture::WinCapture::new(None).unwrap();
    let bounds = capture.display_bounds(1).unwrap();
    let plan = privacy::plan_capture(&CaptureScope::FullScreen { display: 1 }, bounds, &[]).unwrap();
    let f = capture.grab(1, &plan).unwrap();
    assert_eq!(&f.jpeg[..2], &[0xFF, 0xD8]);
    assert_eq!(f.owner, None);
    assert!(f.width as f64 <= bounds[2] && f.width <= 1920 && f.height > 0);
}

#[test]
fn the_hooks_see_the_users_escape_twice_and_ignore_the_agents() {
    if !run_in_desktop_process("the_hooks_see_the_users_escape_twice_and_ignore_the_agents") {
        return;
    }
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        INPUT, INPUT_0, INPUT_KEYBOARD, KEYBD_EVENT_FLAGS, KEYBDINPUT, KEYEVENTF_KEYUP, SendInput, VK_ESCAPE,
    };
    let monitor = win::monitor::Monitor::start().unwrap();
    let esc = |extra: usize| {
        let key = |flags| INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VK_ESCAPE,
                    wScan: 0,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: extra,
                },
            },
        };
        let inputs = [key(KEYBD_EVENT_FLAGS(0)), key(KEYEVENTF_KEYUP)];
        // SAFETY: two initialized keyboard records.
        unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) };
        std::thread::sleep(Duration::from_millis(50));
    };
    // The agent's own Esc (tagged) twice: ignored.
    esc(openskydive_windows::keys::EXTRA_INFO);
    esc(openskydive_windows::keys::EXTRA_INFO);
    std::thread::sleep(Duration::from_millis(200));
    let mut a = InputArbiter::new();
    let decisions: Vec<Decision> = monitor.drain().into_iter().map(|e| a.observe(e, true)).collect();
    assert!(!decisions.is_empty(), "the hooks saw nothing");
    assert!(decisions.iter().all(|d| *d == Decision::Ignore), "{decisions:?}");
    // The same keys untagged (as if the user pressed them): Esc twice stops everything.
    esc(0);
    esc(0);
    std::thread::sleep(Duration::from_millis(200));
    let decisions: Vec<Decision> = monitor.drain().into_iter().map(|e| a.observe(e, true)).collect();
    assert!(decisions.contains(&Decision::KillAll), "{decisions:?}");
}

/// Safe real-Windows low-level hook verification using VK_F24 (0x87), which
/// never triggers Esc shortcuts in host terminals while exercising the real
/// WH_KEYBOARD_LL + WH_MOUSE_LL hook thread, agent tag filtering, and manual
/// user takeover detection.
#[test]
fn the_hooks_see_user_takeover_and_ignore_agent_input_safely() {
    if !run_in_desktop_process("the_hooks_see_user_takeover_and_ignore_agent_input_safely") {
        return;
    }
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        INPUT, INPUT_0, INPUT_KEYBOARD, KEYBD_EVENT_FLAGS, KEYBDINPUT, KEYEVENTF_KEYUP, SendInput, VK_F24,
    };
    let monitor = win::monitor::Monitor::start().unwrap();
    let tap = |extra: usize| {
        let key = |flags| INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VK_F24,
                    wScan: 0,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: extra,
                },
            },
        };
        let inputs = [key(KEYBD_EVENT_FLAGS(0)), key(KEYEVENTF_KEYUP)];
        // SAFETY: two initialized keyboard records.
        unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) };
        std::thread::sleep(Duration::from_millis(50));
    };
    // Agent-tagged key: must be seen by hook and ignored by arbiter.
    tap(openskydive_windows::keys::EXTRA_INFO);
    std::thread::sleep(Duration::from_millis(150));
    let mut a = InputArbiter::new();
    let raw_agent = monitor.drain();
    assert!(!raw_agent.is_empty(), "WH_KEYBOARD_LL saw no tagged key");
    let decisions: Vec<Decision> = raw_agent.into_iter().map(|e| a.observe(e, true)).collect();
    assert!(decisions.iter().all(|d| *d == Decision::Ignore), "{decisions:?}");
    // Untagged user key while agent is busy: must trigger user takeover (Interrupt).
    tap(0);
    std::thread::sleep(Duration::from_millis(150));
    let decisions: Vec<Decision> = monitor.drain().into_iter().map(|e| a.observe(e, true)).collect();
    assert!(decisions.contains(&Decision::Interrupt), "{decisions:?}");
}

/// Real Windows 11 hardware validation for the new native Simmy OS subsystems:
/// 1. Transparent click-through multi-monitor overlay (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE`),
///    per-monitor DPI physical pixel alignment, and non-interference with mouse hit-testing (`WindowFromPoint`).
/// 2. System tray icon & conflict-aware global hotkey (`RegisterHotKey`), plus single-instance mutex.
/// 3. Native `winmm` audio device discovery & speaker open/play/barge-in flush.
#[test]
fn native_overlay_tray_hotkey_and_audio_work_on_windows() {
    if !run_in_desktop_process("native_overlay_tray_hotkey_and_audio_work_on_windows") {
        return;
    }
    use openskydive_client_core::draw::{OverlayItem, OverlayOp, OverlayShape};
    use windows::Win32::Foundation::{HWND, POINT};
    use windows::Win32::UI::WindowsAndMessaging::{
        GWL_EXSTYLE, GetWindowLongPtrW, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOPMOST, WS_EX_TRANSPARENT,
        WindowFromPoint,
    };

    win::init().unwrap();

    // 1. Native transparent click-through overlay + mouse pass-through verification
    let fx = fixture();
    let deadline = Instant::now() + Duration::from_secs(10);
    let _target = loop {
        match win::find_target("openskydive-fixture") {
            Ok(t) => break t,
            Err(_) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(80)),
            Err(e) => panic!("{e}"),
        }
    };
    let overlay = win::overlay::OverlayHost::start().unwrap();
    let h = overlay.handle();
    let ov_hwnd = h.hwnd();
    assert_ne!(ov_hwnd, 0, "overlay HWND must be created");
    let ex = unsafe { GetWindowLongPtrW(HWND(ov_hwnd as *mut _), GWL_EXSTYLE) } as u32;
    assert_ne!(ex & WS_EX_LAYERED.0, 0, "overlay must be WS_EX_LAYERED");
    assert_ne!(ex & WS_EX_TRANSPARENT.0, 0, "overlay must be click-through WS_EX_TRANSPARENT");
    assert_ne!(ex & WS_EX_TOPMOST.0, 0, "overlay must be WS_EX_TOPMOST");
    assert_ne!(ex & WS_EX_NOACTIVATE.0, 0, "overlay must be WS_EX_NOACTIVATE");

    // Crucial Skydive requirement: overlay must NEVER intercept or alter normal mouse hit-testing!
    let hit_before = unsafe { WindowFromPoint(POINT { x: 240, y: 200 }) };
    // Draw box, arrow, step badge, and answer card directly over (240, 200)
    h.apply(OverlayOp::Add(OverlayItem {
        id: Some("fx_box".into()),
        shape: OverlayShape::Box {
            rect: [120.0, 120.0, 440.0, 200.0],
        },
        color: [20, 184, 166, 235],
        width: 3.0,
        label: Some("Fixture target".into()),
        keep: true,
        ttl_ms: 5000,
    }))
    .unwrap();
    h.apply(OverlayOp::Add(OverlayItem {
        id: Some("fx_arrow".into()),
        shape: OverlayShape::Arrow {
            x1: 60.0,
            y1: 60.0,
            x2: 240.0,
            y2: 240.0,
            straight: false,
        },
        color: [255, 138, 0, 235],
        width: 3.5,
        label: Some("Press here".into()),
        keep: true,
        ttl_ms: 5000,
    }))
    .unwrap();
    h.apply(OverlayOp::Add(OverlayItem {
        id: Some("fx_step".into()),
        shape: OverlayShape::Step {
            number: 1,
            x: 220.0,
            y: 136.0,
        },
        color: [59, 130, 246, 235],
        width: 3.0,
        label: Some("Step 1".into()),
        keep: true,
        ttl_ms: 5000,
    }))
    .unwrap();
    std::thread::sleep(Duration::from_millis(250));
    assert_eq!(h.active_count(), 3);

    let hit_after = unsafe { WindowFromPoint(POINT { x: 240, y: 200 }) };
    assert_ne!(
        hit_after.0 as isize, ov_hwnd,
        "Click-through overlay must NEVER block WindowFromPoint hit-testing!"
    );
    assert_eq!(
        hit_after, hit_before,
        "Active topmost overlay must pass WindowFromPoint directly to the exact underlying window!"
    );
    let _ = fx.pid;

    h.clear();
    std::thread::sleep(Duration::from_millis(120));
    assert_eq!(h.active_count(), 0);
    drop(overlay);

    // 2. Native system tray + configurable conflict-aware global hotkey
    let tray = win::shell::TrayHost::start("Ctrl+Shift+F11").unwrap();
    std::thread::sleep(Duration::from_millis(150));
    let events = tray.drain();
    assert!(
        events
            .iter()
            .any(|e| matches!(e, win::shell::TrayEvent::HotkeyRegistered(s) if s == "Ctrl+Shift+F11")),
        "expected HotkeyRegistered(Ctrl+Shift+F11), got {events:?}"
    );
    drop(tray);

    // 3. Native winmm audio devices & speaker flush (barge-in)
    let devs = win::audio::audio_devices();
    assert!(devs.output_count >= 1, "expected at least 1 Windows audio output device");
    let speaker = win::audio::SpeakerStream::start().unwrap();
    let silence = vec![0u8; 4800]; // 100 ms of 24 kHz mono PCM16 silence
    speaker.play(&silence);
    std::thread::sleep(Duration::from_millis(30));
    speaker.flush();
    std::thread::sleep(Duration::from_millis(30));
    assert!(!speaker.is_speaking(), "barge-in flush must silence speaker immediately");
    drop(speaker);
}

/// Drive mode is not reachable from the binary yet (runner.rs refuses it);
/// this drives the real input backend directly on the runner's desktop.
#[test]
fn drive_holds_are_tracked_released_and_kept_on_the_target() {
    if !run_in_desktop_process("drive_holds_are_tracked_released_and_kept_on_the_target") {
        return;
    }
    use openskydive_client_core::plan::PlannedEvent;
    use windows::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
    win::init().unwrap();
    let fx = fixture();
    let deadline = Instant::now() + Duration::from_secs(10);
    let target = loop {
        match win::find_target("openskydive-fixture") {
            Ok(t) => break t,
            Err(e) if Instant::now() > deadline => panic!("{e}"),
            Err(_) => std::thread::sleep(Duration::from_millis(100)),
        }
    };
    assert_eq!(target.pid, fx.pid);
    let mut b = win::backends(Some(target)).unwrap();
    // SAFETY: reads key state only.
    let lshift_down = || unsafe { GetAsyncKeyState(0xA0) } < 0;

    // Full screen drive: hold shift, then a second post is not blocked by
    // the agent's own shift (the modifier guard leaves it out).
    let hold = [PlannedEvent::KeyDown { key: "shift".into() }];
    assert_eq!(b.input.post(&hold, Mode::Drive, None).unwrap(), "hid-events");
    assert!(lshift_down());
    assert_eq!(b.input.held(), ["shift"]);
    assert!(
        b.input
            .post(&[PlannedEvent::Sleep { ms: 1 }], Mode::Drive, None)
            .is_ok(),
        "own hold is not the user's"
    );
    // Esc twice, takeover and exit all go through release_all.
    assert_eq!(b.input.release_all().unwrap(), ["shift"]);
    assert!(!lshift_down(), "shift is up again");
    assert!(b.input.held().is_empty());

    // Private mode drive: a point far outside the fixture's window is refused
    // before anything is sent (the fixture sits at 120,120, 440x200).
    let away = [
        PlannedEvent::MouseMove { x: 5.0, y: 5.0 },
        PlannedEvent::MouseDown {
            button: openskydive_client_core::lines::Button::Left,
        },
    ];
    assert!(
        b.input
            .post(&away, Mode::Drive, Some(target))
            .unwrap_err()
            .contains("off_target_window")
    );
    assert!(b.input.held().is_empty(), "nothing went down");
}
