#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]

use eframe::egui;
use std::io::{BufRead, BufReader};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::thread;
use std::time::Duration;

fn main() {
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([740.0, 700.0])
            .with_min_inner_size([560.0, 540.0]),
        ..Default::default()
    };
    if let Err(error) = eframe::run_native("OpenSkydive", options, Box::new(|_| Ok(Box::new(DesktopApp::new())))) {
        eprintln!("OpenSkydive desktop could not start: {error}");
    }
}

struct DesktopApp {
    task: String,
    target_app: String,
    brain_url: String,
    mode: RunMode,
    confirm_share: bool,
    status: String,
    lines: Vec<String>,
    running: bool,
    connected: bool,
    events_tx: Sender<String>,
    events_rx: Receiver<String>,
    cancel: Option<Arc<AtomicBool>>,
    brain: Option<Child>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum RunMode {
    DryRun,
    Background,
    Guide,
}

impl RunMode {
    fn label(self) -> &'static str {
        match self {
            Self::DryRun => "Dry run",
            Self::Background => "Background · one app",
            Self::Guide => "Guide",
        }
    }

    fn argument(self) -> &'static str {
        match self {
            Self::DryRun => "dry-run",
            Self::Background => "background",
            Self::Guide => "guide",
        }
    }
}

impl DesktopApp {
    fn new() -> Self {
        let (events_tx, events_rx) = mpsc::channel();
        let mut app = Self {
            task: String::new(),
            target_app: String::new(),
            brain_url: "ws://127.0.0.1:8765/v1/session".into(),
            mode: RunMode::DryRun,
            confirm_share: false,
            status: "Checking the local brain…".into(),
            lines: Vec::new(),
            running: false,
            connected: false,
            events_tx,
            events_rx,
            cancel: None,
            brain: None,
        };
        app.ensure_brain();
        app
    }

    fn ensure_brain(&mut self) {
        if brain_is_up(&self.brain_url) {
            self.connected = true;
            self.status = "Brain connected".into();
            return;
        }
        if self.brain_url.trim() != "ws://127.0.0.1:8765/v1/session" {
            self.connected = false;
            self.status = "The configured brain URL is unreachable. Check the URL or start that brain.".into();
            return;
        }
        if self.brain.is_some() {
            self.status = "Starting the bundled brain…".into();
            return;
        }
        match bundled_brain_command() {
            Some((program, args)) => {
                let mut command = Command::new(&program);
                command
                    .args(args)
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null());
                #[cfg(target_os = "windows")]
                command.creation_flags(0x08000000);
                match command.spawn() {
                    Ok(child) => {
                        self.brain = Some(child);
                        self.status = "Starting the bundled brain…".into();
                    }
                    Err(error) => {
                        self.status = format!("Could not start the bundled brain: {error}");
                    }
                }
            }
            None => {
                self.status = source_brain_hint().into();
            }
        }
    }

    fn start_task(&mut self) {
        let task = self.task.trim().to_string();
        if task.is_empty() || self.running {
            return;
        }
        if self.mode == RunMode::Background && self.target_app.trim().is_empty() {
            self.status = "Background mode needs an app name.".into();
            return;
        }
        if !brain_is_up(&self.brain_url) {
            self.connected = false;
            self.ensure_brain();
            self.status = "Waiting for the brain. Try Run again in a moment.".into();
            return;
        }

        let Some(client) = client_executable() else {
            self.status = "The platform client binary is missing beside this app.".into();
            return;
        };
        let mode = self.mode;
        let target = self.target_app.trim().to_string();
        let brain_url = self.brain_url.trim().to_string();
        let tx = self.events_tx.clone();
        let cancel = Arc::new(AtomicBool::new(false));
        self.cancel = Some(cancel.clone());
        self.running = true;
        self.status = "Starting task…".into();
        self.lines.clear();

        thread::spawn(move || {
            let mut command = Command::new(client);
            command
                .arg("--brain")
                .arg(brain_url)
                .arg("--mode")
                .arg(mode.argument())
                .arg("--seconds")
                .arg("300")
                .arg("--text")
                .arg(task)
                .stdout(Stdio::piped())
                .stderr(Stdio::piped());
            if !target.is_empty() {
                command.arg("--private").arg(target);
            }
            #[cfg(target_os = "windows")]
            command.creation_flags(0x08000000);

            let mut child = match command.spawn() {
                Ok(child) => child,
                Err(error) => {
                    let _ = tx.send(format!("Could not start client: {error}"));
                    let _ = tx.send("__RUN_FINISHED__".into());
                    return;
                }
            };
            if let Some(stdout) = child.stdout.take() {
                forward_lines(stdout, tx.clone());
            }
            if let Some(stderr) = child.stderr.take() {
                forward_lines(stderr, tx.clone());
            }

            loop {
                if cancel.load(Ordering::Relaxed) {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = tx.send("Task stopped.".into());
                    break;
                }
                match child.try_wait() {
                    Ok(Some(status)) => {
                        let _ = tx.send(format!("Client exited with {status}."));
                        break;
                    }
                    Ok(None) => thread::sleep(Duration::from_millis(100)),
                    Err(error) => {
                        let _ = tx.send(format!("Could not check task status: {error}"));
                        break;
                    }
                }
            }
            let _ = tx.send("__RUN_FINISHED__".into());
        });
    }

    fn stop_task(&mut self) {
        if let Some(cancel) = &self.cancel {
            cancel.store(true, Ordering::Relaxed);
            self.status = "Stopping task…".into();
        }
    }

    fn poll(&mut self) {
        let brain_exited = self
            .brain
            .as_mut()
            .is_some_and(|brain| matches!(brain.try_wait(), Ok(Some(_))));
        if brain_exited {
            self.brain = None;
        }
        self.connected = brain_is_up(&self.brain_url);
        if self.connected && !self.running {
            self.status = "Brain connected".into();
        } else if !self.connected && !self.running {
            self.status = "Brain not connected".into();
        }
        while let Ok(line) = self.events_rx.try_recv() {
            if line == "__RUN_FINISHED__" {
                self.running = false;
                self.cancel = None;
                self.status = if self.connected {
                    "Brain connected · task finished"
                } else {
                    "Task finished"
                }
                .into();
            } else {
                self.lines.push(line);
                if self.lines.len() > 300 {
                    self.lines.drain(..self.lines.len() - 300);
                }
            }
        }
    }
}

fn forward_lines<R: std::io::Read + Send + 'static>(stream: R, tx: Sender<String>) {
    thread::spawn(move || {
        for line in BufReader::new(stream).lines().map_while(Result::ok) {
            let _ = tx.send(line);
        }
    });
}

impl eframe::App for DesktopApp {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        self.poll();
        egui::CentralPanel::default().show(ctx, |ui| {
            ui.heading("OpenSkydive");
            ui.label("Give your desktop a task. Start in dry run to preview the steps.");
            ui.add_space(12.0);

            ui.horizontal(|ui| {
                ui.label("Status");
                let color = if self.connected { egui::Color32::from_rgb(42, 139, 92) } else { egui::Color32::from_rgb(190, 113, 45) };
                ui.colored_label(color, &self.status);
            });
            ui.horizontal(|ui| {
                ui.label("Brain URL");
                ui.add(egui::TextEdit::singleline(&mut self.brain_url).desired_width(380.0));
                if ui.button("Reconnect").clicked() {
                    self.ensure_brain();
                }
            });
            ui.add_space(8.0);

            ui.label("Task");
            ui.add(egui::TextEdit::multiline(&mut self.task)
                .hint_text("For example: open Notepad and type hello")
                .desired_rows(4)
                .desired_width(f32::INFINITY));

            ui.horizontal(|ui| {
                ui.label("Mode");
                egui::ComboBox::from_id_salt("run-mode")
                    .selected_text(self.mode.label())
                    .show_ui(ui, |ui| {
                        ui.selectable_value(&mut self.mode, RunMode::DryRun, RunMode::DryRun.label());
                        ui.selectable_value(&mut self.mode, RunMode::Background, RunMode::Background.label());
                        ui.selectable_value(&mut self.mode, RunMode::Guide, RunMode::Guide.label());
                    });
            });
            if self.mode == RunMode::Background {
                ui.horizontal(|ui| {
                    ui.label("App name");
                    ui.add(egui::TextEdit::singleline(&mut self.target_app)
                        .hint_text("For example: notepad.exe")
                        .desired_width(300.0));
                });
                ui.label("Background mode shares and operates only this app's windows.");
            } else {
                ui.label("Optional app name limits capture to that app's windows.");
                ui.horizontal(|ui| {
                    ui.label("App name");
                    ui.add(egui::TextEdit::singleline(&mut self.target_app)
                        .hint_text("Leave empty to use the full screen")
                        .desired_width(300.0));
                });
            }

            ui.add_space(10.0);
            ui.horizontal(|ui| {
                let run = ui.add_enabled(!self.running && !self.task.trim().is_empty(), egui::Button::new("Run task"));
                if run.clicked() {
                    if self.mode == RunMode::Background && self.target_app.trim().is_empty() {
                        self.status = "Background mode needs an app name.".into();
                    } else {
                        self.confirm_share = true;
                    }
                }
                if ui.add_enabled(self.running, egui::Button::new("Stop")).clicked() { self.stop_task(); }
            });

            if self.confirm_share {
                let response = egui::Modal::new(egui::Id::new("share-confirmation")).show(ctx, |ui| {
                    ui.heading("Confirm screen sharing");
                    let scope = if self.target_app.trim().is_empty() {
                        "the full screen"
                    } else {
                        "the selected app's windows"
                    };
                    let accessibility = if self.target_app.trim().is_empty() {
                        "No app accessibility tree is requested."
                    } else {
                        "Accessibility text from that app may also be sent."
                    };
                    ui.label(format!("This task sends {scope} and your task text to the local brain at {}.", self.brain_url));
                    ui.label(accessibility);
                    ui.label("The configured model provider may receive that information. Sharing lasts until this run ends.");
                    ui.label("This desktop client connects to a local brain only. Press Esc twice or Stop to end the run.");
                    ui.label("Risky steps that need confirmation are denied.");
                    ui.horizontal(|ui| {
                        (ui.button("Share and start").clicked(), ui.button("Cancel").clicked())
                    }).inner
                });
                let (start, cancel) = response.inner;
                if start {
                    self.confirm_share = false;
                    self.start_task();
                } else if cancel || response.should_close() {
                    self.confirm_share = false;
                }
            }

            ui.add_space(10.0);
            egui::CollapsingHeader::new("Safety and setup").default_open(true).show(ui, |ui| {
                ui.label("Dry run and Guide never type or click. Background mode is limited to the selected app.");
                ui.label("This client denies actions that need a confirmation. The task output will say when a step was denied.");
                ui.label("The brain uses your configured provider and keys. Configure them in config.toml or the environment before running tasks.");
                if cfg!(target_os = "linux") {
                    ui.label("Linux desktop windows require X11 or a Wayland compositor with the eframe runtime libraries installed.");
                }
            });

            ui.add_space(8.0);
            ui.label("Task output");
            egui::ScrollArea::vertical().stick_to_bottom(true).max_height(210.0).show(ui, |ui| {
                if self.lines.is_empty() {
                    ui.weak("Run a task to see its connection, sharing notice, and step results here.");
                } else {
                    for line in &self.lines {
                        ui.monospace(line);
                    }
                }
            });
        });
        ctx.request_repaint_after(Duration::from_secs(1));
    }
}

impl Drop for DesktopApp {
    fn drop(&mut self) {
        if let Some(cancel) = &self.cancel {
            cancel.store(true, Ordering::Relaxed);
        }
        if let Some(brain) = &mut self.brain {
            let _ = brain.kill();
        }
    }
}

fn brain_is_up(url: &str) -> bool {
    let Some(authority) = url.strip_prefix("ws://") else {
        return false;
    };
    let authority = authority.split('/').next().unwrap_or_default();
    let addresses: Vec<SocketAddr> = match authority.to_socket_addrs() {
        Ok(addresses) => addresses.collect(),
        Err(_) => return false,
    };
    if addresses.is_empty() || addresses.iter().any(|address| !address.ip().is_loopback()) {
        return false;
    }
    addresses
        .into_iter()
        .any(|address| TcpStream::connect_timeout(&address, Duration::from_millis(80)).is_ok())
}

#[cfg(target_os = "windows")]
fn source_brain_hint() -> &'static str {
    "Brain not running. In the project folder, start .venv\\Scripts\\python.exe -m openskydive.cli serve."
}

#[cfg(target_os = "linux")]
fn source_brain_hint() -> &'static str {
    "Brain not running. In the project folder, start it with `make brain`."
}

#[cfg(not(any(target_os = "windows", target_os = "linux")))]
fn source_brain_hint() -> &'static str {
    "Brain not running. Start it with the project's brain command."
}

#[cfg(target_os = "windows")]
fn client_executable() -> Option<PathBuf> {
    sibling_binary("openskydive-windows.exe")
}

#[cfg(target_os = "linux")]
fn client_executable() -> Option<PathBuf> {
    sibling_binary("openskydive-linux")
}

#[cfg(not(any(target_os = "windows", target_os = "linux")))]
fn client_executable() -> Option<PathBuf> {
    None
}

#[cfg(any(target_os = "windows", target_os = "linux"))]
fn sibling_binary(name: &str) -> Option<PathBuf> {
    let executable = std::env::current_exe().ok()?;
    let candidate = executable.parent()?.join(name);
    candidate.is_file().then_some(candidate)
}

#[cfg(target_os = "windows")]
fn bundled_brain_command() -> Option<(PathBuf, Vec<String>)> {
    let executable = std::env::current_exe().ok()?;
    let install = executable.parent()?.parent()?;
    let python = install.join("brain").join("python").join("python.exe");
    python.is_file().then_some((
        python,
        vec![
            "-I".into(),
            "-B".into(),
            "-m".into(),
            "openskydive.cli".into(),
            "serve".into(),
            "--host".into(),
            "127.0.0.1".into(),
        ],
    ))
}

#[cfg(target_os = "linux")]
fn bundled_brain_command() -> Option<(PathBuf, Vec<String>)> {
    let root = std::env::var_os("OPENSKYDIVE_APPDIR").map(PathBuf::from)?;
    let python = root.join("python").join("bin").join("python3");
    python.is_file().then_some((
        python,
        vec![
            "-I".into(),
            "-B".into(),
            "-m".into(),
            "openskydive.cli".into(),
            "serve".into(),
            "--host".into(),
            "127.0.0.1".into(),
        ],
    ))
}

#[cfg(not(any(target_os = "windows", target_os = "linux")))]
fn bundled_brain_command() -> Option<(PathBuf, Vec<String>)> {
    None
}
