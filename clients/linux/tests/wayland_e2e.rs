//! Interactive GNOME Wayland runtime checks. Run only from
//! `clients/linux/scripts/wayland-smoke.sh`; the user must approve the portal
//! dialogs and, in the Private-mode test, press the confirmed stop shortcut.

#![cfg(all(target_os = "linux", feature = "pipewire"))]

use std::path::PathBuf;
use std::thread;
use std::time::{Duration, Instant};

use openskydive_client_core::backend::{Accessibility, AxAction, Capture, Input};
use openskydive_client_core::plan::PlannedEvent;
use openskydive_client_core::privacy::{CaptureScope, element_table, plan_capture};
use openskydive_client_core::protocol::Mode;
use openskydive_linux::real_backends;
use serde_json::Value;

const FIXTURE: &str = "openskydive-wayland-fixture";

fn enabled() -> bool {
    if std::env::var("OPENSKYDIVE_WAYLAND_E2E").as_deref() == Ok("1") {
        return true;
    }
    eprintln!("skipped: run clients/linux/scripts/wayland-smoke.sh in a GNOME Wayland session");
    false
}

fn require_gnome_wayland() {
    assert_eq!(
        std::env::var("XDG_SESSION_TYPE").as_deref(),
        Ok("wayland"),
        "this runtime test must use a real Wayland login session"
    );
    assert!(
        std::env::var_os("WAYLAND_DISPLAY").is_some(),
        "WAYLAND_DISPLAY is missing"
    );
    let desktop = std::env::var("XDG_CURRENT_DESKTOP").unwrap_or_default();
    assert!(
        desktop.to_ascii_uppercase().contains("GNOME"),
        "expected GNOME, got {desktop:?}"
    );
}

fn fixture_status() -> Value {
    let path = std::env::var_os("OPENSKYDIVE_WAYLAND_FIXTURE_STATUS")
        .map(PathBuf::from)
        .expect("OPENSKYDIVE_WAYLAND_FIXTURE_STATUS is not set");
    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline {
        if let Ok(text) = std::fs::read_to_string(&path)
            && let Ok(status) = serde_json::from_str(&text)
        {
            return status;
        }
        thread::sleep(Duration::from_millis(50));
    }
    panic!("the GTK fixture did not write its ready file: {}", path.display());
}

fn wait_display_bounds(real: &mut openskydive_linux::Real) -> [f64; 4] {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        if let Some(bounds) = real.backends.capture.display_bounds(1) {
            return bounds;
        }
        assert!(Instant::now() < deadline, "PipeWire did not deliver the first frame");
        thread::sleep(Duration::from_millis(50));
    }
}

fn private_plan(
    real: &mut openskydive_linux::Real,
) -> (
    openskydive_client_core::privacy::CapturePlan,
    openskydive_client_core::privacy::TargetBinding,
) {
    let target = real.target.expect("Private mode resolved the GTK fixture process");
    let bounds = wait_display_bounds(real);
    let scope = CaptureScope::Private {
        display: 1,
        binding: target,
        name: FIXTURE.into(),
    };
    let plan = plan_capture(&scope, bounds, &real.backends.capture.windows()).expect("fixture window is visible");
    (plan, target)
}

#[test]
fn gnome_wayland_full_screen_portal_returns_a_jpeg() {
    if !enabled() {
        return;
    }
    require_gnome_wayland();
    let mut real = real_backends(Mode::Background, None).unwrap_or_else(|err| panic!("Wayland portal setup: {err}"));
    assert!(
        real.monitor.is_some(),
        "GlobalShortcuts portal must bind an acting-mode stop shortcut"
    );
    let bounds = wait_display_bounds(&mut real);
    let scope = CaptureScope::FullScreen { display: 1 };
    let plan = plan_capture(&scope, bounds, &real.backends.capture.windows()).unwrap();
    let frame = real.backends.capture.grab(1, &plan).expect("ScreenCast/PipeWire frame");
    assert_eq!(&frame.jpeg[..2], &[0xff, 0xd8], "portal capture returns JPEG");
    assert!(frame.width > 0 && frame.height > 0, "capture dimensions are non-zero");
    assert_eq!(frame.owner, None, "full-screen capture is not labeled as a private app");
    eprintln!("full-screen portal frame: {}x{}", frame.width, frame.height);
}

#[test]
fn gnome_wayland_private_window_background_action_and_stop_shortcut_work() {
    if !enabled() {
        return;
    }
    require_gnome_wayland();
    let status_path = std::env::var_os("OPENSKYDIVE_WAYLAND_FIXTURE_STATUS")
        .map(PathBuf::from)
        .expect("OPENSKYDIVE_WAYLAND_FIXTURE_STATUS is not set");
    let initial = fixture_status();
    let expected_pid = initial["pid"].as_u64().expect("fixture pid");

    let mut real = real_backends(Mode::Background, Some(FIXTURE))
        .unwrap_or_else(|err| panic!("Private-mode portal/AT-SPI setup: {err}"));
    assert!(
        real.monitor.is_some(),
        "GlobalShortcuts portal must bind an acting-mode stop shortcut"
    );
    let (plan, target) = private_plan(&mut real);
    assert_eq!(target.pid as u64, expected_pid, "Private mode bound the GTK fixture");
    let frame = real
        .backends
        .capture
        .grab(1, &plan)
        .expect("window-source ScreenCast/PipeWire frame");
    assert_eq!(
        frame.owner,
        Some(target),
        "Private frame is bound to the selected fixture"
    );
    assert_eq!(&frame.jpeg[..2], &[0xff, 0xd8], "private capture returns JPEG");

    let size = [frame.width, frame.height];
    let tree = real
        .backends
        .ax
        .tree(target, plan.region, size)
        .expect("AT-SPI tree for the fixture only");
    let (elements, _) = element_table(&tree, target, size);
    let serialized = serde_json::to_string(&tree).unwrap();
    assert!(
        !serialized.contains("hunter2-not-for-the-model"),
        "fixture password value was never read"
    );
    assert!(
        elements.iter().any(|e| e.title.as_deref() == Some("Name")),
        "name field is exposed"
    );
    assert!(
        elements.iter().any(|e| e.title.as_deref() == Some("Press me")),
        "button is exposed"
    );
    assert!(
        !elements.iter().any(|e| e.title.as_deref() == Some("Password")),
        "password control is hidden"
    );
    let button = elements
        .iter()
        .find(|e| e.title.as_deref() == Some("Press me"))
        .unwrap();
    assert_eq!(real.backends.ax.act(target, button, &AxAction::Press), Ok("ax-press"));

    let deadline = Instant::now() + Duration::from_secs(5);
    while Instant::now() < deadline {
        if fixture_status()["pressed"].as_u64() == Some(1) {
            break;
        }
        thread::sleep(Duration::from_millis(50));
    }
    assert_eq!(
        fixture_status()["pressed"].as_u64(),
        Some(1),
        "background action reached the selected fixture"
    );

    let mut monitor = real.monitor.take().expect("bound stop shortcut monitor");
    eprintln!(
        "Private frame: {}x{}. Press the stop shortcut GNOME confirmed once within 30 seconds.",
        frame.width, frame.height
    );
    let deadline = Instant::now() + Duration::from_secs(30);
    let mut stopped = Vec::new();
    while Instant::now() < deadline && stopped.is_empty() {
        stopped = monitor.drain();
        thread::sleep(Duration::from_millis(50));
    }
    assert_eq!(
        stopped.len(),
        2,
        "the compositor's bound stop shortcut reaches the client as a stop"
    );
    eprintln!("confirmed Wayland stop shortcut activation");

    // Keep a final status read so a disappearing fixture fails as a test error,
    // rather than being mistaken for a successful input action.
    assert!(status_path.exists(), "fixture status file remains available");
}

#[test]
fn gnome_wayland_remote_desktop_types_only_after_portal_consent() {
    if !enabled() {
        return;
    }
    require_gnome_wayland();
    let initial = fixture_status();
    assert_eq!(initial["name"].as_str(), Some(""), "fixture field starts empty");
    eprintln!(
        "Approve keyboard, pointer, and screen access in GNOME. After the dialogs close, focus the fixture's Name field; the test will type 'Wayland' through RemoteDesktop."
    );

    let mut real =
        real_backends(Mode::Drive, None).unwrap_or_else(|err| panic!("RemoteDesktop/ScreenCast portal setup: {err}"));
    assert!(
        real.monitor.is_some(),
        "GlobalShortcuts portal must bind a stop shortcut"
    );
    assert_eq!(real.backends.input.name(), "portal-remote-desktop");
    let events = [PlannedEvent::Unicode { text: "Wayland".into() }];
    assert_eq!(real.backends.input.post(&events, Mode::Drive, None), Ok("hid-events"));

    let deadline = Instant::now() + Duration::from_secs(5);
    while Instant::now() < deadline {
        if fixture_status()["name"].as_str() == Some("Wayland") {
            return;
        }
        thread::sleep(Duration::from_millis(50));
    }
    assert_eq!(
        fixture_status()["name"].as_str(),
        Some("Wayland"),
        "RemoteDesktop keyboard input reached the focused fixture after consent"
    );
}
