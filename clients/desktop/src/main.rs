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
        self, FocusPolicy, PERMITTED_LIVE_MODELS, PERMITTED_PLANNER_MODELS, SimmySettings, ThemeMode,
    };
    use crate::worker::{
        AgentState, SessionParams, SessionWorker, WorkerCmd, WorkerEvent, submit_confirm_reply,
    };

    const WINDOW_TITLE: &str = "Simmy";
    const BAR_WIDTH: f32 = 620.0;
    const BAR_HEIGHT_IDLE: f32 = 54.0;
    const BAR_HEIGHT_SUBTITLE: f32 = 82.0;
    const DRAWER_HEIGHT: f32 = 340.0;
    const SETTINGS_HEIGHT: f32 = 540.0;
    const ONBOARDING_HEIGHT: f32 = 380.0;
    const MODAL_HEIGHT: f32 = 300.0;
    const BRAIN_URL: &str = "ws://127.0.0.1:8765/v1/session";

    /// Pure monochrome design system (Obsidian Dark & Pure White Light — zero blue accents).
    #[derive(Clone, Copy)]
    struct Palette {
        bg: egui::Color32,
        surface: egui::Color32,
        surface_hover: egui::Color32,
        border: egui::Color32,
        fg: egui::Color32,
        fg_muted: egui::Color32,
        accent_bg: egui::Color32,
        accent_fg: egui::Color32,
        danger_bg: egui::Color32,
        danger_fg: egui::Color32,
    }

    impl Palette {
        fn for_theme(theme: ThemeMode) -> Self {
            match theme {
                ThemeMode::Dark => Self {
                    bg: egui::Color32::from_rgb(11, 11, 12),
                    surface: egui::Color32::from_rgb(20, 20, 22),
                    surface_hover: egui::Color32::from_rgb(32, 32, 36),
                    border: egui::Color32::from_rgb(42, 42, 46),
                    fg: egui::Color32::from_rgb(245, 245, 247),
                    fg_muted: egui::Color32::from_rgb(142, 142, 148),
                    accent_bg: egui::Color32::from_rgb(245, 245, 247),
                    accent_fg: egui::Color32::from_rgb(11, 11, 12),
                    danger_bg: egui::Color32::from_rgb(200, 56, 56),
                    danger_fg: egui::Color32::WHITE,
                },
                ThemeMode::Light => Self {
                    bg: egui::Color32::from_rgb(250, 250, 250),
                    surface: egui::Color32::from_rgb(241, 241, 243),
                    surface_hover: egui::Color32::from_rgb(228, 228, 232),
                    border: egui::Color32::from_rgb(218, 218, 224),
                    fg: egui::Color32::from_rgb(14, 14, 16),
                    fg_muted: egui::Color32::from_rgb(108, 108, 115),
                    accent_bg: egui::Color32::from_rgb(14, 14, 16),
                    accent_fg: egui::Color32::WHITE,
                    danger_bg: egui::Color32::from_rgb(194, 48, 48),
                    danger_fg: egui::Color32::WHITE,
                },
            }
        }
    }

    fn apply_theme(ctx: &egui::Context, theme: ThemeMode) {
        let p = Palette::for_theme(theme);
        let mut v = match theme {
            ThemeMode::Dark => egui::Visuals::dark(),
            ThemeMode::Light => egui::Visuals::light(),
        };
        v.window_fill = p.bg;
        v.panel_fill = p.bg;
        v.extreme_bg_color = p.surface;
        v.faint_bg_color = p.surface;
        v.override_text_color = Some(p.fg);

        v.widgets.noninteractive.bg_fill = p.bg;
        v.widgets.noninteractive.weak_bg_fill = p.surface;
        v.widgets.noninteractive.bg_stroke = egui::Stroke::new(1.0_f32, p.border);
        v.widgets.noninteractive.fg_stroke = egui::Stroke::new(1.0_f32, p.fg);
        v.widgets.noninteractive.corner_radius = egui::CornerRadius::same(8);

        v.widgets.inactive.bg_fill = p.surface;
        v.widgets.inactive.weak_bg_fill = p.surface;
        v.widgets.inactive.bg_stroke = egui::Stroke::new(1.0_f32, p.border);
        v.widgets.inactive.fg_stroke = egui::Stroke::new(1.0_f32, p.fg);
        v.widgets.inactive.corner_radius = egui::CornerRadius::same(8);

        v.widgets.hovered.bg_fill = p.surface_hover;
        v.widgets.hovered.weak_bg_fill = p.surface_hover;
        v.widgets.hovered.bg_stroke = egui::Stroke::new(1.0_f32, p.fg_muted);
        v.widgets.hovered.fg_stroke = egui::Stroke::new(1.0_f32, p.fg);
        v.widgets.hovered.corner_radius = egui::CornerRadius::same(8);

        v.widgets.active.bg_fill = p.accent_bg;
        v.widgets.active.weak_bg_fill = p.accent_bg;
        v.widgets.active.bg_stroke = egui::Stroke::new(1.0_f32, p.accent_bg);
        v.widgets.active.fg_stroke = egui::Stroke::new(1.0_f32, p.accent_fg);
        v.widgets.active.corner_radius = egui::CornerRadius::same(8);

        v.selection.bg_fill = p.surface_hover;
        v.selection.stroke = egui::Stroke::new(1.0_f32, p.fg);
        v.window_corner_radius = egui::CornerRadius::same(14);
        v.window_stroke = egui::Stroke::new(1.0_f32, p.border);
        ctx.set_visuals(v);

        let mut style = (*ctx.style()).clone();
        style.spacing.item_spacing = egui::vec2(7.0, 6.0);
        style.spacing.button_padding = egui::vec2(10.0, 5.0);
        ctx.set_style(style);
    }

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

        let initial_pos = cfg.window_pos.unwrap_or([380.0, 18.0]);
        let initial_h = if !cfg.onboarding_complete {
            ONBOARDING_HEIGHT
        } else {
            BAR_HEIGHT_IDLE
        };
        let initial_theme = cfg.theme;

        let options = eframe::NativeOptions {
            viewport: egui::ViewportBuilder::default()
                .with_title(WINDOW_TITLE)
                .with_inner_size([BAR_WIDTH, initial_h])
                .with_min_inner_size([540.0, BAR_HEIGHT_IDLE])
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
                apply_theme(&cc.egui_ctx, initial_theme);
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

    struct SimmyApp {
        _single: SingleInstance,
        settings: SimmySettings,
        applied_theme: ThemeMode,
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
        mic_on: bool,
        live_error: Option<String>,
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
        last_subtitle_at: Option<Instant>,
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
            let audio_info = format!("{} mic, {} speaker", devs.input_count, devs.output_count);
            let panel = if settings.onboarding_complete {
                ActivePanel::Compact
            } else {
                ActivePanel::Onboarding
            };
            let hotkey_draft = settings.hotkey.clone();
            let mode = settings.default_mode;
            let drive_consented = settings.onboarding_complete && mode == Mode::Drive;
            let applied_theme = settings.theme;
            let mut app = Self {
                _single: single,
                settings,
                applied_theme,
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
                drive_consented,
                panel,
                last_height: if panel == ActivePanel::Onboarding {
                    ONBOARDING_HEIGHT
                } else {
                    BAR_HEIGHT_IDLE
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
                mic_on: false,
                live_error: None,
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
                last_subtitle_at: None,
                logs: VecDeque::new(),
                quitting: false,
            };
            app.ensure_brain();
            app
        }

        fn palette(&self) -> Palette {
            Palette::for_theme(self.settings.theme)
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
                return;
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
                        self.push_log(format!("Starting Gemini brain ({})…", self.settings.planner_spec()));
                    }
                    Err(e) => self.push_log(format!("Could not start local brain: {e}")),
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
            self.live_on = false;
            self.mic_on = false;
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
                self.push_log("Single-App Background mode requires a target app (pick one in Settings).");
                self.panel = ActivePanel::Settings;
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
                    echo_guard: self.settings.echo_guard,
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
            self.live_agent_partial.clear();
            self.live_user_partial.clear();
            if self.settings.live_primary && !self.live_on && self.live_error.is_none() {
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
            if self.settings.focus_policy == FocusPolicy::Automatic && self.last_external_hwnd != 0 {
                restore_foreground(self.last_external_hwnd);
            }
        }

        fn toggle_mic(&mut self) {
            if self.mic_on {
                if let Some(w) = &self.worker {
                    w.send(WorkerCmd::StopMic);
                }
                self.mic_on = false;
                return;
            }
            if !self.settings.voice_enabled {
                self.push_log("Voice is disabled in Settings.");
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
            self.live_error = None;
            let spec = self.settings.live_spec();
            if let Some(w) = &self.worker {
                w.send(WorkerCmd::StartVoice {
                    live_spec: spec,
                    with_mic: true,
                });
            }
        }

        fn enable_drive_control_now(&mut self) {
            self.mode = Mode::Drive;
            self.drive_consented = true;
            self.settings.default_mode = Mode::Drive;
            let _ = settings::save(&self.settings);
            self.session_needs_reconnect = true;
            self.live_on = false;
            self.mic_on = false;
            let _ = self.ensure_session_connected();
        }

        fn hide_to_tray(&mut self) {
            if let Some(w) = &self.worker {
                w.send(WorkerCmd::StopCapture);
            }
            hide_window(self.own_hwnd);
            self.visible = false;
            if self.last_external_hwnd != 0 {
                restore_foreground(self.last_external_hwnd);
            }
        }

        fn quit_cleanly(&mut self, ctx: &egui::Context) {
            self.quitting = true;
            if let Some(w) = &self.worker {
                w.send(WorkerCmd::Shutdown);
            }
            if let Some(ov) = &self.overlay {
                ov.clear();
            }
            ctx.send_viewport_cmd(egui::ViewportCommand::Close);
        }

        fn summon_or_toggle(&mut self, force_show: bool) {
            let currently_visible = if self.own_hwnd != 0 {
                is_window_visible(self.own_hwnd)
            } else {
                self.visible
            };
            if !currently_visible || force_show {
                let fg = foreground_hwnd();
                if fg != 0 && fg != self.own_hwnd {
                    self.last_external_hwnd = fg;
                }
                let focus = self.settings.focus_policy != FocusPolicy::KeepInTarget;
                show_window(self.own_hwnd, focus);
                self.visible = true;
                self.request_input_focus = focus;
            } else {
                self.hide_to_tray();
            }
        }

        fn sync_window_attrs(&mut self, ctx: &egui::Context) {
            if self.applied_theme != self.settings.theme {
                apply_theme(ctx, self.settings.theme);
                self.applied_theme = self.settings.theme;
            }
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
                        if let Some(w) = &self.worker {
                            w.send(WorkerCmd::StopCapture);
                        }
                        self.visible = false;
                        if self.last_external_hwnd != 0 {
                            restore_foreground(self.last_external_hwnd);
                        }
                    }
                    TrayEvent::ToggleVoice => self.toggle_mic(),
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
                    TrayEvent::Quit => self.quit_cleanly(ctx),
                    TrayEvent::HotkeyRegistered(norm) => {
                        self.hotkey_status = format!("Active ({norm})");
                    }
                    TrayEvent::HotkeyConflict { spec, reason } => {
                        self.hotkey_status = format!("Conflict ({spec})");
                        self.push_log(format!("Hotkey conflict: {spec} — {reason}"));
                    }
                }
            }

            // 2. Supervise local Python brain cleanly.
            if let Some(b) = self.brain.as_mut()
                && matches!(b.try_wait(), Ok(Some(_)))
            {
                self.brain = None;
                self.brain_connected = false;
                self.session_connected = false;
                if self.brain_restarts < 5 {
                    self.brain_restarts += 1;
                    self.push_log("Local brain restarted automatically.");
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
                        self.mic_on = false;
                        self.push_log(format!("Disconnected: {why}"));
                    }
                    WorkerEvent::State(st) => {
                        self.agent_state = st;
                    }
                    WorkerEvent::LiveState {
                        on,
                        mic_on,
                        provider,
                        error,
                    } => {
                        self.live_on = on;
                        self.mic_on = mic_on;
                        self.live_error = error.clone();
                        if on {
                            self.push_log(format!("Gemini Live active ({provider})"));
                            if let Some(text) = self.pending_text_after_consent.take()
                                && let Some(w) = &self.worker
                            {
                                w.send(WorkerCmd::SendText(text));
                                if self.settings.focus_policy == FocusPolicy::Automatic
                                    && self.last_external_hwnd != 0
                                {
                                    restore_foreground(self.last_external_hwnd);
                                }
                            }
                        } else if let Some(err) = error {
                            self.push_log(format!("Gemini Live stopped ({err}) — falling back to Flash-Lite."));
                            if let Some(text) = self.pending_text_after_consent.take()
                                && let Some(w) = &self.worker
                            {
                                w.send(WorkerCmd::SendText(text));
                            }
                        }
                    }
                    WorkerEvent::Transcript { role, text, is_final } => {
                        self.last_subtitle_at = Some(Instant::now());
                        if role == "user" {
                            if is_final {
                                self.live_user_partial.clear();
                                self.push_chat("You", text);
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
                        self.last_subtitle_at = Some(Instant::now());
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
                        self.summon_or_toggle(true);
                    }
                    WorkerEvent::UserTakeover => {
                        self.push_log("Paused — you have control.");
                    }
                    WorkerEvent::EmergencyStop => {
                        self.mic_on = false;
                        self.pending_confirm = None;
                        self.live_agent_partial.clear();
                        self.push_log("Stopped.");
                    }
                }
            }

            // Auto-clear stale partial subtitles after 6 s idle so the bar stays clean.
            if !self.is_busy()
                && self
                    .last_subtitle_at
                    .is_some_and(|t| t.elapsed() >= Duration::from_secs(6))
            {
                self.live_agent_partial.clear();
                self.live_user_partial.clear();
                self.last_subtitle_at = None;
            }

            // Auto-deny expired confirmation prompt.
            if let Some(p) = &self.pending_confirm
                && p.received_at.elapsed().as_secs_f64() >= p.countdown_s
            {
                let id = p.confirm_id.clone();
                submit_confirm_reply(id, false);
                self.pending_confirm = None;
                self.push_log("Approval timed out — denied.");
            }
        }

        fn is_busy(&self) -> bool {
            self.mic_on
                || matches!(
                    self.agent_state,
                    AgentState::Listening | AgentState::Thinking | AgentState::Executing
                )
        }

        fn has_subtitle_strip(&self) -> bool {
            let ov_count = self.overlay.as_ref().map(|o| o.active_count()).unwrap_or(0);
            !self.live_agent_partial.is_empty()
                || !self.live_user_partial.is_empty()
                || self.agent_state == AgentState::Paused
                || self.live_error.is_some()
                || ov_count > 0
                || self.mode == Mode::DryRun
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
                ActivePanel::Compact => {
                    if self.has_subtitle_strip() {
                        BAR_HEIGHT_SUBTITLE
                    } else {
                        BAR_HEIGHT_IDLE
                    }
                }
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
            let p = self.palette();
            let busy = self.is_busy();

            ui.horizontal_centered(|ui| {
                // Drag grip
                let grip = ui.add(
                    egui::Label::new(egui::RichText::new("⋮⋮").size(14.0).color(p.fg_muted))
                        .sense(egui::Sense::drag()),
                );
                if grip.drag_started() {
                    ctx.send_viewport_cmd(egui::ViewportCommand::StartDrag);
                }

                // Minimal monochrome status indicator dot
                let dot_color = match self.agent_state {
                    AgentState::Error | AgentState::Disconnected => p.danger_bg,
                    AgentState::Listening | AgentState::Thinking | AgentState::Executing => p.fg,
                    _ => p.fg_muted,
                };
                ui.label(egui::RichText::new("●").size(10.0).color(dot_color))
                    .on_hover_text(format!("Simmy · {}", self.agent_state.label()));

                // Wide clean command / steering input
                let input_w = if busy { 265.0 } else { 320.0 };
                let input_resp = ui.add(
                    egui::TextEdit::singleline(&mut self.draft)
                        .hint_text(if self.mic_on {
                            "Listening… or type to steer"
                        } else {
                            "Ask Simmy anything…"
                        })
                        .margin(egui::Margin::symmetric(10, 6))
                        .desired_width(input_w),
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

                // Primary Mic pill (pure inverted monochrome when listening, with subtle live level!)
                let mic_text = if self.mic_on {
                    let lvl = self.worker.as_ref().map(|w| w.mic_level()).unwrap_or(0.0);
                    if lvl > 0.04 { "● Listening" } else { "Listening" }
                } else {
                    "Mic"
                };
                let mic_btn = if self.mic_on {
                    egui::Button::new(egui::RichText::new(mic_text).color(p.accent_fg).strong()).fill(p.accent_bg)
                } else {
                    egui::Button::new(egui::RichText::new(mic_text).color(p.fg)).fill(p.surface)
                };
                if ui
                    .add(mic_btn)
                    .on_hover_text(if self.mic_on {
                        "Stop voice & screen capture"
                    } else {
                        "Talk live with Simmy (Gemini 3.8 Live)"
                    })
                    .clicked()
                {
                    self.toggle_mic();
                }

                // Stop button — shown ONLY while actively working or listening
                if busy {
                    let stop_btn = egui::Button::new(egui::RichText::new("Stop").color(p.danger_fg).strong())
                        .fill(p.danger_bg);
                    if ui
                        .add(stop_btn)
                        .on_hover_text("Stop immediately (Esc ×2 outside text box)")
                        .clicked()
                        && let Some(w) = &self.worker
                    {
                        w.send(WorkerCmd::StopTask);
                    }
                }

                // Minimal monochrome utility icons: Chat drawer, Settings, Hide, Quit
                let chat_icon = if self.panel == ActivePanel::Conversation {
                    "▴"
                } else {
                    "▾"
                };
                if ui
                    .add(egui::Button::new(egui::RichText::new(chat_icon).color(p.fg)).frame(false))
                    .on_hover_text("Conversation")
                    .clicked()
                {
                    self.panel = if self.panel == ActivePanel::Conversation {
                        ActivePanel::Compact
                    } else {
                        ActivePanel::Conversation
                    };
                }

                if ui
                    .add(
                        egui::Button::new(egui::RichText::new("⚙").color(if self.panel == ActivePanel::Settings {
                            p.fg
                        } else {
                            p.fg_muted
                        }))
                        .frame(false),
                    )
                    .on_hover_text("Settings")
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
                    .add(egui::Button::new(egui::RichText::new("—").color(p.fg_muted)).frame(false))
                    .on_hover_text("Hide to system tray (Ctrl+Shift+Space reopens)")
                    .clicked()
                {
                    self.hide_to_tray();
                }

                if ui
                    .add(egui::Button::new(egui::RichText::new("×").size(15.0).color(p.fg_muted)).frame(false))
                    .on_hover_text("Quit Simmy and stop screen capture")
                    .clicked()
                {
                    self.quit_cleanly(ctx);
                }
            });

            // Conditional ultra-clean 1-line subtitle strip ONLY when active/needed
            if self.panel == ActivePanel::Compact && self.has_subtitle_strip() {
                ui.add_space(4.0);
                ui.horizontal(|ui| {
                    if !self.live_agent_partial.is_empty() {
                        let snippet: String = self.live_agent_partial.chars().take(88).collect();
                        ui.label(egui::RichText::new(snippet).small().color(p.fg));
                    } else if !self.live_user_partial.is_empty() {
                        let snippet: String = self.live_user_partial.chars().take(88).collect();
                        ui.label(egui::RichText::new(snippet).small().color(p.fg_muted));
                    } else if let Some(err) = &self.live_error {
                        let snippet: String = err.chars().take(88).collect();
                        ui.label(egui::RichText::new(snippet).small().color(p.fg_muted));
                    } else if self.agent_state == AgentState::Paused {
                        ui.label(egui::RichText::new("Paused").small().color(p.fg_muted));
                        if ui.small_button("Resume").clicked()
                            && let Some(w) = &self.worker
                        {
                            w.send(WorkerCmd::Resume);
                        }
                    } else if self.mode == Mode::DryRun {
                        ui.label(
                            egui::RichText::new("Preview mode — actions are simulated.")
                                .small()
                                .color(p.fg_muted),
                        );
                        if ui.small_button("Enable Control").clicked() {
                            self.enable_drive_control_now();
                        }
                    }

                    let ov_count = self.overlay.as_ref().map(|o| o.active_count()).unwrap_or(0);
                    if ov_count > 0 {
                        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                            if ui.small_button("Clear overlay").clicked() {
                                if let Some(w) = &self.worker {
                                    w.send(WorkerCmd::ClearOverlays);
                                } else if let Some(ov) = &self.overlay {
                                    ov.clear();
                                }
                            }
                        });
                    }
                });
            }
        }

        fn draw_conversation_panel(&mut self, ui: &mut egui::Ui) {
            let p = self.palette();
            ui.add_space(6.0);
            ui.separator();
            ui.add_space(4.0);

            ui.horizontal(|ui| {
                let mode_text = match self.mode {
                    Mode::Drive => "Control active",
                    Mode::Guide => "Guide only",
                    Mode::Background => "Single-app background",
                    Mode::DryRun => "Preview only",
                };
                ui.label(egui::RichText::new(mode_text).small().color(p.fg_muted));
                if self.mode != Mode::Drive && ui.small_button("Allow Control").clicked() {
                    self.enable_drive_control_now();
                }
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    if !self.chat.is_empty() && ui.small_button("Clear").clicked() {
                        self.chat.clear();
                    }
                });
            });

            ui.add_space(4.0);
            egui::ScrollArea::vertical()
                .id_salt("chat-scroll")
                .stick_to_bottom(true)
                .max_height(235.0)
                .show(ui, |ui| {
                    if self.chat.is_empty() && self.live_agent_partial.is_empty() {
                        ui.add_space(28.0);
                        ui.vertical_centered(|ui| {
                            ui.label(
                                egui::RichText::new("Type above or click Mic to talk to Simmy.")
                                    .color(p.fg_muted),
                            );
                        });
                    } else {
                        for entry in &self.chat {
                            let is_simmy = entry.role.starts_with("Simmy");
                            egui::Frame::new()
                                .fill(if is_simmy { p.surface } else { egui::Color32::TRANSPARENT })
                                .corner_radius(egui::CornerRadius::same(8))
                                .inner_margin(egui::Margin::symmetric(10, 6))
                                .show(ui, |ui| {
                                    ui.set_width(ui.available_width());
                                    ui.label(egui::RichText::new(&entry.role).small().color(p.fg_muted));
                                    ui.label(egui::RichText::new(&entry.text).color(p.fg));
                                });
                            ui.add_space(4.0);
                        }
                        if !self.live_agent_partial.is_empty() {
                            egui::Frame::new()
                                .fill(p.surface)
                                .corner_radius(egui::CornerRadius::same(8))
                                .inner_margin(egui::Margin::symmetric(10, 6))
                                .show(ui, |ui| {
                                    ui.set_width(ui.available_width());
                                    ui.label(egui::RichText::new("Simmy").small().color(p.fg_muted));
                                    ui.label(egui::RichText::new(&self.live_agent_partial).color(p.fg));
                                });
                        }
                    }
                });
        }

        fn draw_onboarding(&mut self, ui: &mut egui::Ui) {
            let p = self.palette();
            ui.add_space(8.0);
            ui.separator();
            ui.add_space(10.0);

            ui.label(egui::RichText::new("Welcome to Simmy").size(20.0).strong().color(p.fg));
            ui.label(
                egui::RichText::new("Real-time Google Gemini 3.8 Live assistant for Windows (Free Tier · ₹0).")
                    .color(p.fg_muted),
            );
            ui.add_space(12.0);

            egui::Frame::new()
                .fill(p.surface)
                .stroke(egui::Stroke::new(1.0_f32, p.border))
                .corner_radius(egui::CornerRadius::same(10))
                .inner_margin(egui::Margin::symmetric(14, 10))
                .show(ui, |ui| {
                    ui.set_width(ui.available_width());
                    let key_label = if self.has_gemini_key {
                        "✓  Gemini API key detected (stored in environment only)"
                    } else {
                        "✕  GEMINI_API_KEY not found in Windows environment"
                    };
                    ui.label(egui::RichText::new(key_label).color(if self.has_gemini_key {
                        p.fg
                    } else {
                        p.danger_bg
                    }));
                    ui.label(
                        egui::RichText::new(format!("✓  Global shortcut: {} ({})", self.settings.hotkey, self.hotkey_status))
                            .color(p.fg),
                    );
                    ui.label(
                        egui::RichText::new(format!(
                            "✓  Audio: {} · Brain: {}",
                            self.audio_info,
                            if self.brain_connected { "Ready" } else { "Starting…" }
                        ))
                        .color(p.fg),
                    );
                });

            ui.add_space(10.0);
            ui.label(
                egui::RichText::new(
                    "Screenshots & optional voice go only to Google Gemini Free Tier (Google may use Free Tier data to improve its products). Password fields are never read. Press Esc twice anytime to stop immediately.",
                )
                .small()
                .color(p.fg_muted),
            );

            ui.add_space(14.0);
            ui.horizontal(|ui| {
                let primary = egui::Button::new(
                    egui::RichText::new("Allow Desktop Control & Start")
                        .color(p.accent_fg)
                        .strong(),
                )
                .fill(p.accent_bg);
                if ui.add(primary).clicked() {
                    self.settings.onboarding_complete = true;
                    self.settings.default_mode = Mode::Drive;
                    self.mode = Mode::Drive;
                    self.drive_consented = true;
                    let _ = settings::save(&self.settings);
                    self.panel = ActivePanel::Compact;
                    self.session_needs_reconnect = true;
                    let _ = self.ensure_session_connected();
                    self.request_input_focus = true;
                }

                if ui.button("Guide Mode Only").clicked() {
                    self.settings.onboarding_complete = true;
                    self.settings.default_mode = Mode::Guide;
                    self.mode = Mode::Guide;
                    self.drive_consented = false;
                    let _ = settings::save(&self.settings);
                    self.panel = ActivePanel::Compact;
                    self.session_needs_reconnect = true;
                    let _ = self.ensure_session_connected();
                    self.request_input_focus = true;
                }
            });
        }

        fn draw_settings(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
            let p = self.palette();
            ui.add_space(6.0);
            ui.separator();
            ui.add_space(4.0);

            egui::ScrollArea::vertical().max_height(460.0).show(ui, |ui| {
                // 1. Desktop Control & Mode
                ui.label(egui::RichText::new("Desktop Control").strong().color(p.fg));
                ui.horizontal(|ui| {
                    ui.label("Mode:");
                    let prev = self.mode;
                    egui::ComboBox::from_id_salt("settings-mode")
                        .selected_text(match self.mode {
                            Mode::Drive => "Control (real mouse, keyboard & apps)",
                            Mode::Guide => "Guide (screen annotations only)",
                            Mode::Background => "Single App (background UI Automation)",
                            Mode::DryRun => "Preview (dry run, no actions)",
                        })
                        .width(290.0)
                        .show_ui(ui, |ui| {
                            ui.selectable_value(&mut self.mode, Mode::Drive, "Control (real mouse, keyboard & apps)");
                            ui.selectable_value(&mut self.mode, Mode::Guide, "Guide (screen annotations only)");
                            ui.selectable_value(
                                &mut self.mode,
                                Mode::Background,
                                "Single App (background UI Automation)",
                            );
                            ui.selectable_value(&mut self.mode, Mode::DryRun, "Preview (dry run, no actions)");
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
                });

                if ui
                    .checkbox(&mut self.settings.private_scope, "Restrict Simmy to a single private app")
                    .changed()
                {
                    let _ = settings::save(&self.settings);
                    self.session_needs_reconnect = true;
                    let _ = self.ensure_session_connected();
                }
                if self.settings.private_scope || self.mode == Mode::Background {
                    ui.horizontal(|ui| {
                        ui.label("Target app:");
                        let prev_app = self.settings.target_app.clone();
                        egui::ComboBox::from_id_salt("settings-target-app")
                            .selected_text(if self.settings.target_app.is_empty() {
                                "Select app…"
                            } else {
                                &self.settings.target_app
                            })
                            .width(200.0)
                            .show_ui(ui, |ui| {
                                for app in &self.visible_apps {
                                    ui.selectable_value(&mut self.settings.target_app, app.clone(), app);
                                }
                            });
                        if ui.small_button("Refresh").clicked() {
                            self.visible_apps = visible_app_names();
                        }
                        if self.settings.target_app != prev_app {
                            let _ = settings::save(&self.settings);
                            self.session_needs_reconnect = true;
                            let _ = self.ensure_session_connected();
                        }
                    });
                }

                ui.horizontal(|ui| {
                    ui.label("Focus:");
                    let old_fp = self.settings.focus_policy;
                    egui::ComboBox::from_id_salt("focus-policy")
                        .selected_text(self.settings.focus_policy.label())
                        .width(260.0)
                        .show_ui(ui, |ui| {
                            ui.selectable_value(
                                &mut self.settings.focus_policy,
                                FocusPolicy::Automatic,
                                FocusPolicy::Automatic.label(),
                            );
                            ui.selectable_value(
                                &mut self.settings.focus_policy,
                                FocusPolicy::KeepInSimmy,
                                FocusPolicy::KeepInSimmy.label(),
                            );
                            ui.selectable_value(
                                &mut self.settings.focus_policy,
                                FocusPolicy::KeepInTarget,
                                FocusPolicy::KeepInTarget.label(),
                            );
                        });
                    if self.settings.focus_policy != old_fp {
                        let _ = settings::save(&self.settings);
                    }

                    ui.label("Speed:");
                    let old_sp = self.settings.action_speed;
                    egui::ComboBox::from_id_salt("action-speed")
                        .selected_text(format!("{:?}", self.settings.action_speed))
                        .width(105.0)
                        .show_ui(ui, |ui| {
                            ui.selectable_value(&mut self.settings.action_speed, ActionSpeed::Deliberate, "Deliberate");
                            ui.selectable_value(&mut self.settings.action_speed, ActionSpeed::Balanced, "Balanced");
                            ui.selectable_value(&mut self.settings.action_speed, ActionSpeed::Fast, "Fast");
                        });
                    if self.settings.action_speed != old_sp {
                        let _ = settings::save(&self.settings);
                        self.session_needs_reconnect = true;
                    }
                });

                if ui
                    .checkbox(
                        &mut self.settings.auto_resume_on_idle,
                        "Auto-resume readiness after 3 s idle following manual takeover",
                    )
                    .changed()
                {
                    let _ = settings::save(&self.settings);
                    self.session_needs_reconnect = true;
                }

                ui.add_space(6.0);
                ui.separator();
                ui.add_space(4.0);

                // 2. Voice & Echo Guard
                ui.label(egui::RichText::new("Voice & Audio").strong().color(p.fg));
                if ui
                    .checkbox(&mut self.settings.voice_enabled, format!("Enable microphone ({})", self.audio_info))
                    .changed()
                {
                    let _ = settings::save(&self.settings);
                }
                if ui
                    .checkbox(
                        &mut self.settings.echo_guard,
                        "Speaker Echo Guard (recommended on laptop speakers — turn off on headphones)",
                    )
                    .changed()
                {
                    let _ = settings::save(&self.settings);
                    if let Some(w) = &self.worker {
                        w.send(WorkerCmd::SetEchoGuard(self.settings.echo_guard));
                    }
                }

                ui.add_space(6.0);
                ui.separator();
                ui.add_space(4.0);

                // 3. Appearance & Overlays
                ui.label(egui::RichText::new("Appearance & Overlays").strong().color(p.fg));
                ui.horizontal(|ui| {
                    ui.label("Theme:");
                    for theme in [ThemeMode::Dark, ThemeMode::Light] {
                        let selected = self.settings.theme == theme;
                        let btn = if selected {
                            egui::Button::new(egui::RichText::new(theme.label()).color(p.accent_fg).strong())
                                .fill(p.accent_bg)
                        } else {
                            egui::Button::new(egui::RichText::new(theme.label()).color(p.fg)).fill(p.surface)
                        };
                        if ui.add(btn).clicked() && !selected {
                            self.settings.theme = theme;
                            let _ = settings::save(&self.settings);
                            apply_theme(ctx, theme);
                            self.applied_theme = theme;
                        }
                    }
                });
                ui.horizontal(|ui| {
                    if ui
                        .checkbox(&mut self.settings.overlays_enabled, "Screen overlays")
                        .changed()
                    {
                        let _ = settings::save(&self.settings);
                        if let Some(w) = &self.worker {
                            w.send(WorkerCmd::SetOverlaysPaused(!self.settings.overlays_enabled));
                        }
                        self.session_needs_reconnect = true;
                    }
                    ui.label("Fade (s):");
                    if ui.add(egui::Slider::new(&mut self.settings.overlay_ttl_s, 1.5..=20.0)).changed() {
                        let _ = settings::save(&self.settings);
                    }
                    if ui.small_button("Test").clicked()
                        && let Some(ov) = &self.overlay
                    {
                        let _ = ov.apply(OverlayOp::Add(OverlayItem {
                            id: Some("simmy_test_box".into()),
                            shape: OverlayShape::Box {
                                rect: [140.0, 140.0, 300.0, 84.0],
                            },
                            color: [245, 245, 247, 235],
                            width: 2.5,
                            label: Some("Simmy overlay".into()),
                            keep: false,
                            ttl_ms: 3500,
                        }));
                    }
                });

                ui.add_space(6.0);
                ui.separator();
                ui.add_space(4.0);

                // 4. Models (Google Gemini Free Tier only)
                ui.label(egui::RichText::new("Google Gemini Models (Free Tier · ₹0)").strong().color(p.fg));
                if ui
                    .checkbox(
                        &mut self.settings.live_primary,
                        "Use Gemini 3.8 Live as primary real-time engine",
                    )
                    .changed()
                {
                    let _ = settings::save(&self.settings);
                }
                ui.horizontal(|ui| {
                    ui.label("Live:");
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

                    ui.label("Grounder:");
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

                ui.add_space(6.0);
                ui.separator();
                ui.add_space(4.0);

                // 5. Shortcut & Startup
                ui.label(egui::RichText::new("Shortcut & Startup").strong().color(p.fg));
                ui.horizontal(|ui| {
                    ui.label("Global shortcut:");
                    ui.add(egui::TextEdit::singleline(&mut self.hotkey_draft).desired_width(160.0));
                    if ui.button("Apply").clicked() {
                        self.settings.hotkey = self.hotkey_draft.trim().to_string();
                        if let Some(t) = &self.tray {
                            t.set_hotkey(&self.settings.hotkey);
                        }
                        let _ = settings::save(&self.settings);
                    }
                    ui.label(egui::RichText::new(&self.hotkey_status).small().color(p.fg_muted));
                });
                if ui
                    .checkbox(&mut self.settings.autostart_on_login, "Start minimized at Windows login")
                    .changed()
                    && let Ok(exe) = std::env::current_exe()
                {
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

                ui.add_space(6.0);
                ui.separator();
                ui.add_space(4.0);

                // 6. Custom Instructions & App Notes
                ui.label(egui::RichText::new("Custom Instructions & Memory").strong().color(p.fg));
                ui.add(
                    egui::TextEdit::multiline(&mut self.settings.custom_instructions)
                        .hint_text("e.g. Keep spoken replies concise. Prefer Chrome for web searches.")
                        .desired_rows(2)
                        .desired_width(f32::INFINITY),
                );
                ui.horizontal(|ui| {
                    if ui.button("Save instructions").clicked() {
                        let _ = settings::save(&self.settings);
                        if let Some(w) = &self.worker {
                            w.send(WorkerCmd::UpdateMemory(self.settings.custom_instructions.clone()));
                        }
                        self.settings_status = "Saved.".into();
                    }
                    if ui.button("Clear memory").clicked() {
                        self.settings.custom_instructions.clear();
                        self.chat.clear();
                        let _ = settings::save(&self.settings);
                        if let Some(w) = &self.worker {
                            w.send(WorkerCmd::UpdateMemory(String::new()));
                        }
                        self.settings_status = "Cleared.".into();
                    }
                    if !self.settings_status.is_empty() {
                        ui.label(egui::RichText::new(&self.settings_status).small().color(p.fg_muted));
                    }
                });

                ui.add_space(4.0);
                ui.horizontal(|ui| {
                    ui.add(egui::TextEdit::singleline(&mut self.note_app_draft).desired_width(105.0).hint_text("app"));
                    ui.add(
                        egui::TextEdit::singleline(&mut self.note_text_draft)
                            .desired_width(240.0)
                            .hint_text("Private app note…"),
                    );
                    if ui.small_button("Save").clicked() {
                        let app = self.note_app_draft.trim().to_string();
                        let note = self.note_text_draft.trim().to_string();
                        self.note_status = match app_notes::command(&["set".into(), app.clone(), note]) {
                            Ok(()) => format!("Saved note for {app}."),
                            Err(e) => e,
                        };
                    }
                    if ui.small_button("Remove").clicked() {
                        let app = self.note_app_draft.trim().to_string();
                        self.note_status = match app_notes::command(&["remove".into(), app.clone()]) {
                            Ok(()) => format!("Removed note for {app}."),
                            Err(e) => e,
                        };
                    }
                });
                if !self.note_status.is_empty() {
                    ui.label(egui::RichText::new(&self.note_status).small().color(p.fg_muted));
                }

                ui.add_space(6.0);
                ui.separator();
                ui.add_space(4.0);

                // 7. Advanced & Diagnostics (collapsed by default — zero clutter!)
                egui::CollapsingHeader::new("Diagnostics & Logs").show(ui, |ui| {
                    ui.horizontal(|ui| {
                        if ui.small_button("Restart brain").clicked() {
                            self.restart_brain();
                        }
                        if ui.small_button("Run onboarding").clicked() {
                            self.panel = ActivePanel::Onboarding;
                        }
                        if ui.small_button("Quit Simmy").clicked() {
                            self.quit_cleanly(ctx);
                        }
                    });
                    ui.add_space(4.0);
                    egui::ScrollArea::vertical()
                        .id_salt("diag-log-scroll")
                        .stick_to_bottom(true)
                        .max_height(110.0)
                        .show(ui, |ui| {
                            for line in &self.logs {
                                ui.monospace(egui::RichText::new(line).small().color(p.fg_muted));
                            }
                        });
                });
            });
        }

        fn draw_modals(&mut self, ctx: &egui::Context) {
            let p = self.palette();
            if self.pending_drive_consent {
                let resp = egui::Modal::new(egui::Id::new("drive-consent-modal")).show(ctx, |ui| {
                    ui.label(egui::RichText::new("Allow Desktop Control?").size(16.0).strong().color(p.fg));
                    ui.add_space(4.0);
                    ui.label(
                        egui::RichText::new(
                            "Simmy will move your mouse, type, and open apps via Windows SendInput.",
                        )
                        .color(p.fg_muted),
                    );
                    ui.label(
                        egui::RichText::new(
                            "• Touching your mouse or keyboard interrupts Simmy immediately.\n• Press Esc twice anytime to stop everything.\n• Sensitive actions pause for your approval.",
                        )
                        .small()
                        .color(p.fg_muted),
                    );
                    ui.add_space(8.0);
                    ui.checkbox(&mut self.drive_consent_checkbox, "I allow Simmy to control my desktop.");
                    ui.add_space(8.0);
                    ui.horizontal(|ui| {
                        let ok = ui
                            .add_enabled(
                                self.drive_consent_checkbox,
                                egui::Button::new(egui::RichText::new("Allow Control").color(p.accent_fg).strong())
                                    .fill(p.accent_bg),
                            )
                            .clicked();
                        let cancel = ui.button("Cancel").clicked();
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
                    self.mode = Mode::Guide;
                    self.settings.default_mode = Mode::Guide;
                    let _ = settings::save(&self.settings);
                    self.pending_text_after_consent = None;
                    self.pending_voice_after_consent = false;
                }
            }

            if let Some(pend) = self.pending_confirm.clone() {
                let rem = (pend.countdown_s - pend.received_at.elapsed().as_secs_f64()).max(0.0);
                let resp = egui::Modal::new(egui::Id::new("approval-modal")).show(ctx, |ui| {
                    ui.label(egui::RichText::new("Approve action?").size(16.0).strong().color(p.fg));
                    ui.add_space(4.0);
                    egui::Frame::new()
                        .fill(p.surface)
                        .stroke(egui::Stroke::new(1.0_f32, p.border))
                        .corner_radius(egui::CornerRadius::same(8))
                        .inner_margin(egui::Margin::symmetric(10, 8))
                        .show(ui, |ui| {
                            ui.monospace(egui::RichText::new(&pend.summary).color(p.fg));
                        });
                    ui.add_space(4.0);
                    ui.label(
                        egui::RichText::new(format!("Auto-denies in {:.0}s.", rem))
                            .small()
                            .color(p.fg_muted),
                    );
                    ui.add_space(8.0);
                    ui.horizontal(|ui| {
                        let approve = ui
                            .add(
                                egui::Button::new(egui::RichText::new("Approve once").color(p.accent_fg).strong())
                                    .fill(p.accent_bg),
                            )
                            .clicked();
                        let deny = ui.button("Deny").clicked();
                        (approve, deny)
                    })
                    .inner
                });
                let (approve, deny) = resp.inner;
                if approve {
                    submit_confirm_reply(pend.confirm_id, true);
                    self.pending_confirm = None;
                    self.push_log(format!("Approved: {}", pend.summary));
                } else if deny || resp.should_close() {
                    submit_confirm_reply(pend.confirm_id, false);
                    self.pending_confirm = None;
                    self.push_log(format!("Denied: {}", pend.summary));
                }
            }
        }
    }

    impl eframe::App for SimmyApp {
        fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
            self.poll_all(ctx);

            // OS close (Alt+F4 / taskbar close) quits cleanly and releases screen capture immediately!
            if ctx.input(|i| i.viewport().close_requested()) && !self.quitting {
                self.quitting = true;
                if let Some(w) = &self.worker {
                    w.send(WorkerCmd::Shutdown);
                }
                if let Some(ov) = &self.overlay {
                    ov.clear();
                }
            }

            if !self.visible {
                self.input_focused.store(false, Ordering::Relaxed);
                return;
            }

            self.sync_window_size(ctx);

            if let Some(rect) = ctx.input(|i| i.viewport().outer_rect) {
                let pos = [rect.min.x, rect.min.y];
                if self
                    .settings
                    .window_pos
                    .map(|p| (p[0] - pos[0]).abs() + (p[1] - pos[1]).abs())
                    .unwrap_or(99.0)
                    > 8.0
                {
                    self.settings.window_pos = Some(pos);
                    let _ = settings::save(&self.settings);
                }
            }

            let p = self.palette();
            egui::CentralPanel::default()
                .frame(
                    egui::Frame::central_panel(&ctx.style())
                        .fill(p.bg)
                        .inner_margin(egui::Margin::symmetric(12, 9))
                        .stroke(egui::Stroke::new(1.0_f32, p.border))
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

            if self.visible {
                let repaint = if self.is_busy() || self.pending_confirm.is_some() {
                    Duration::from_millis(100)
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
        if let Some(install) = executable.parent().and_then(|p| p.parent()) {
            let bundled = install.join("brain").join("python").join("python.exe");
            if bundled.is_file() {
                return Some((bundled, brain_serve_args(true, cfg), Some(install.to_path_buf())));
            }
        }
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
