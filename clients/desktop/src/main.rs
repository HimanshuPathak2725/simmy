#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]

mod settings;
#[cfg(windows)]
mod worker;

#[cfg(windows)]
fn main() {
    windows_app::run();
}

#[cfg(not(windows))]
fn main() {
    eprintln!("Simmy desktop floating assistant currently targets Windows.");
}

#[cfg(windows)]
mod windows_app {
    use std::collections::VecDeque;
    use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
    use std::os::windows::process::CommandExt;
    use std::path::PathBuf;
    use std::process::{Child, Command, Stdio};
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::time::{Duration, Instant};

    use eframe::egui;
    use openskydive_client_core::draw::{OverlayItem, OverlayOp, OverlayShape};
    use openskydive_client_core::plan::ActionSpeed;
    use openskydive_client_core::protocol::Mode;
    use openskydive_windows::app_notes;
    use openskydive_windows::win::audio::audio_devices;
    use openskydive_windows::win::overlay::{OverlayHandle, OverlayHost};
    use openskydive_windows::win::shell::{
        BrainJob, SingleInstance, TrayEvent, TrayHost, exclude_hwnd_from_capture, find_own_window, foreground_hwnd,
        hide_window, is_login_autostart_enabled, is_window_visible, restore_foreground, set_login_autostart,
        set_window_noactivate, show_window,
    };
    use openskydive_windows::win::visible_app_names;

    use crate::settings::{
        self, FocusPolicy, PERMITTED_LIVE_MODELS, PERMITTED_PLANNER_MODELS, SimmySettings,
    };
    use crate::worker::{
        AgentState, SessionParams, SessionWorker, WorkerCmd, WorkerEvent, submit_confirm_reply,
    };

    const WINDOW_TITLE: &str = "Simmy";
    const BAR_WIDTH: f32 = 700.0;
    const BAR_HEIGHT: f32 = 82.0;
    const DRAWER_HEIGHT: f32 = 410.0;
    const SETTINGS_HEIGHT: f32 = 570.0;
    const ONBOARDING_HEIGHT: f32 = 540.0;
    const MODAL_HEIGHT: f32 = 340.0;
    const BRAIN_URL: &str = "ws://127.0.0.1:8765/v1/session";

    #[derive(Clone, Copy, PartialEq, Eq)]
    enum ActivePanel {
        Compact,
        Conversation,
        Settings,
        Onboarding,
    }

    #[derive(Clone)]
    struct ChatEntry {
        role: String,
        text: String,
    }

    #[derive(Clone)]
    struct PendingConfirm {
        confirm_id: String,
        summary: String,
        countdown_s: f64,
        received_at: Instant,
    }

    pub fn run() {
        // 1. Single-instance guard: wake existing Simmy window and exit cleanly if already running.
        let single = match SingleInstance::acquire() {
            Ok(Some(guard)) => guard,
            Ok(None) => return,
            Err(e) => {
                eprintln!("Simmy single-instance check warning: {e}");
                return;
            }
        };

        let args: Vec<String> = std::env::args().skip(1).collect();
        let start_minimized = args.iter().any(|a| a == "--minimized");
        let force_onboarding = args.iter().any(|a| a == "--onboarding");

        let mut cfg = settings::load();
        if force_onboarding {
            cfg.onboarding_complete = false;
        }
        cfg.autostart_on_login = is_login_autostart_enabled();

        let tray = TrayHost::start(&cfg.hotkey).ok();
        let overlay_host = OverlayHost::start().ok();
        let overlay_handle = overlay_host.as_ref().map(|h| h.handle());

        // Position near top-center of primary display (logical points, respecting DPI).
        let initial_pos = cfg.window_pos.unwrap_or([360.0, 18.0]);
        let initial_h = if !cfg.onboarding_complete {
            ONBOARDING_HEIGHT
        } else {
            BAR_HEIGHT
        };

        let options = eframe::NativeOptions {
            viewport: egui::ViewportBuilder::default()
                .with_title(WINDOW_TITLE)
                .with_inner_size([BAR_WIDTH, initial_h])
                .with_min_inner_size([560.0, BAR_HEIGHT])
                .with_position(initial_pos)
                .with_always_on_top()
                .with_decorations(false)
                .with_resizable(false)
                .with_visible(!start_minimized),
            ..Default::default()
        };

        let _ = eframe::run_native(
            WINDOW_TITLE,
            options,
            Box::new(move |cc| {
                configure_visuals(&cc.egui_ctx);
                Ok(Box::new(SimmyApp::new(
                    single,
                    cfg,
                    tray,
                    overlay_host,
                    overlay_handle,
                    start_minimized,
                    cc.egui_ctx.clone(),
                )))
            }),
        );
    }

    fn configure_visuals(ctx: &egui::Context) {
        let mut v = egui::Visuals::dark();
        v.window_fill = egui::Color32::from_rgb(17, 24, 39);
        v.panel_fill = egui::Color32::from_rgb(17, 24, 39);
        v.widgets.inactive.bg_fill = egui::Color32::from_rgb(31, 41, 55);
        v.widgets.hovered.bg_fill = egui::Color32::from_rgb(45, 55, 72);
        v.widgets.active.bg_fill = egui::Color32::from_rgb(20, 184, 166);
        v.window_corner_radius = egui::CornerRadius::same(14);
        ctx.set_visuals(v);
    }

    struct SimmyApp {
        _single: SingleInstance,
        settings: SimmySettings,
        tray: Option<TrayHost>,
        _overlay_host: Option<OverlayHost>,
        overlay: Option<OverlayHandle>,
        worker: Option<SessionWorker>,
        brain_job: Option<BrainJob>,
        brain: Option<Child>,
        brain_connected: bool,
        last_brain_probe: Instant,
        brain_restarts: u32,
        session_connected: bool,
        session_needs_reconnect: bool,
        drive_consented: bool,

        panel: ActivePanel,
        last_height: f32,
        own_hwnd: isize,
        own_hwnd_shared: Arc<std::sync::atomic::AtomicIsize>,
        tray_bound: bool,
        capture_excluded: bool,
        last_external_hwnd: isize,
        visible: bool,
        request_input_focus: bool,
        input_focused: Arc<AtomicBool>,

        draft: String,
        hotkey_draft: String,
        hotkey_status: String,
        note_app_draft: String,
        note_text_draft: String,
        note_status: String,
        settings_status: String,

        mode: Mode,
        agent_state: AgentState,
        live_on: bool,
        live_error: Option<String>,
        mic_muted: bool,
        has_gemini_key: bool,
        audio_info: String,
        visible_apps: Vec<String>,

        pending_drive_consent: bool,
        drive_consent_checkbox: bool,
        pending_text_after_consent: Option<String>,
        pending_voice_after_consent: bool,
        pending_confirm: Option<PendingConfirm>,

        chat: VecDeque<ChatEntry>,
        live_user_partial: String,
        live_agent_partial: String,
        logs: VecDeque<String>,
        quitting: bool,
    }

    impl SimmyApp {
        fn new(
            single: SingleInstance,
            settings: SimmySettings,
            tray: Option<TrayHost>,
            overlay_host: Option<OverlayHost>,
            overlay: Option<OverlayHandle>,
            start_minimized: bool,
            egui_ctx: egui::Context,
        ) -> Self {
            let input_focused = Arc::new(AtomicBool::new(false));
            let own_hwnd_shared = Arc::new(std::sync::atomic::AtomicIsize::new(0));
            let hwnd_for_wake = own_hwnd_shared.clone();
            let wake_ui: Arc<dyn Fn() + Send + Sync> = Arc::new(move || {
                let h = hwnd_for_wake.load(Ordering::Relaxed);
                if h == 0 || is_window_visible(h) {
                    egui_ctx.request_repaint();
                }
            });
            let worker = overlay
                .as_ref()
                .map(|ov| SessionWorker::spawn(ov.clone(), input_focused.clone(), wake_ui));
            let devs = audio_devices();
            let audio_info = format!("{} mic(s), {} speaker(s) detected", devs.input_count, devs.output_count);
            let panel = if settings.onboarding_complete {
                ActivePanel::Compact
            } else {
                ActivePanel::Onboarding
            };
            let hotkey_draft = settings.hotkey.clone();
            let mode = settings.default_mode;
            let mut app = Self {
                _single: single,
                settings,
                tray,
                _overlay_host: overlay_host,
                overlay,
                worker,
                brain_job: BrainJob::new().ok(),
                brain: None,
                brain_connected: false,
                last_brain_probe: Instant::now() - Duration::from_secs(10),
                brain_restarts: 0,
                session_connected: false,
                session_needs_reconnect: true,
                drive_consented: false,
                panel,
                last_height: if panel == ActivePanel::Onboarding {
                    ONBOARDING_HEIGHT
                } else {
                    BAR_HEIGHT
                },
                own_hwnd: 0,
                own_hwnd_shared,
                tray_bound: false,
                capture_excluded: false,
                last_external_hwnd: 0,
                visible: !start_minimized,
                request_input_focus: !start_minimized,
                input_focused,
                draft: String::new(),
                hotkey_draft,
                hotkey_status: "Registering…".into(),
                note_app_draft: "notepad".into(),
                note_text_draft: String::new(),
                note_status: String::new(),
                settings_status: String::new(),
                mode,
                agent_state: AgentState::Disconnected,
                live_on: false,
                live_error: None,
                mic_muted: false,
                has_gemini_key: has_gemini_key_env(),
                audio_info,
                visible_apps: visible_app_names(),
                pending_drive_consent: false,
                drive_consent_checkbox: false,
                pending_text_after_consent: None,
                pending_voice_after_consent: false,
                pending_confirm: None,
                chat: VecDeque::new(),
                live_user_partial: String::new(),
                live_agent_partial: String::new(),
                logs: VecDeque::new(),
                quitting: false,
            };
            app.ensure_brain();
            app
        }

        fn push_log(&mut self, line: impl Into<String>) {
            self.logs.push_back(line.into());
            while self.logs.len() > 200 {
                self.logs.pop_front();
            }
        }

        fn push_chat(&mut self, role: &str, text: impl Into<String>) {
            let text = text.into();
            if text.trim().is_empty() {
                return;
            }
            self.chat.push_back(ChatEntry {
                role: role.to_string(),
                text,
            });
            while self.chat.len() > 80 {
                self.chat.pop_front();
            }
        }

        fn ensure_brain(&mut self) {
            self.has_gemini_key = has_gemini_key_env();
            self.last_brain_probe = Instant::now();
            if brain_is_up(BRAIN_URL) {
                self.brain_connected = true;
                return;
            }
            if let Some(child) = self.brain.as_mut()
                && matches!(child.try_wait(), Ok(None))
            {
                return; // already booting
            }
            self.brain = None;
            if let Some((program, args, workdir)) = local_brain_command(&self.settings) {
                let mut cmd = Command::new(&program);
                cmd.args(args)
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .creation_flags(0x0800_0000);
                if let Some(dir) = workdir {
                    cmd.current_dir(dir);
                }
                match cmd.spawn() {
                    Ok(child) => {
                        if let Some(job) = &self.brain_job {
                            let _ = job.assign(&child);
                        }
                        self.brain = Some(child);
                        self.push_log(format!(
                            "Starting local Gemini brain ({})…",
                            self.settings.planner_spec()
                        ));
                    }
                    Err(e) => {
                        self.push_log(format!("Could not start local brain: {e}"));
                    }
                }
            } else {
                self.push_log("Local Python brain not found (.venv\\Scripts\\python.exe or bundled brain\\python).");
            }
        }

        fn restart_brain(&mut self) {
            if let Some(w) = &self.worker {
                w.send(WorkerCmd::Disconnect);
            }
            self.session_connected = false;
            self.session_needs_reconnect = true;
            if let Some(mut b) = self.brain.take() {
                let _ = b.kill();
                let _ = b.wait();
            }
            self.brain_connected = false;
            self.ensure_brain();
        }

        fn ensure_session_connected(&mut self) -> bool {
            if !self.brain_connected {
                self.ensure_brain();
                return false;
            }
            if self.session_connected && !self.session_needs_reconnect {
                return true;
            }
            if self.mode == Mode::Drive && !self.drive_consented {
                self.pending_drive_consent = true;
                self.drive_consent_checkbox = false;
                return false;
            }
            if self.mode == Mode::Background && self.settings.target_app.trim().is_empty() {
                self.push_log("Background mode requires a target app (pick one in Drawer or Settings).");
                self.panel = ActivePanel::Conversation;
                return false;
            }
            let target_app = if self.settings.private_scope || self.mode == Mode::Background {
                let t = self.settings.target_app.trim();
                (!t.is_empty()).then(|| t.to_string())
            } else {
                None
            };
            if let Some(w) = &self.worker {
                w.send(WorkerCmd::Connect(SessionParams {
                    brain_url: BRAIN_URL.into(),
                    mode: self.mode,
                    target_app,
                    drive_consent: self.mode == Mode::Drive && self.drive_consented,
                    custom_instructions: self.settings.custom_instructions.clone(),
                    action_speed: self.settings.action_speed,
                    overlays_enabled: self.settings.overlays_enabled,
                    overlay_ttl_ms: (self.settings.overlay_ttl_s * 1000.0) as u64,
                    auto_resume_on_idle: self.settings.auto_resume_on_idle,
                }));
                self.session_needs_reconnect = false;
                return true;
            }
            false
        }

        fn submit_text(&mut self, text: String) {
            let trimmed = text.trim().to_string();
            if trimmed.is_empty() {
                return;
            }
            if !self.settings.onboarding_complete {
                self.settings.onboarding_complete = true;
                let _ = settings::save(&self.settings);
                self.panel = ActivePanel::Compact;
            }
            if self.mode == Mode::Drive && !self.drive_consented {
                self.pending_text_after_consent = Some(trimmed);
                self.pending_drive_consent = true;
                self.drive_consent_checkbox = false;
                return;
            }
            if !self.ensure_session_connected() {
                self.pending_text_after_consent = Some(trimmed);
                return;
            }
            self.push_chat("You", &trimmed);
            if self.settings.live_primary && !self.live_on && self.live_error.is_none() {
                // Start persistent Gemini 3.8 Live audiovisual session (screen + speakers,
                // mic stays off until user clicks Voice) and queue the user's text directly into it.
                self.pending_text_after_consent = Some(trimmed);
                let spec = self.settings.live_spec();
                if let Some(w) = &self.worker {
                    w.send(WorkerCmd::StartVoice {
                        live_spec: spec,
                        with_mic: false,
                    });
                }
                return;
            }
            if let Some(w) = &self.worker {
                w.send(WorkerCmd::SendText(trimmed));
            }
            // Focus policy: return keyboard focus to the app user was working in on Automatic.
            if self.settings.focus_policy == FocusPolicy::Automatic && self.last_external_hwnd != 0 {
                restore_foreground(self.last_external_hwnd);
            }
        }

        fn toggle_voice(&mut self) {
            if self.live_on {
                if let Some(w) = &self.worker {
                    w.send(WorkerCmd::StopVoice);
                }
                return;
            }
            if !self.settings.voice_enabled {
                self.push_log("Voice is disabled in Settings. Enable microphone access in Settings first.");
                self.panel = ActivePanel::Settings;
                return;
            }
            if self.mode == Mode::Drive && !self.drive_consented {
                self.pending_voice_after_consent = true;
                self.pending_drive_consent = true;
                self.drive_consent_checkbox = false;
                return;
            }
            if !self.ensure_session_connected() {
                self.pending_voice_after_consent = true;
                return;
            }
            let spec = self.settings.live_spec();
            if let Some(w) = &self.worker {
                w.send(WorkerCmd::StartVoice {
                    live_spec: spec,
                    with_mic: true,
                });
            }
        }

        fn summon_or_toggle(&mut self, force_show: bool) {
            let currently_visible = if self.own_hwnd != 0 {
                is_window_visible(self.own_hwnd)
            } else {
                self.visible
            };
            if !currently_visible || force_show {
                // Capture whichever external application (Chrome, VS Code, Notepad, etc.) is active!
                let fg = foreground_hwnd();
                if fg != 0 && fg != self.own_hwnd {
                    self.last_external_hwnd = fg;
                }
                let focus = self.settings.focus_policy != FocusPolicy::KeepInTarget;
                show_window(self.own_hwnd, focus);
                self.visible = true;
                self.request_input_focus = focus;
            } else {
                hide_window(self.own_hwnd);
                self.visible = false;
                if self.last_external_hwnd != 0 {
                    restore_foreground(self.last_external_hwnd);
                }
            }
        }

        fn sync_window_attrs(&mut self, ctx: &egui::Context) {
            if self.own_hwnd == 0
                && let Some(h) = find_own_window(WINDOW_TITLE)
            {
                self.own_hwnd = h;
                self.own_hwnd_shared.store(h, Ordering::Relaxed);
            }
            if self.own_hwnd != 0 && !self.tray_bound {
                if let Some(t) = &self.tray {
                    let ctx_c = ctx.clone();
                    t.bind_target_window(self.own_hwnd, Box::new(move || ctx_c.request_repaint()));
                    self.tray_bound = true;
                }
            }
            if self.own_hwnd != 0 && !self.capture_excluded {
                self.capture_excluded = exclude_hwnd_from_capture(self.own_hwnd);
            }
            if self.own_hwnd != 0 {
                let noactivate = self.settings.focus_policy == FocusPolicy::KeepInTarget
                    && self.panel == ActivePanel::Compact
                    && self.pending_confirm.is_none()
                    && !self.pending_drive_consent;
                set_window_noactivate(self.own_hwnd, noactivate);
                if let Some(t) = &self.tray {
                    t.set_noactivate_on_show(noactivate);
                }
            }
        }

        fn poll_all(&mut self, ctx: &egui::Context) {
            self.sync_window_attrs(ctx);

            // 1. Poll Windows tray icon & global hotkey events.
            let tray_events: Vec<TrayEvent> = self.tray.as_ref().map(|t| t.drain()).unwrap_or_default();
            for ev in tray_events {
                match ev {
                    TrayEvent::Summoned { prev_foreground } => {
                        if prev_foreground != 0 && prev_foreground != self.own_hwnd {
                            self.last_external_hwnd = prev_foreground;
                        }
                        self.visible = true;
                        self.request_input_focus = self.settings.focus_policy != FocusPolicy::KeepInTarget;
                    }
                    TrayEvent::Hidden => {
                        self.visible = false;
                        if self.last_external_hwnd != 0 {
                            restore_foreground(self.last_external_hwnd);
                        }
                    }
                    TrayEvent::ToggleVoice => self.toggle_voice(),
                    TrayEvent::TogglePause => {
                        if let Some(w) = &self.worker {
                            if self.agent_state == AgentState::Paused {
                                w.send(WorkerCmd::Resume);
                            } else {
                                w.send(WorkerCmd::Pause);
                            }
                        }
                    }
                    TrayEvent::ClearOverlays => {
                        if let Some(w) = &self.worker {
                            w.send(WorkerCmd::ClearOverlays);
                        } else if let Some(ov) = &self.overlay {
                            ov.clear();
                        }
                    }
                    TrayEvent::OpenSettings { prev_foreground } => {
                        if prev_foreground != 0 && prev_foreground != self.own_hwnd {
                            self.last_external_hwnd = prev_foreground;
                        }
                        self.visible_apps = visible_app_names();
                        self.panel = ActivePanel::Settings;
                        self.visible = true;
                        self.request_input_focus = false;
                    }
                    TrayEvent::Quit => {
                        self.quitting = true;
                        ctx.send_viewport_cmd(egui::ViewportCommand::Close);
                    }
                    TrayEvent::HotkeyRegistered(norm) => {
                        self.hotkey_status = format!("Active ({norm})");
                    }
                    TrayEvent::HotkeyConflict { spec, reason } => {
                        self.hotkey_status = format!("Conflict for {spec}: {reason}");
                        self.push_log(format!("Hotkey conflict: {spec} — {reason}"));
                    }
                }
            }

            // 2. Supervise local Python brain with throttled loopback check (low CPU when idle).
            if let Some(b) = self.brain.as_mut()
                && matches!(b.try_wait(), Ok(Some(_)))
            {
                self.brain = None;
                self.brain_connected = false;
                self.session_connected = false;
                if self.brain_restarts < 5 {
                    self.brain_restarts += 1;
                    self.push_log("Local brain exited unexpectedly — restarting automatically…");
                    self.ensure_brain();
                }
            }
            let probe_every = if self.brain_connected {
                Duration::from_secs(4)
            } else {
                Duration::from_secs(1)
            };
            if self.last_brain_probe.elapsed() >= probe_every {
                self.brain_connected = brain_is_up(BRAIN_URL);
                self.last_brain_probe = Instant::now();
                if self.brain_connected && self.settings.onboarding_complete && !self.session_connected {
                    // Keep persistent session ready once onboarded (does zero screen capture until task/voice starts!).
                    let _ = self.ensure_session_connected();
                }
            }

            // 3. Poll persistent worker events.
            let worker_events: Vec<WorkerEvent> = self.worker.as_ref().map(|w| w.drain()).unwrap_or_default();
            for ev in worker_events {
                match ev {
                    WorkerEvent::Connected {
                        session_id,
                        provider,
                        decider,
                    } => {
                        self.session_connected = true;
                        self.push_log(format!("Connected {session_id} ({provider}, decider={decider})"));
                        if let Some(text) = self.pending_text_after_consent.take() {
                            self.submit_text(text);
                        }
                        if self.pending_voice_after_consent {
                            self.pending_voice_after_consent = false;
                            let spec = self.settings.live_spec();
                            if let Some(w) = &self.worker {
                                w.send(WorkerCmd::StartVoice {
                                    live_spec: spec,
                                    with_mic: true,
                                });
                            }
                        }
                    }
                    WorkerEvent::Disconnected(why) => {
                        self.session_connected = false;
                        self.session_needs_reconnect = true;
                        self.live_on = false;
                        self.push_log(format!("Session disconnected: {why}"));
                    }
                    WorkerEvent::State(st) => {
                        self.agent_state = st;
                    }
                    WorkerEvent::LiveState { on, provider, error } => {
                        self.live_on = on;
                        self.live_error = error.clone();
                        if on {
                            self.push_log(format!("Gemini Live active ({provider})"));
                            if let Some(text) = self.pending_text_after_consent.take()
                                && let Some(w) = &self.worker
                            {
                                w.send(WorkerCmd::SendText(text));
                                if self.settings.focus_policy == FocusPolicy::Automatic && self.last_external_hwnd != 0 {
                                    restore_foreground(self.last_external_hwnd);
                                }
                            }
                        } else if let Some(err) = error {
                            self.push_log(format!("Gemini Live stopped ({err}) — falling back to Gemini Flash-Lite."));
                            if let Some(text) = self.pending_text_after_consent.take()
                                && let Some(w) = &self.worker
                            {
                                w.send(WorkerCmd::SendText(text));
                            }
                        }
                    }
                    WorkerEvent::Transcript { role, text, is_final } => {
                        if role == "user" {
                            if is_final {
                                self.live_user_partial.clear();
                                self.push_chat("You (voice)", text);
                            } else {
                                self.live_user_partial = text;
                            }
                        } else if is_final {
                            self.live_agent_partial.clear();
                            self.push_chat("Simmy", text);
                        } else {
                            self.live_agent_partial = text;
                        }
                    }
                    WorkerEvent::Say(msg) => {
                        self.push_chat("Simmy", msg);
                    }
                    WorkerEvent::Log(line) => self.push_log(line),
                    WorkerEvent::ConfirmRequest {
                        confirm_id,
                        summary,
                        countdown_s,
                    } => {
                        self.pending_confirm = Some(PendingConfirm {
                            confirm_id,
                            summary,
                            countdown_s,
                            received_at: Instant::now(),
                        });
                        // Ensure floating window is visible so user sees approval prompt immediately!
                        self.summon_or_toggle(true);
                    }
                    WorkerEvent::UserTakeover => {
                        self.push_log("Paused: manual mouse/keyboard input detected (you have control).");
                    }
                    WorkerEvent::EmergencyStop => {
                        self.live_on = false;
                        self.pending_confirm = None;
                        self.push_log("Emergency Stop: all actions halted & held input released.");
                    }
                }
            }

            // Auto-deny expired confirmation prompt.
            if let Some(p) = &self.pending_confirm
                && p.received_at.elapsed().as_secs_f64() >= p.countdown_s
            {
                let id = p.confirm_id.clone();
                submit_confirm_reply(id, false);
                self.pending_confirm = None;
                self.push_log("Approval timed out — denied automatically.");
            }
        }

        fn desired_height(&self) -> f32 {
            if self.pending_confirm.is_some() || self.pending_drive_consent {
                return MODAL_HEIGHT.max(match self.panel {
                    ActivePanel::Compact => MODAL_HEIGHT,
                    ActivePanel::Conversation => DRAWER_HEIGHT,
                    ActivePanel::Settings => SETTINGS_HEIGHT,
                    ActivePanel::Onboarding => ONBOARDING_HEIGHT,
                });
            }
            match self.panel {
                ActivePanel::Compact => BAR_HEIGHT,
                ActivePanel::Conversation => DRAWER_HEIGHT,
                ActivePanel::Settings => SETTINGS_HEIGHT,
                ActivePanel::Onboarding => ONBOARDING_HEIGHT,
            }
        }

        fn sync_window_size(&mut self, ctx: &egui::Context) {
            let h = self.desired_height();
            if (h - self.last_height).abs() > 1.0 {
                self.last_height = h;
                ctx.send_viewport_cmd(egui::ViewportCommand::InnerSize(egui::vec2(BAR_WIDTH, h)));
            }
        }

        fn draw_floating_bar(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
            ui.horizontal(|ui| {
                // Drag handle
                let grip = ui.add(
                    egui::Label::new(egui::RichText::new("⠿").size(16.0).color(egui::Color32::from_gray(140)))
                        .sense(egui::Sense::drag()),
                );
                if grip.drag_started() {
                    ctx.send_viewport_cmd(egui::ViewportCommand::StartDrag);
                }

                // Live status indicator pill
                let dot_color = match self.agent_state {
                    AgentState::Listening => egui::Color32::from_rgb(34, 197, 94),
                    AgentState::Thinking => egui::Color32::from_rgb(250, 204, 21),
                    AgentState::Executing => egui::Color32::from_rgb(59, 130, 246),
                    AgentState::WaitingApproval => egui::Color32::from_rgb(249, 115, 22),
                    AgentState::Paused => egui::Color32::from_rgb(148, 163, 184),
                    AgentState::Completed | AgentState::Idle => egui::Color32::from_rgb(20, 184, 166),
                    AgentState::Error | AgentState::Disconnected => egui::Color32::from_rgb(239, 68, 68),
                };
                ui.colored_label(dot_color, "●");
                ui.strong("Simmy");

                // Compact command / steering input box
                let input_resp = ui.add(
                    egui::TextEdit::singleline(&mut self.draft)
                        .hint_text("Ask Simmy or steer while working…")
                        .desired_width(250.0),
                );
                if self.request_input_focus {
                    input_resp.request_focus();
                    self.request_input_focus = false;
                }
                let focused = input_resp.has_focus();
                self.input_focused.store(focused, Ordering::Relaxed);
                if focused && ui.input(|i| i.key_pressed(egui::Key::Escape)) {
                    self.draft.clear();
                }
                if focused && ui.input(|i| i.key_pressed(egui::Key::Enter)) {
                    let msg = std::mem::take(&mut self.draft);
                    self.submit_text(msg);
                }

                // Live Voice toggle button
                let voice_label = if self.live_on { "Voice ON" } else { "Voice" };
                let voice_btn = egui::Button::new(voice_label).fill(if self.live_on {
                    egui::Color32::from_rgb(22, 163, 74)
                } else {
                    egui::Color32::from_rgb(31, 41, 55)
                });
                if ui.add(voice_btn).on_hover_text("Toggle Gemini Live bidirectional voice + vision").clicked() {
                    self.toggle_voice();
                }

                // Independent Mute toggle while Live voice is active
                if self.live_on {
                    let mute_label = if self.mic_muted { "Unmute" } else { "Mute" };
                    if ui
                        .button(mute_label)
                        .on_hover_text("Stop listening without stopping the active task")
                        .clicked()
                    {
                        self.mic_muted = !self.mic_muted;
                        if let Some(w) = &self.worker {
                            w.send(WorkerCmd::SetMicMuted(self.mic_muted));
                        }
                    }
                }

                // Immediate Stop button (independent of Gemini)
                let stop_btn = egui::Button::new(egui::RichText::new("Stop").color(egui::Color32::WHITE))
                    .fill(egui::Color32::from_rgb(200, 42, 42));
                if ui.add(stop_btn).on_hover_text("Stop immediately (or Esc ×2 outside text box)").clicked() {
                    if let Some(w) = &self.worker {
                        w.send(WorkerCmd::StopTask);
                    }
                }

                // Drawer / Settings / Hide buttons
                if ui
                    .selectable_label(self.panel == ActivePanel::Conversation, "Chat")
                    .on_hover_text("Conversation, mode & app target")
                    .clicked()
                {
                    self.panel = if self.panel == ActivePanel::Conversation {
                        ActivePanel::Compact
                    } else {
                        self.visible_apps = visible_app_names();
                        ActivePanel::Conversation
                    };
                }
                if ui
                    .selectable_label(self.panel == ActivePanel::Settings, "Settings")
                    .clicked()
                {
                    self.panel = if self.panel == ActivePanel::Settings {
                        ActivePanel::Compact
                    } else {
                        self.visible_apps = visible_app_names();
                        ActivePanel::Settings
                    };
                }
                if ui
                    .button("×")
                    .on_hover_text("Hide to system tray (keeps task running; Ctrl+Shift+Space reopens)")
                    .clicked()
                {
                    hide_window(self.own_hwnd);
                    self.visible = false;
                }
            });

            // Second ultra-compact telemetry strip (mode, state, live waveform, clear overlays)
            ui.horizontal(|ui| {
                ui.weak(format!(
                    "{} · {} · {}",
                    self.agent_state.label(),
                    self.mode.as_str(),
                    if self.settings.private_scope && !self.settings.target_app.trim().is_empty() {
                        format!("Private: {}", self.settings.target_app.trim())
                    } else {
                        "Full screen".into()
                    }
                ));

                if self.live_on {
                    let lvl = self.worker.as_ref().map(|w| w.mic_level()).unwrap_or(0.0);
                    let bars = ((lvl * 25.0).round() as usize).clamp(0, 8);
                    let wave = if self.mic_muted {
                        "[muted]".to_string()
                    } else {
                        format!("[{}{}]", "|".repeat(bars), ".".repeat(8 - bars))
                    };
                    ui.colored_label(egui::Color32::from_rgb(34, 197, 94), wave);
                }

                if self.agent_state == AgentState::Paused && ui.small_button("Resume").clicked() {
                    if let Some(w) = &self.worker {
                        w.send(WorkerCmd::Resume);
                    }
                }

                let ov_count = self.overlay.as_ref().map(|o| o.active_count()).unwrap_or(0);
                if ov_count > 0
                    && ui
                        .small_button(format!("Clear {ov_count} overlay(s)"))
                        .clicked()
                {
                    if let Some(w) = &self.worker {
                        w.send(WorkerCmd::ClearOverlays);
                    } else if let Some(ov) = &self.overlay {
                        ov.clear();
                    }
                }

                if !self.live_agent_partial.is_empty() {
                    ui.label(
                        egui::RichText::new(format!("Simmy: {}", self.live_agent_partial))
                            .small()
                            .color(egui::Color32::from_rgb(94, 234, 212)),
                    );
                } else if !self.live_user_partial.is_empty() {
                    ui.label(
                        egui::RichText::new(format!("Heard: {}", self.live_user_partial))
                            .small()
                            .color(egui::Color32::from_rgb(191, 219, 254)),
                    );
                }
            });
        }

        fn draw_conversation_panel(&mut self, ui: &mut egui::Ui) {
            ui.separator();
            ui.horizontal(|ui| {
                ui.label("Mode:");
                let prev = self.mode;
                egui::ComboBox::from_id_salt("bar-mode")
                    .selected_text(match self.mode {
                        Mode::DryRun => "Dry run (preview)",
                        Mode::Guide => "Guide (annotations only)",
                        Mode::Background => "Background (one app)",
                        Mode::Drive => "Drive (real mouse & keys)",
                    })
                    .show_ui(ui, |ui| {
                        ui.selectable_value(&mut self.mode, Mode::DryRun, "Dry run (preview)");
                        ui.selectable_value(&mut self.mode, Mode::Guide, "Guide (annotations only)");
                        ui.selectable_value(&mut self.mode, Mode::Background, "Background (one app)");
                        ui.selectable_value(&mut self.mode, Mode::Drive, "Drive (real mouse & keys)");
                    });
                if self.mode != prev {
                    self.settings.default_mode = self.mode;
                    let _ = settings::save(&self.settings);
                    self.session_needs_reconnect = true;
                    if self.mode == Mode::Drive && !self.drive_consented {
                        self.pending_drive_consent = true;
                        self.drive_consent_checkbox = false;
                    } else {
                        let _ = self.ensure_session_connected();
                    }
                }

                if ui.checkbox(&mut self.settings.private_scope, "Private app").changed() {
                    let _ = settings::save(&self.settings);
                    self.session_needs_reconnect = true;
                }
                if self.settings.private_scope || self.mode == Mode::Background {
                    let prev_app = self.settings.target_app.clone();
                    egui::ComboBox::from_id_salt("target-app-combo")
                        .selected_text(if self.settings.target_app.is_empty() {
                            "Pick app…"
                        } else {
                            &self.settings.target_app
                        })
                        .width(150.0)
                        .show_ui(ui, |ui| {
                            for app in &self.visible_apps {
                                ui.selectable_value(&mut self.settings.target_app, app.clone(), app);
                            }
                        });
                    if ui.small_button("↻").on_hover_text("Refresh running apps").clicked() {
                        self.visible_apps = visible_app_names();
                    }
                    if self.settings.target_app != prev_app {
                        let _ = settings::save(&self.settings);
                        self.session_needs_reconnect = true;
                        let _ = self.ensure_session_connected();
                    }
                }
            });

            if let Some(err) = &self.live_error {
                ui.colored_label(
                    egui::Color32::from_rgb(248, 113, 113),
                    format!("Voice notice: {err}"),
                );
            }

            ui.add_space(4.0);
            egui::ScrollArea::vertical()
                .id_salt("chat-scroll")
                .stick_to_bottom(true)
                .max_height(175.0)
                .show(ui, |ui| {
                    if self.chat.is_empty() {
                        ui.weak("Type a request above or click Voice to talk to Simmy. You can steer mid-task at any time.");
                    } else {
                        for entry in &self.chat {
                            ui.horizontal_wrapped(|ui| {
                                let col = if entry.role.starts_with("Simmy") {
                                    egui::Color32::from_rgb(45, 212, 191)
                                } else {
                                    egui::Color32::from_rgb(147, 197, 253)
                                };
                                ui.colored_label(col, format!("{}:", entry.role));
                                ui.label(&entry.text);
                            });
                        }
                    }
                });

            ui.separator();
            ui.label(egui::RichText::new("Activity log").small().weak());
            egui::ScrollArea::vertical()
                .id_salt("log-scroll")
                .stick_to_bottom(true)
                .max_height(88.0)
                .show(ui, |ui| {
                    for line in &self.logs {
                        ui.monospace(egui::RichText::new(line).small());
                    }
                });
        }

        fn draw_onboarding(&mut self, ui: &mut egui::Ui) {
            ui.separator();
            ui.heading("Welcome to Simmy");
            ui.label("Free-tier Google Gemini desktop assistant for Windows (built on OpenSkydive, MIT license).");
            ui.add_space(6.0);

            egui::ScrollArea::vertical().max_height(380.0).show(ui, |ui| {
                ui.group(|ui| {
                    ui.strong("1. Google Gemini API Free Tier (₹0)");
                    if self.has_gemini_key {
                        ui.colored_label(
                            egui::Color32::from_rgb(34, 197, 94),
                            "✓ GEMINI_API_KEY detected in environment (value never logged or saved to disk).",
                        );
                    } else {
                        ui.colored_label(
                            egui::Color32::from_rgb(248, 113, 113),
                            "✗ GEMINI_API_KEY not found. Set your unbilled Google AI Studio Free Tier key in Windows User environment variables.",
                        );
                    }
                    ui.label("Simmy uses Google Gemini ONLY — no paid fallback, no OpenAI/Claude/OpenRouter, and zero local AI model downloads.");
                });
                ui.add_space(4.0);

                ui.group(|ui| {
                    ui.strong("2. Privacy & Free Tier Disclosure");
                    ui.colored_label(
                        egui::Color32::from_rgb(251, 191, 36),
                        "Screenshots, selected-app accessibility text, and optional microphone audio are sent ONLY to Google Gemini (generativelanguage.googleapis.com). Google Gemini API Free Tier data may be used by Google to improve its products.",
                    );
                    ui.label("• Password fields are never read, cached, or transmitted.");
                    ui.label("• Simmy excludes its own floating bar and overlays from screen capture.");
                });
                ui.add_space(4.0);

                ui.group(|ui| {
                    ui.strong("3. Windows Permissions, Global Shortcut & Audio");
                    ui.label("• Screen capture: Windows.Graphics.Capture (yellow OS privacy border while active).");
                    ui.label("• Interaction: Windows UI Automation (Background) & tagged SendInput (Drive, requires consent).");
                    ui.label("• Emergency stop: Press Esc twice outside Simmy's text box, or click Stop anytime. Note: Windows UIPI prevents hooks from seeing keys while an Administrator window has focus.");
                    ui.label(format!("• Global shortcut: {} — {}", self.settings.hotkey, self.hotkey_status));
                    ui.label(format!("• Local audio devices: {}", self.audio_info));
                    ui.checkbox(&mut self.settings.voice_enabled, "Enable optional Gemini Live microphone voice");
                    ui.label(format!(
                        "• Local brain: {}",
                        if self.brain_connected {
                            "Connected (ws://127.0.0.1:8765)"
                        } else {
                            "Starting…"
                        }
                    ));
                });
            });

            ui.add_space(8.0);
            ui.horizontal(|ui| {
                if ui
                    .add(
                        egui::Button::new(egui::RichText::new("Finish setup & open Simmy").color(egui::Color32::WHITE))
                            .fill(egui::Color32::from_rgb(13, 148, 136)),
                    )
                    .clicked()
                {
                    self.settings.onboarding_complete = true;
                    let _ = settings::save(&self.settings);
                    self.panel = ActivePanel::Compact;
                    self.session_needs_reconnect = true;
                    let _ = self.ensure_session_connected();
                }
                if ui.button("Re-check brain & key").clicked() {
                    self.audio_info = {
                        let d = audio_devices();
                        format!("{} mic(s), {} speaker(s) detected", d.input_count, d.output_count)
                    };
                    self.ensure_brain();
                }
            });
        }

        fn draw_settings(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
            ui.separator();
            egui::ScrollArea::vertical().max_height(460.0).show(ui, |ui| {
                ui.strong("Global Shortcut & Startup");
                ui.horizontal(|ui| {
                    ui.label("Summon shortcut:");
                    ui.add(egui::TextEdit::singleline(&mut self.hotkey_draft).desired_width(180.0));
                    if ui.button("Apply shortcut").clicked() {
                        self.settings.hotkey = self.hotkey_draft.trim().to_string();
                        if let Some(t) = &self.tray {
                            t.set_hotkey(&self.settings.hotkey);
                        }
                        let _ = settings::save(&self.settings);
                    }
                    ui.weak(&self.hotkey_status);
                });
                if ui
                    .checkbox(&mut self.settings.autostart_on_login, "Start Simmy minimized at Windows login (optional)")
                    .changed()
                {
                    if let Ok(exe) = std::env::current_exe() {
                        match set_login_autostart(self.settings.autostart_on_login, &exe) {
                            Ok(()) => {
                                let _ = settings::save(&self.settings);
                                self.settings_status = if self.settings.autostart_on_login {
                                    "Login autostart enabled.".into()
                                } else {
                                    "Login autostart disabled.".into()
                                };
                            }
                            Err(e) => {
                                self.settings.autostart_on_login = !self.settings.autostart_on_login;
                                self.settings_status = e;
                            }
                        }
                    }
                }

                ui.separator();
                ui.strong("Google Gemini Models (Free Tier Only · ₹0 · No Paid Fallback)");
                ui.checkbox(
                    &mut self.settings.live_primary,
                    "Use Gemini 3.8 Live as primary real-time audiovisual engine (Flash-Lite kept for pixel grounding / fallback)",
                );
                ui.horizontal(|ui| {
                    ui.label("Live engine:");
                    let old_l = self.settings.live_model.clone();
                    egui::ComboBox::from_id_salt("live-model")
                        .selected_text(&self.settings.live_model)
                        .show_ui(ui, |ui| {
                            for &m in PERMITTED_LIVE_MODELS {
                                ui.selectable_value(&mut self.settings.live_model, m.to_string(), m);
                            }
                        });
                    if self.settings.live_model != old_l {
                        let _ = settings::save(&self.settings);
                    }

                    ui.label("Grounder / fallback:");
                    let old_p = self.settings.planner_model.clone();
                    egui::ComboBox::from_id_salt("planner-model")
                        .selected_text(&self.settings.planner_model)
                        .show_ui(ui, |ui| {
                            for &m in PERMITTED_PLANNER_MODELS {
                                ui.selectable_value(&mut self.settings.planner_model, m.to_string(), m);
                            }
                        });
                    if self.settings.planner_model != old_p {
                        let _ = settings::save(&self.settings);
                        self.restart_brain();
                    }
                });

                ui.separator();
                ui.strong("Interaction, Focus & Speed");
                ui.horizontal(|ui| {
                    ui.label("Mouse / action speed:");
                    let old_sp = self.settings.action_speed;
                    egui::ComboBox::from_id_salt("action-speed")
                        .selected_text(format!("{:?}", self.settings.action_speed))
                        .show_ui(ui, |ui| {
                            ui.selectable_value(&mut self.settings.action_speed, ActionSpeed::Deliberate, "Deliberate (slow, easy to steer)");
                            ui.selectable_value(&mut self.settings.action_speed, ActionSpeed::Balanced, "Balanced (default)");
                            ui.selectable_value(&mut self.settings.action_speed, ActionSpeed::Fast, "Fast");
                        });
                    if self.settings.action_speed != old_sp {
                        let _ = settings::save(&self.settings);
                        self.session_needs_reconnect = true;
                    }
                });
                ui.horizontal(|ui| {
                    ui.label("Focus policy:");
                    let old_fp = self.settings.focus_policy;
                    egui::ComboBox::from_id_salt("focus-policy")
                        .selected_text(self.settings.focus_policy.label())
                        .width(300.0)
                        .show_ui(ui, |ui| {
                            ui.selectable_value(&mut self.settings.focus_policy, FocusPolicy::Automatic, FocusPolicy::Automatic.label());
                            ui.selectable_value(&mut self.settings.focus_policy, FocusPolicy::KeepInSimmy, FocusPolicy::KeepInSimmy.label());
                            ui.selectable_value(&mut self.settings.focus_policy, FocusPolicy::KeepInTarget, FocusPolicy::KeepInTarget.label());
                        });
                    if self.settings.focus_policy != old_fp {
                        let _ = settings::save(&self.settings);
                    }
                });
                if ui
                    .checkbox(&mut self.settings.auto_resume_on_idle, "Safely resume readiness after 3 s idle following user takeover")
                    .changed()
                {
                    let _ = settings::save(&self.settings);
                    self.session_needs_reconnect = true;
                }
                if ui.checkbox(&mut self.settings.voice_enabled, format!("Enable Gemini Live voice ({})", self.audio_info)).changed() {
                    let _ = settings::save(&self.settings);
                }

                ui.separator();
                ui.strong("Desktop Overlays & Annotations");
                ui.horizontal(|ui| {
                    if ui.checkbox(&mut self.settings.overlays_enabled, "Show native transparent overlays").changed() {
                        let _ = settings::save(&self.settings);
                        if let Some(w) = &self.worker {
                            w.send(WorkerCmd::SetOverlaysPaused(!self.settings.overlays_enabled));
                        }
                        self.session_needs_reconnect = true;
                    }
                    ui.label("Auto-fade (s):");
                    if ui.add(egui::Slider::new(&mut self.settings.overlay_ttl_s, 1.5..=20.0)).changed() {
                        let _ = settings::save(&self.settings);
                    }
                    if ui.button("Test overlay").clicked()
                        && let Some(ov) = &self.overlay
                    {
                        let _ = ov.apply(OverlayOp::Add(OverlayItem {
                            id: Some("simmy_test_box".into()),
                            shape: OverlayShape::Box {
                                rect: [140.0, 140.0, 320.0, 90.0],
                            },
                            color: [20, 184, 166, 235],
                            width: 3.0,
                            label: Some("Simmy overlay test (click-through)".into()),
                            keep: false,
                            ttl_ms: 4000,
                        }));
                    }
                    if ui.button("Clear").clicked()
                        && let Some(ov) = &self.overlay
                    {
                        ov.clear();
                    }
                });

                ui.separator();
                ui.strong("Custom Instructions & Memory");
                ui.add(
                    egui::TextEdit::multiline(&mut self.settings.custom_instructions)
                        .hint_text("e.g. Prefer Notepad for quick notes. Keep replies brief.")
                        .desired_rows(2)
                        .desired_width(f32::INFINITY),
                );
                ui.horizontal(|ui| {
                    if ui.button("Save instructions").clicked() {
                        let _ = settings::save(&self.settings);
                        if let Some(w) = &self.worker {
                            w.send(WorkerCmd::UpdateMemory(self.settings.custom_instructions.clone()));
                        }
                        self.settings_status = "Custom instructions saved and applied.".into();
                    }
                    if ui.button("Reset memory & chat").clicked() {
                        self.settings.custom_instructions.clear();
                        self.chat.clear();
                        let _ = settings::save(&self.settings);
                        if let Some(w) = &self.worker {
                            w.send(WorkerCmd::UpdateMemory(String::new()));
                        }
                        self.settings_status = "Memory and conversation cleared.".into();
                    }
                });

                ui.add_space(4.0);
                ui.label("App-specific note (sent only in Private mode for that app):");
                ui.horizontal(|ui| {
                    ui.add(egui::TextEdit::singleline(&mut self.note_app_draft).desired_width(120.0).hint_text("app name"));
                    ui.add(egui::TextEdit::singleline(&mut self.note_text_draft).desired_width(280.0).hint_text("App-only note…"));
                    if ui.button("Save note").clicked() {
                        let app = self.note_app_draft.trim().to_string();
                        let note = self.note_text_draft.trim().to_string();
                        match app_notes::command(&["set".into(), app.clone(), note]) {
                            Ok(()) => self.note_status = format!("Saved note for {app}."),
                            Err(e) => self.note_status = e,
                        }
                    }
                    if ui.button("Remove").clicked() {
                        let app = self.note_app_draft.trim().to_string();
                        match app_notes::command(&["remove".into(), app.clone()]) {
                            Ok(()) => self.note_status = format!("Removed note for {app}."),
                            Err(e) => self.note_status = e,
                        }
                    }
                });
                if !self.note_status.is_empty() {
                    ui.weak(&self.note_status);
                }
                if !self.settings_status.is_empty() {
                    ui.colored_label(egui::Color32::from_rgb(45, 212, 191), &self.settings_status);
                }

                ui.separator();
                ui.horizontal(|ui| {
                    if ui.button("Run onboarding again").clicked() {
                        self.panel = ActivePanel::Onboarding;
                    }
                    if ui.button("Restart local brain").clicked() {
                        self.restart_brain();
                    }
                    if ui.button("Quit Simmy").clicked() {
                        self.quitting = true;
                        ctx.send_viewport_cmd(egui::ViewportCommand::Close);
                    }
                });
            });
        }

        fn draw_modals(&mut self, ctx: &egui::Context) {
            if self.pending_drive_consent {
                let resp = egui::Modal::new(egui::Id::new("drive-consent-modal")).show(ctx, |ui| {
                    ui.heading("Consent to Drive Mode (Real Mouse & Keyboard)");
                    ui.label("Drive mode allows Simmy to move your mouse and type using Windows SendInput.");
                    ui.colored_label(
                        egui::Color32::from_rgb(251, 191, 36),
                        "Cloud Gemini Free Tier notice: Screenshots go ONLY to Google Gemini. Google may use Free Tier data to improve its products.",
                    );
                    ui.label("• Touching your mouse or keyboard interrupts Simmy immediately and releases held keys.");
                    ui.label("• Press Esc twice outside Simmy's text box, or click Stop, to halt everything.");
                    ui.label("• Sensitive or irreversible actions will still pause for your approval.");
                    ui.add_space(6.0);
                    ui.checkbox(
                        &mut self.drive_consent_checkbox,
                        "I consent to Drive mode for this Simmy session.",
                    );
                    ui.add_space(6.0);
                    ui.horizontal(|ui| {
                        let ok = ui
                            .add_enabled(self.drive_consent_checkbox, egui::Button::new("Enable Drive"))
                            .clicked();
                        let cancel = ui.button("Cancel (stay Dry-run)").clicked();
                        (ok, cancel)
                    })
                    .inner
                });
                let (ok, cancel) = resp.inner;
                if ok {
                    self.drive_consented = true;
                    self.pending_drive_consent = false;
                    self.session_needs_reconnect = true;
                    let _ = self.ensure_session_connected();
                } else if cancel || resp.should_close() {
                    self.pending_drive_consent = false;
                    self.mode = Mode::DryRun;
                    self.pending_text_after_consent = None;
                    self.pending_voice_after_consent = false;
                }
            }

            if let Some(p) = self.pending_confirm.clone() {
                let rem = (p.countdown_s - p.received_at.elapsed().as_secs_f64()).max(0.0);
                let resp = egui::Modal::new(egui::Id::new("approval-modal")).show(ctx, |ui| {
                    ui.heading("Approve sensitive action?");
                    ui.label("Simmy's local deterministic safety gate paused this action:");
                    ui.group(|ui| {
                        ui.monospace(&p.summary);
                    });
                    ui.label(format!("Auto-denies in {:.0}s if not approved.", rem));
                    ui.horizontal(|ui| {
                        let deny = ui.button("Deny (Safe default)").clicked();
                        let approve = ui
                            .add(
                                egui::Button::new(egui::RichText::new("Approve once").color(egui::Color32::WHITE))
                                    .fill(egui::Color32::from_rgb(22, 163, 74)),
                            )
                            .clicked();
                        (approve, deny)
                    })
                    .inner
                });
                let (approve, deny) = resp.inner;
                if approve {
                    submit_confirm_reply(p.confirm_id, true);
                    self.pending_confirm = None;
                    self.push_log(format!("Approved: {}", p.summary));
                } else if deny || resp.should_close() {
                    submit_confirm_reply(p.confirm_id, false);
                    self.pending_confirm = None;
                    self.push_log(format!("Denied: {}", p.summary));
                }
            }
        }
    }

    impl eframe::App for SimmyApp {
        fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
            self.poll_all(ctx);

            // Intercept window close button (Alt+F4 / OS close) -> hide to tray unless explicitly Quitting!
            if ctx.input(|i| i.viewport().close_requested()) && !self.quitting {
                ctx.send_viewport_cmd(egui::ViewportCommand::CancelClose);
                hide_window(self.own_hwnd);
                self.visible = false;
            }

            // While hidden in system tray, do NOT schedule repaints (0% CPU until TrayHost wakes us).
            if !self.visible {
                self.input_focused.store(false, Ordering::Relaxed);
                return;
            }

            self.sync_window_size(ctx);

            // Persist dragged position gently.
            if let Some(rect) = ctx.input(|i| i.viewport().outer_rect) {
                let pos = [rect.min.x, rect.min.y];
                if self.settings.window_pos.map(|p| (p[0] - pos[0]).abs() + (p[1] - pos[1]).abs()).unwrap_or(99.0) > 8.0 {
                    self.settings.window_pos = Some(pos);
                    let _ = settings::save(&self.settings);
                }
            }

            egui::CentralPanel::default()
                .frame(
                    egui::Frame::central_panel(&ctx.style())
                        .inner_margin(egui::Margin::symmetric(12, 8))
                        .stroke(egui::Stroke::new(1.0_f32, egui::Color32::from_rgb(51, 65, 85)))
                        .corner_radius(egui::CornerRadius::same(14)),
                )
                .show(ctx, |ui| {
                    self.draw_floating_bar(ui, ctx);
                    match self.panel {
                        ActivePanel::Compact => {}
                        ActivePanel::Conversation => self.draw_conversation_panel(ui),
                        ActivePanel::Settings => self.draw_settings(ui, ctx),
                        ActivePanel::Onboarding => self.draw_onboarding(ui),
                    }
                });

            self.draw_modals(ctx);

            // When hidden in system tray, do NOT schedule repaints (0% idle CPU!);
            // TrayHost and SessionWorker call ctx.request_repaint() directly on wake.
            if self.visible {
                let repaint = if self.live_on || self.pending_confirm.is_some() {
                    Duration::from_millis(100)
                } else if matches!(self.agent_state, AgentState::Thinking | AgentState::Executing) {
                    Duration::from_millis(200)
                } else if !self.brain_connected {
                    Duration::from_secs(1)
                } else {
                    Duration::from_secs(2)
                };
                ctx.request_repaint_after(repaint);
            }
        }
    }

    impl Drop for SimmyApp {
        fn drop(&mut self) {
            self.worker = None;
            if let Some(ov) = &self.overlay {
                ov.clear();
            }
            if let Some(b) = &mut self.brain {
                let _ = b.kill();
                let _ = b.wait();
            }
        }
    }

    fn has_gemini_key_env() -> bool {
        std::env::var_os("GEMINI_API_KEY").is_some_and(|v| !v.is_empty())
            || std::env::var_os("GOOGLE_API_KEY").is_some_and(|v| !v.is_empty())
    }

    fn brain_is_up(url: &str) -> bool {
        let Some(authority) = url.strip_prefix("ws://") else {
            return false;
        };
        let authority = authority.split('/').next().unwrap_or_default();
        let Ok(addresses) = authority.to_socket_addrs() else {
            return false;
        };
        let addresses: Vec<SocketAddr> = addresses.collect();
        if addresses.is_empty() || addresses.iter().any(|a| !a.ip().is_loopback()) {
            return false;
        }
        addresses
            .into_iter()
            .any(|a| TcpStream::connect_timeout(&a, Duration::from_millis(80)).is_ok())
    }

    fn brain_serve_args(isolated: bool, cfg: &SimmySettings) -> Vec<String> {
        let mut args = Vec::new();
        if isolated {
            args.push("-I".into());
        }
        args.extend([
            "-B".into(),
            "-m".into(),
            "openskydive.cli".into(),
            "serve".into(),
            "--host".into(),
            "127.0.0.1".into(),
            "--provider".into(),
            cfg.planner_spec(),
            "--decider".into(),
            "local".into(),
            "--stt".into(),
            cfg.stt_spec(),
        ]);
        args
    }

    fn local_brain_command(cfg: &SimmySettings) -> Option<(PathBuf, Vec<String>, Option<PathBuf>)> {
        let executable = std::env::current_exe().ok()?;
        // 1. Installed MSI layout: <install>\bin\simmy-desktop.exe -> <install>\brain\python\python.exe
        if let Some(install) = executable.parent().and_then(|p| p.parent()) {
            let bundled = install.join("brain").join("python").join("python.exe");
            if bundled.is_file() {
                return Some((bundled, brain_serve_args(true, cfg), Some(install.to_path_buf())));
            }
        }
        // 2. Source / portable dist layout: walk up ancestors looking for .venv\Scripts\python.exe
        for ancestor in executable.ancestors().skip(1).take(6) {
            let venv = ancestor.join(".venv").join("Scripts").join("python.exe");
            if venv.is_file() {
                return Some((venv, brain_serve_args(false, cfg), Some(ancestor.to_path_buf())));
            }
        }
        if let Ok(cwd) = std::env::current_dir() {
            let venv = cwd.join(".venv").join("Scripts").join("python.exe");
            if venv.is_file() {
                return Some((venv, brain_serve_args(false, cfg), Some(cwd)));
            }
        }
        None
    }
}
