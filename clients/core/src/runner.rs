//! The command line both client binaries share.
//!
//! ```text
//! openskydive-windows --fake [--brain ws://127.0.0.1:8765/v1/session] [--text "..."]
//!                  [--mode dry-run|background|drive] [--private NAME] [--seconds N]
//! ```
//!
//! Dry-run is the default. `--fake` uses the fake backends (fixture frame,
//! scripted accessibility tree, input recorder): nothing on this machine is
//! captured or touched. Without `--fake` the OS backends are used once they
//! exist. A headless client denies every confirmation.

use std::io::{BufRead, Write};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

use serde_json::json;

use crate::backend::Backends;
use crate::fakes;
use crate::privacy::{CaptureScope, TargetBinding};
use crate::protocol::{BrainEvent, ConfirmReply, ConfirmRequest, DEFAULT_BRAIN_URL, Mode};
use crate::session::{Client, ClientConfig, UserMonitor};
use crate::transport::WsTransport;

pub const IPC_CONFIRM_PREFIX: &str = "__SIMMY_CONFIRM__ ";
pub const IPC_CONFIRM_REPLY_PREFIX: &str = "__SIMMY_CONFIRM_REPLY__ ";

#[derive(Debug, Clone, PartialEq)]
pub struct Args {
    pub brain: String,
    pub text: Option<String>,
    pub mode: Mode,
    pub private: Option<String>,
    pub fake: bool,
    pub seconds: u64,
    pub drive_consent: bool,
    pub interactive_ipc: bool,
}

pub fn parse_args(args: &[String]) -> Result<Args, String> {
    let mut a = Args {
        brain: DEFAULT_BRAIN_URL.into(),
        text: None,
        mode: Mode::DryRun,
        private: None,
        fake: false,
        seconds: 30,
        drive_consent: false,
        interactive_ipc: false,
    };
    let mut it = args.iter();
    while let Some(flag) = it.next() {
        let mut value = || it.next().cloned().ok_or(format!("{flag} needs a value"));
        match flag.as_str() {
            "--brain" => a.brain = value()?,
            "--text" => a.text = Some(value()?),
            "--mode" => a.mode = Mode::parse(&value()?).ok_or("mode is dry-run, background, guide or drive")?,
            "--private" => a.private = Some(value()?),
            "--seconds" => a.seconds = value()?.parse().map_err(|_| "seconds must be a number")?,
            "--fake" => a.fake = true,
            "--drive-consent" => a.drive_consent = true,
            "--interactive-ipc" => a.interactive_ipc = true,
            "--help" | "-h" => return Err(USAGE.into()),
            other => return Err(format!("unknown argument {other}\n{USAGE}")),
        }
    }
    if a.mode == Mode::Drive && !a.drive_consent {
        return Err(
            "drive mode needs explicit user consent from the desktop consent UI (--drive-consent is required)".into(),
        );
    }
    Ok(a)
}

pub const USAGE: &str = "usage: [--fake] [--brain URL] [--text TEXT] [--mode dry-run|background|guide|drive] [--drive-consent] [--interactive-ipc] [--private NAME] [--seconds N]";

/// The fake app instance `--private` binds to in fake runs.
pub const FAKE_TARGET: TargetBinding = TargetBinding {
    pid: 4242,
    start_time: 1,
};

pub fn main(client_name: &str, real: fn() -> Result<Backends, String>) -> i32 {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let a = match parse_args(&args) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    let backends = if a.fake {
        fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0
    } else {
        match real() {
            Ok(b) => b,
            Err(e) => {
                eprintln!("{e}");
                return 2;
            }
        }
    };
    match run(client_name, &a, backends) {
        Ok(lines) => {
            for l in lines {
                println!("{l}");
            }
            0
        }
        Err(e) => {
            eprintln!("error: {e}");
            1
        }
    }
}

/// What an OS binary adds to [`run`]: the real Private-mode target and the
/// user-input monitor (low-level hooks on Windows).
pub struct RunHooks {
    /// The app instance `--private NAME` binds to.
    pub target: TargetBinding,
    /// User input from the OS monitor. The session owns it and polls it
    /// between brain messages and before every command (Esc twice stops
    /// everything, other input takes over).
    pub user_events: UserMonitor,
}

/// Connect, send one request, answer the brain until the task ends or time is up.
pub fn run(client_name: &str, a: &Args, backends: Backends) -> Result<Vec<String>, String> {
    run_with(
        client_name,
        a,
        backends,
        RunHooks {
            target: FAKE_TARGET,
            user_events: Box::new(Vec::new),
        },
    )
}

/// [`run`] with a real target and a user-input monitor.
pub fn run_with(client_name: &str, a: &Args, backends: Backends, hooks: RunHooks) -> Result<Vec<String>, String> {
    run_with_memory(client_name, a, backends, hooks, None)
}

/// Parse one interactive confirmation reply line from stdin.
pub fn parse_ipc_confirm_reply(line: &str) -> Option<ConfirmReply> {
    let payload = line.trim().strip_prefix(IPC_CONFIRM_REPLY_PREFIX)?;
    serde_json::from_str(payload).ok()
}

/// Format one confirmation request line for the desktop UI.
pub fn format_ipc_confirm_request(req: &ConfirmRequest) -> String {
    format!(
        "{IPC_CONFIRM_PREFIX}{}",
        json!({
            "confirm_id": req.confirm_id,
            "summary": req.summary,
            "countdown_s": req.countdown_s,
        })
    )
}

fn spawn_stdin_lines() -> mpsc::Receiver<String> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let stdin = std::io::stdin();
        for line in stdin.lock().lines().map_while(Result::ok) {
            if tx.send(line).is_err() {
                break;
            }
        }
    });
    rx
}

/// [`run_with`] with an optional note for its Private-mode target app.
pub fn run_with_memory(
    client_name: &str,
    a: &Args,
    backends: Backends,
    hooks: RunHooks,
    app_note: Option<&str>,
) -> Result<Vec<String>, String> {
    let mut cfg = ClientConfig::new(client_name);
    cfg.mode = a.mode;
    cfg.drive_consent = a.mode == Mode::Drive && a.drive_consent;
    if let Some(name) = &a.private {
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: hooks.target,
            name: name.clone(),
        };
    }
    let t = WsTransport::connect(&a.brain, Duration::from_secs(5))?;
    let mut c = Client::new(cfg, t, backends);
    c.set_user_monitor(hooks.user_events);
    if a.interactive_ipc {
        c.set_observer(Box::new(|line| {
            println!("{line}");
            let _ = std::io::stdout().flush();
        }));
        let stdin_rx = spawn_stdin_lines();
        c.set_confirm_handler(Box::new(move |req: &ConfirmRequest| {
            println!("{}", format_ipc_confirm_request(req));
            let _ = std::io::stdout().flush();
            let timeout = Duration::from_secs_f64(req.countdown_s.clamp(1.0, 120.0));
            let deadline = Instant::now() + timeout;
            while Instant::now() < deadline {
                let remaining = deadline.saturating_duration_since(Instant::now());
                match stdin_rx.recv_timeout(remaining.min(Duration::from_millis(200))) {
                    Ok(line) => {
                        if let Some(reply) = parse_ipc_confirm_reply(&line)
                            && reply.confirm_id == req.confirm_id
                        {
                            return reply.approved;
                        }
                    }
                    Err(mpsc::RecvTimeoutError::Timeout) => continue,
                    Err(mpsc::RecvTimeoutError::Disconnected) => return false,
                }
            }
            false
        }));
    }
    let created = c.start(Duration::from_secs(5))?;
    let mut out = Vec::new();
    let header = format!(
        "session {} with {} (provider={} decider={})",
        created.session,
        created.brain,
        created.provider.as_deref().unwrap_or("unknown"),
        created.decider.as_deref().unwrap_or("unknown"),
    );
    if a.interactive_ipc {
        println!("{header}");
        let _ = std::io::stdout().flush();
    } else {
        out.push(header);
    }
    if let (Some(app), Some(note)) = (&a.private, app_note) {
        c.set_memory(&format!("App-only note for {app}: {note}"))?;
        let line = format!("app-only note active for {app}");
        if a.interactive_ipc {
            println!("{line}");
            let _ = std::io::stdout().flush();
        } else {
            out.push(line);
        }
    }
    c.capture_once()?;
    if let Some(text) = &a.text {
        c.send_text(text)?;
    }
    let deadline = Instant::now() + Duration::from_secs(a.seconds);
    let mut last_frame = Instant::now();
    let mut ended = a.text.is_none();
    while Instant::now() < deadline && !ended {
        c.poll_user()?;
        if c.stopped() {
            break;
        }
        if let Some(BrainEvent::TaskUpdated(t)) = c.pump(Duration::from_millis(120))?
            && matches!(t.state.as_str(), "done" | "stopped")
        {
            ended = true;
        }
        if c.stopped() {
            break; // Esc twice while a batch ran
        }
        if last_frame.elapsed() >= Duration::from_millis(1500) {
            c.capture_once()?;
            last_frame = Instant::now();
        }
    }
    // Exit: let go of anything the agent still holds (the Drop does it too,
    // for error paths; this one reports what was released).
    let released = c.release_input();
    if !a.interactive_ipc {
        for r in &c.results {
            out.push(format!(
                "{} ok={} {}",
                r.cmd_id,
                r.ok,
                r.error.clone().unwrap_or_default()
            ));
        }
        out.extend(c.said.iter().map(|s| format!("say: {s}")));
    }
    if c.stopped() {
        out.push("stopped: Esc pressed twice".into());
    } else if !ended {
        out.push("timed out before the task ended".into());
    }
    if !released.is_empty() {
        out.push(format!("released: {}", released.join(", ")));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn dry_run_is_the_default_and_drive_is_refused() {
        let a = parse_args(&s(&["--fake", "--text", "hi"])).unwrap();
        assert_eq!(
            (a.mode, a.fake, a.brain.as_str()),
            (Mode::DryRun, true, DEFAULT_BRAIN_URL)
        );
        assert!(parse_args(&s(&["--mode", "drive"])).is_err());
        assert!(parse_args(&s(&["--mode"])).is_err());
        assert!(parse_args(&s(&["--bogus"])).is_err());
        assert_eq!(
            parse_args(&s(&["--mode", "background", "--private", "FixtureApp"]))
                .unwrap()
                .private
                .as_deref(),
            Some("FixtureApp")
        );
        let drive = parse_args(&s(&["--mode", "drive", "--drive-consent", "--interactive-ipc"])).unwrap();
        assert_eq!(drive.mode, Mode::Drive);
        assert!(drive.drive_consent);
        assert!(drive.interactive_ipc);
    }

    #[test]
    fn ipc_confirm_round_trip() {
        let req = ConfirmRequest {
            confirm_id: "c_42".into(),
            cmd_id: Some("cmd_1".into()),
            summary: "press button \"Send\"".into(),
            countdown_s: 60.0,
        };
        let line = format_ipc_confirm_request(&req);
        assert!(line.starts_with(IPC_CONFIRM_PREFIX));
        assert!(line.contains("\"c_42\""));
        let reply =
            parse_ipc_confirm_reply(r#"__SIMMY_CONFIRM_REPLY__ {"confirm_id":"c_42","approved":true}"#).unwrap();
        assert_eq!(reply.confirm_id, "c_42");
        assert!(reply.approved);
        assert!(parse_ipc_confirm_reply("unrelated line").is_none());
    }
}
