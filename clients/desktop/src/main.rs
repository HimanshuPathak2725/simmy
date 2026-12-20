#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]

mod settings;
#[cfg(windows)]
mod ui_kit;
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

    use eframe::egui::{self, Color32, CornerRadius, FontId, Pos2, Rect, Sense, Stroke, StrokeKind, vec2};
    use openskydive_client_core::draw::{OverlayItem, OverlayOp, OverlayShape};
    use openskydive_client_core::plan::ActionSpeed;
    use openskydive_client_core::protocol::Mode;
    use openskydive_windows::app_notes;
    use openskydive_windows::win::audio::audio_devices;
    use openskydive_windows::win::overlay::{OverlayHandle, OverlayHost};
    use openskydive_windows::win::shell::{
        BrainJob, SingleInstance, TrayEvent, TrayHost, apply_luxury_window_chrome, exclude_hwnd_from_capture,
        find_own_window, foreground_hwnd, hide_window, is_login_autostart_enabled, is_window_visible,
        restore_foreground, set_login_autostart, set_window_noactivate, show_window,
    };
    use openskydive_windows::win::visible_app_names;

    use crate::settings::{
        self, FocusPolicy, PERMITTED_LIVE_MODELS, PERMITTED_PLANNER_MODELS, SimmySettings, ThemeMode,
    };
    use crate::ui_kit::{
        BotMood, Palette, action_status_pill, apply_luxury_theme, cooldown_pill, ghost_pill_button, hairline,
        icon_button, inset_card, install_luxury_fonts, mac_segmented, mac_toggle, paint_chat_icon, paint_close_icon,
        paint_mic_icon, paint_minus_icon, paint_simmy_bot, paint_sliders_icon, paint_stop_icon, paint_waveform,
        palette_command_row, primary_pill_button, semibold, setting_row, simmy_viewport_icon,
    };
    use crate::worker::{
        AgentState, SessionParams, SessionWorker, WorkerCmd, WorkerEvent, submit_confirm_reply,
    };

    const WINDOW_TITLE: &str = "Simmy";
    const BAR_WIDTH: f32 = 640.0;
    const BAR_HEIGHT_IDLE: f32 = 58.0;
    const BAR_HEIGHT_SUBTITLE: f32 = 86.0;
    const PALETTE_HEIGHT: f32 = 278.0;
    const DRAWER_HEIGHT: f32 = 360.0;
    const SETTINGS_HEIGHT: f32 = 528.0;
    const ONBOARDING_HEIGHT: f32 = 442.0;
    const MODAL_HEIGHT: f32 = 310.0;
    const BRAIN_URL: &str = "ws://127.0.0.1:8765/v1/session";

    #[derive(Clone, Copy)]
    struct SlashCommand {
        name: &'static str,
        description: &'static str,
        prompt: Option<&'static str>,
    }

    const SLASH_COMMANDS: &[SlashCommand] = &[
        SlashCommand {
            name: "/tile",
            description: "Tile side by side",
            prompt: Some("List my open windows and snap the top two side by side (left and right)."),
        },
        SlashCommand {
            name: "/screen",
            description: "Explain this screen",
            prompt: Some("Look at my current screen and summarize what I'm looking at and the most helpful next step."),
        },
        SlashCommand {
            name: "/clipboard",
            description: "Polish clipboard",
            prompt: Some("Read my clipboard, improve its clarity/grammar, copy the polished version back to my clipboard, and tell me what you changed."),
        },
        SlashCommand {
            name: "/guide",
            description: "Teach me this app",
            prompt: Some("Using screen overlays (annotate_screen), highlight the main controls on this app and explain how to use it without clicking anything."),
        },
        SlashCommand {
            name: "/find",
            description: "Find recent files",
            prompt: Some("Search my Desktop, Documents, and Downloads for my most recent files and list them."),
        },
        SlashCommand {
            name: "/health",
            description: "PC health & lag check",
            prompt: Some("Check my system battery, RAM usage, and top memory-using apps, and tell me if anything is slowing my PC down."),
        },
        SlashCommand {
            name: "/media",
            description: "Play / Pause media",
            prompt: Some("Toggle play/pause on my media right now."),
        },
        SlashCommand {
            name: "/clear",
            description: "Clear overlays & chat",
            prompt: None,
        },
    ];

    #[derive(Clone, Copy, PartialEq, Eq)]
    enum ActivePanel {
        Compact,
        Conversation,
        Settings,
        Onboarding,
    }

    #[derive(Clone, Copy, PartialEq, Eq)]
    enum SettingsTab {
        General,
        Voice,
        Models,
        Memory,
        System,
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
        let initial_panel_arg = args
            .windows(2)
            .find(|w| w[0] == "--open-panel")
            .map(|w| w[1].to_ascii_lowercase());

        let mut cfg = settings::load();
        if force_onboarding {
            cfg.onboarding_complete = false;
        }
        cfg.autostart_on_login = is_login_autostart_enabled();

        let tray = TrayHost::start(&cfg.hotkey).ok();
        let overlay_host = OverlayHost::start().ok();
        let overlay_handle = overlay_host.as_ref().map(|h| h.handle());

        let initial_panel = match initial_panel_arg.as_deref() {
            Some("settings") => ActivePanel::Settings,
            Some("chat") => ActivePanel::Conversation,
            Some("onboarding") => ActivePanel::Onboarding,
            _ if !cfg.onboarding_complete => ActivePanel::Onboarding,
            _ => ActivePanel::Compact,
        };
        let initial_pos = cfg.window_pos.unwrap_or([440.0, 20.0]);
        let initial_h = match initial_panel {
            ActivePanel::Compact => BAR_HEIGHT_IDLE,
            ActivePanel::Conversation => DRAWER_HEIGHT,
            ActivePanel::Settings => SETTINGS_HEIGHT,
            ActivePanel::Onboarding => ONBOARDING_HEIGHT,
        };
        let initial_theme = cfg.theme;

        let options = eframe::NativeOptions {
            viewport: egui::ViewportBuilder::default()
                .with_title(WINDOW_TITLE)
                .with_icon(simmy_viewport_icon())
                .with_inner_size([BAR_WIDTH, initial_h])
                .with_min_inner_size([560.0, BAR_HEIGHT_IDLE])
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
                install_luxury_fonts(&cc.egui_ctx);
                apply_luxury_theme(&cc.egui_ctx, initial_theme);
                Ok(Box::new(SimmyApp::new(
                    single,
                    cfg,
                    tray,
                    overlay_host,
                    overlay_handle,
                    start_minimized,
                    initial_panel,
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
        settings_tab: SettingsTab,
        last_height: f32,
        own_hwnd: isize,
        own_hwnd_shared: Arc<std::sync::atomic::AtomicIsize>,
        tray_bound: bool,
        capture_excluded: bool,
        chrome_applied_theme: Option<ThemeMode>,
        last_external_hwnd: isize,
        visible: bool,
        request_input_focus: bool,
        input_focused: Arc<AtomicBool>,

        draft: String,
        palette_selected: usize,
        last_palette_query: String,
        action_status: String,
        cooldown_until: Option<(Instant, String)>,
        hotkey_draft: String,
        hotkey_status: String,
        note_app_draft: String,
        note_text_draft: String,
        note_status: String,
        settings_status: String,

        mode: Mode,
        agent_state: AgentState,
        happy_until: Option<Instant>,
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
        #[allow(clippy::too_many_arguments)]
        fn new(
            single: SingleInstance,
            settings: SimmySettings,
            tray: Option<TrayHost>,
            overlay_host: Option<OverlayHost>,
            overlay: Option<OverlayHandle>,
            start_minimized: bool,
            panel: ActivePanel,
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
            let audio_info = format!("{} mic · {} speaker", devs.input_count, devs.output_count);
            let hotkey_draft = settings.hotkey.clone();
            let mode = settings.default_mode;
            let drive_consented = settings.onboarding_complete && mode == Mode::Drive;
            let applied_theme = settings.theme;
            let last_height = match panel {
                ActivePanel::Compact => BAR_HEIGHT_IDLE,
                ActivePanel::Conversation => DRAWER_HEIGHT,
                ActivePanel::Settings => SETTINGS_HEIGHT,
                ActivePanel::Onboarding => ONBOARDING_HEIGHT,
            };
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
                settings_tab: SettingsTab::General,
                last_height,
                own_hwnd: 0,
                own_hwnd_shared,
                tray_bound: false,
                capture_excluded: false,
                chrome_applied_theme: None,
                last_external_hwnd: 0,
                visible: !start_minimized,
                request_input_focus: !start_minimized && panel == ActivePanel::Compact,
                input_focused,
                draft: String::new(),
                palette_selected: 0,
                last_palette_query: String::new(),
                action_status: String::new(),
                cooldown_until: None,
                hotkey_draft,
                hotkey_status: "Active".into(),
                note_app_draft: "notepad".into(),
                note_text_draft: String::new(),
                note_status: String::new(),
                settings_status: String::new(),
                mode,
                agent_state: AgentState::Disconnected,
                happy_until: None,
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
                self.settings_tab = SettingsTab::General;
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
            if let Some(&cmd) = SLASH_COMMANDS
                .iter()
                .find(|c| c.name.eq_ignore_ascii_case(&trimmed))
            {
                self.run_slash_command(cmd);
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
                self.settings_tab = SettingsTab::Voice;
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
                apply_luxury_theme(ctx, self.settings.theme);
                self.applied_theme = self.settings.theme;
            }
            if self.own_hwnd == 0
                && let Some(h) = find_own_window(WINDOW_TITLE)
            {
                self.own_hwnd = h;
                self.own_hwnd_shared.store(h, Ordering::Relaxed);
            }
            if self.own_hwnd != 0 && self.chrome_applied_theme != Some(self.settings.theme) {
                apply_luxury_window_chrome(self.own_hwnd, self.settings.theme == ThemeMode::Dark);
                self.chrome_applied_theme = Some(self.settings.theme);
            }
            if self.own_hwnd != 0 && !self.tray_bound {
                if let Some(t) = &self.tray {
                    let ctx_c = ctx.clone();
                    t.bind_target_window(self.own_hwnd, Box::new(move || ctx_c.request_repaint()));
                    self.tray_bound = true;
                }
            }
            if self.own_hwnd != 0 && !self.capture_excluded {
                if std::env::var_os("SIMMY_ALLOW_CAPTURE_TEST").is_none() {
                    self.capture_excluded = exclude_hwnd_from_capture(self.own_hwnd);
                } else {
                    self.capture_excluded = true;
                }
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
                        self.hotkey_status = norm;
                    }
                    TrayEvent::HotkeyConflict { spec, reason } => {
                        self.hotkey_status = format!("Conflict ({spec})");
                        self.push_log(format!("Hotkey conflict: {spec} — {reason}"));
                    }
                }
            }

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
                        self.action_status.clear();
                        self.happy_until = None;
                        self.push_log(format!("Disconnected: {why}"));
                    }
                    WorkerEvent::State(st) => {
                        self.agent_state = st;
                        if st == AgentState::Completed {
                            self.happy_until = Some(Instant::now() + Duration::from_secs(3));
                        }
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
                            self.happy_until = Some(Instant::now() + Duration::from_secs(3));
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
                        self.action_status.clear();
                        self.push_log("Paused — you have control.");
                    }
                    WorkerEvent::EmergencyStop => {
                        self.mic_on = false;
                        self.pending_confirm = None;
                        self.live_agent_partial.clear();
                        self.action_status.clear();
                        self.happy_until = None;
                        self.push_log("Stopped.");
                    }
                    WorkerEvent::ActionStatus(s) => {
                        self.action_status = s;
                    }
                    WorkerEvent::Cooldown { seconds, reason } => {
                        if seconds == 0 {
                            self.cooldown_until = None;
                        } else {
                            self.cooldown_until = Some((Instant::now() + Duration::from_secs(seconds as u64), reason));
                        }
                    }
                }
            }

            if let Some((deadline, _)) = &self.cooldown_until
                && Instant::now() >= *deadline
            {
                self.cooldown_until = None;
            }

            if self.happy_until.is_some_and(|t| Instant::now() >= t) {
                self.happy_until = None;
            }

            if !self.is_busy()
                && self
                    .last_subtitle_at
                    .is_some_and(|t| t.elapsed() >= Duration::from_secs(6))
            {
                self.live_agent_partial.clear();
                self.live_user_partial.clear();
                self.last_subtitle_at = None;
            }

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

        fn current_bot_mood(&self) -> BotMood {
            if self.cooldown_until.is_some()
                || matches!(self.agent_state, AgentState::Error | AgentState::Disconnected)
            {
                BotMood::Error
            } else if self.pending_confirm.is_some() || self.agent_state == AgentState::WaitingApproval {
                BotMood::Approval
            } else if self.agent_state == AgentState::Paused {
                BotMood::Paused
            } else if self.mic_on || self.agent_state == AgentState::Listening {
                BotMood::Listening
            } else if self.agent_state == AgentState::Executing || !self.action_status.is_empty() {
                BotMood::Working
            } else if self.agent_state == AgentState::Thinking {
                BotMood::Thinking
            } else if self.happy_until.is_some_and(|t| Instant::now() < t)
                || self.agent_state == AgentState::Completed
            {
                BotMood::Happy
            } else {
                BotMood::Idle
            }
        }

        fn active_cooldown(&self) -> Option<(u64, &str)> {
            let (deadline, reason) = self.cooldown_until.as_ref()?;
            let now = Instant::now();
            if *deadline > now {
                let rem = deadline
                    .saturating_duration_since(now)
                    .as_millis()
                    .div_ceil(1000) as u64;
                Some((rem.max(1), reason.as_str()))
            } else {
                None
            }
        }

        fn is_palette_open(&self) -> bool {
            self.panel == ActivePanel::Compact
                && self.pending_confirm.is_none()
                && !self.pending_drive_consent
                && self.draft.starts_with('/')
        }

        fn filtered_commands(&self) -> Vec<SlashCommand> {
            let query = self.draft.trim_start_matches('/').trim().to_ascii_lowercase();
            if query.is_empty() {
                return SLASH_COMMANDS.to_vec();
            }
            let mut prefix_matches = Vec::new();
            let mut other_matches = Vec::new();
            for &cmd in SLASH_COMMANDS {
                let name_no_slash = cmd.name.trim_start_matches('/');
                if name_no_slash.starts_with(&query) {
                    prefix_matches.push(cmd);
                } else if name_no_slash.contains(&query)
                    || cmd.description.to_ascii_lowercase().contains(&query)
                {
                    other_matches.push(cmd);
                }
            }
            prefix_matches.extend(other_matches);
            prefix_matches
        }

        fn run_slash_command(&mut self, cmd: SlashCommand) {
            self.draft.clear();
            self.palette_selected = 0;
            self.last_palette_query.clear();
            match cmd.prompt {
                Some(prompt) => {
                    self.submit_text(prompt.to_string());
                }
                None => {
                    if let Some(w) = &self.worker {
                        w.send(WorkerCmd::ClearOverlays);
                    }
                    if let Some(ov) = &self.overlay {
                        ov.clear();
                    }
                    self.chat.clear();
                    self.live_agent_partial.clear();
                    self.live_user_partial.clear();
                    self.last_subtitle_at = None;
                    self.action_status.clear();
                    self.push_log("Cleared overlays and chat history.");
                }
            }
        }

        fn has_subtitle_strip(&self) -> bool {
            let ov_count = self.overlay.as_ref().map(|o| o.active_count()).unwrap_or(0);
            self.active_cooldown().is_some()
                || !self.action_status.is_empty()
                || !self.live_agent_partial.is_empty()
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
                    if self.is_palette_open() {
                        PALETTE_HEIGHT
                    } else if self.has_subtitle_strip() {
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
                ctx.send_viewport_cmd(egui::ViewportCommand::InnerSize(vec2(BAR_WIDTH, h)));
            }
        }

        fn draw_floating_bar(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
            let p = self.palette();
            let busy = self.is_busy();
            let now = ctx.input(|i| i.time);

            // Handle `/` Command Palette keyboard navigation before TextEdit consumes arrow/Enter keys
            if self.is_palette_open() {
                if self.draft != self.last_palette_query {
                    self.last_palette_query = self.draft.clone();
                    self.palette_selected = 0;
                }
                let matches = self.filtered_commands();
                if !matches.is_empty() && self.palette_selected >= matches.len() {
                    self.palette_selected = 0;
                }
                if ctx.input_mut(|i| i.consume_key(egui::Modifiers::NONE, egui::Key::Escape)) {
                    self.draft.clear();
                    self.palette_selected = 0;
                    self.last_palette_query.clear();
                } else if !matches.is_empty() {
                    if ctx.input_mut(|i| i.consume_key(egui::Modifiers::NONE, egui::Key::ArrowDown)) {
                        self.palette_selected = (self.palette_selected + 1) % matches.len();
                    } else if ctx.input_mut(|i| i.consume_key(egui::Modifiers::NONE, egui::Key::ArrowUp)) {
                        self.palette_selected = if self.palette_selected == 0 {
                            matches.len() - 1
                        } else {
                            self.palette_selected - 1
                        };
                    } else if ctx.input_mut(|i| i.consume_key(egui::Modifiers::NONE, egui::Key::Enter)) {
                        let cmd = matches[self.palette_selected];
                        self.run_slash_command(cmd);
                    }
                }
            } else if !self.last_palette_query.is_empty() || self.palette_selected != 0 {
                self.last_palette_query.clear();
                self.palette_selected = 0;
            }

            ui.horizontal(|ui| {
                ui.spacing_mut().item_spacing.x = 6.0;

                // 1. Living monochrome Simmy Bot face emblem (drag handle!)
                let mood = self.current_bot_mood();
                let mic_level = if self.mic_on {
                    self.worker.as_ref().map(|w| w.mic_level()).unwrap_or(0.0)
                } else {
                    0.0
                };
                let (badge_rect, badge_resp) = ui.allocate_exact_size(vec2(32.0, 32.0), Sense::drag());
                paint_simmy_bot(ui.painter(), badge_rect, p, mood, mic_level, now);
                if badge_resp.drag_started() {
                    ctx.send_viewport_cmd(egui::ViewportCommand::StartDrag);
                }
                let _ = badge_resp.on_hover_text(format!("Simmy · {} (drag to move)", self.agent_state.label()));

                ui.add_space(4.0);

                // 2. Seamless borderless Spotlight-style command input
                let input_w = if busy { 290.0 } else { 352.0 };
                let input_resp = ui.add(
                    egui::TextEdit::singleline(&mut self.draft)
                        .frame(false)
                        .font(FontId::proportional(14.5))
                        .hint_text(
                            egui::RichText::new(if self.mic_on {
                                "Listening… or type to steer"
                            } else {
                                "Ask Simmy anything… or type / for quick actions"
                            })
                            .color(p.fg_muted),
                        )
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

                // 3. Luxury capsule Voice / Listening pill with custom vector Mic or live 4-bar waveform
                let pill_w = if self.mic_on { 96.0 } else { 76.0 };
                let (pill_rect, pill_resp) = ui.allocate_exact_size(vec2(pill_w, 30.0), Sense::click());
                if ui.is_rect_visible(pill_rect) {
                    let bg = if self.mic_on {
                        p.pill_bg
                    } else if pill_resp.hovered() {
                        p.surface_hover
                    } else {
                        p.surface
                    };
                    let fg = if self.mic_on { p.pill_fg } else { p.fg };
                    ui.painter().rect_filled(pill_rect, CornerRadius::same(15), bg);
                    if !self.mic_on {
                        ui.painter().rect_stroke(
                            pill_rect,
                            CornerRadius::same(15),
                            Stroke::new(1.0_f32, p.hairline),
                            StrokeKind::Inside,
                        );
                    }
                    if self.mic_on {
                        let lvl = self.worker.as_ref().map(|w| w.mic_level()).unwrap_or(0.0);
                        let wf_rect = Rect::from_min_size(
                            Pos2::new(pill_rect.left() + 10.0, pill_rect.top() + 7.0),
                            vec2(18.0, 16.0),
                        );
                        paint_waveform(ui.painter(), wf_rect, fg, lvl, now);
                        ui.painter().text(
                            Pos2::new(pill_rect.left() + 34.0, pill_rect.center().y),
                            egui::Align2::LEFT_CENTER,
                            "Live",
                            semibold(12.5),
                            fg,
                        );
                    } else {
                        paint_mic_icon(
                            ui.painter(),
                            Pos2::new(pill_rect.left() + 18.0, pill_rect.center().y),
                            13.0,
                            fg,
                        );
                        ui.painter().text(
                            Pos2::new(pill_rect.left() + 31.0, pill_rect.center().y),
                            egui::Align2::LEFT_CENTER,
                            "Voice",
                            semibold(12.5),
                            fg,
                        );
                    }
                }
                if pill_resp
                    .on_hover_text(if self.mic_on {
                        "Stop voice & screen capture"
                    } else {
                        "Talk live with Simmy (Gemini 3.8 Live)"
                    })
                    .clicked()
                {
                    self.toggle_mic();
                }

                // 4. Stop pill — ONLY appears while actively busy
                if busy {
                    let (stop_rect, stop_resp) = ui.allocate_exact_size(vec2(56.0, 30.0), Sense::click());
                    if ui.is_rect_visible(stop_rect) {
                        ui.painter()
                            .rect_filled(stop_rect, CornerRadius::same(15), p.danger_bg);
                        paint_stop_icon(
                            ui.painter(),
                            Pos2::new(stop_rect.left() + 15.0, stop_rect.center().y),
                            11.0,
                            p.danger_fg,
                        );
                        ui.painter().text(
                            Pos2::new(stop_rect.left() + 24.0, stop_rect.center().y),
                            egui::Align2::LEFT_CENTER,
                            "Stop",
                            semibold(12.0),
                            p.danger_fg,
                        );
                    }
                    if stop_resp
                        .on_hover_text("Stop immediately (Esc ×2 outside text box)")
                        .clicked()
                        && let Some(w) = &self.worker
                    {
                        w.send(WorkerCmd::StopTask);
                    }
                }

                // Subtle vertical divider between primary controls & quiet window actions
                let (div_r, _) = ui.allocate_exact_size(vec2(4.0, 20.0), Sense::hover());
                ui.painter().line_segment(
                    [
                        Pos2::new(div_r.center().x, div_r.top() + 2.0),
                        Pos2::new(div_r.center().x, div_r.bottom() - 2.0),
                    ],
                    Stroke::new(1.0_f32, p.hairline),
                );

                // 5. Whisper-quiet vector toolbar buttons (Chat, Settings, Hide, Quit)
                if icon_button(
                    ui,
                    28.0,
                    p,
                    self.panel == ActivePanel::Conversation,
                    "Conversation",
                    paint_chat_icon,
                )
                .clicked()
                {
                    self.panel = if self.panel == ActivePanel::Conversation {
                        ActivePanel::Compact
                    } else {
                        ActivePanel::Conversation
                    };
                }

                if icon_button(
                    ui,
                    28.0,
                    p,
                    self.panel == ActivePanel::Settings,
                    "Settings",
                    paint_sliders_icon,
                )
                .clicked()
                {
                    self.panel = if self.panel == ActivePanel::Settings {
                        ActivePanel::Compact
                    } else {
                        self.visible_apps = visible_app_names();
                        ActivePanel::Settings
                    };
                }

                if icon_button(
                    ui,
                    28.0,
                    p,
                    false,
                    "Hide to tray (Ctrl+Shift+Space reopens)",
                    paint_minus_icon,
                )
                .clicked()
                {
                    self.hide_to_tray();
                }

                if icon_button(ui, 28.0, p, false, "Quit Simmy", paint_close_icon).clicked() {
                    self.quit_cleanly(ctx);
                }
            });

            // Conditional ultra-clean 1-line subtitle strip ONLY when needed (and palette is closed)
            if self.panel == ActivePanel::Compact && !self.is_palette_open() && self.has_subtitle_strip() {
                ui.add_space(5.0);
                let cooldown_display = self.active_cooldown().map(|(rem, r)| (rem, r.to_string()));
                ui.horizontal(|ui| {
                    ui.add_space(40.0);
                    if let Some((rem, reason)) = cooldown_display {
                        cooldown_pill(ui, rem, &reason, p);
                    } else if !self.action_status.is_empty() {
                        action_status_pill(ui, &self.action_status, p, now);
                    } else if !self.live_agent_partial.is_empty() {
                        let snippet: String = self.live_agent_partial.chars().take(84).collect();
                        ui.label(egui::RichText::new(snippet).font(FontId::proportional(12.0)).color(p.fg_secondary));
                    } else if !self.live_user_partial.is_empty() {
                        let snippet: String = self.live_user_partial.chars().take(84).collect();
                        ui.label(egui::RichText::new(snippet).font(FontId::proportional(12.0)).color(p.fg_muted));
                    } else if let Some(err) = &self.live_error {
                        let snippet: String = err.chars().take(84).collect();
                        ui.label(egui::RichText::new(snippet).font(FontId::proportional(12.0)).color(p.fg_muted));
                    } else if self.agent_state == AgentState::Paused {
                        ui.label(egui::RichText::new("Paused").font(FontId::proportional(12.0)).color(p.fg_muted));
                        if ui.small_button("Resume").clicked()
                            && let Some(w) = &self.worker
                        {
                            w.send(WorkerCmd::Resume);
                        }
                    } else if self.mode == Mode::DryRun {
                        ui.label(
                            egui::RichText::new("Preview mode — actions are simulated.")
                                .font(FontId::proportional(12.0))
                                .color(p.fg_muted),
                        );
                        if ui.small_button("Allow Control").clicked() {
                            self.enable_drive_control_now();
                        }
                    }

                    let ov_count = self.overlay.as_ref().map(|o| o.active_count()).unwrap_or(0);
                    if ov_count > 0 {
                        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                            if ui.small_button("Clear overlay").clicked() {
                                if let Some(w) = &self.worker {
                                    w.send(WorkerCmd::ClearOverlays);
                                }
                                if let Some(ov) = &self.overlay {
                                    ov.clear();
                                }
                            }
                        });
                    }
                });
            }
        }

        fn draw_command_palette(&mut self, ui: &mut egui::Ui) {
            let p = self.palette();
            let matches = self.filtered_commands();
            if !matches.is_empty() && self.palette_selected >= matches.len() {
                self.palette_selected = 0;
            }

            let mut clicked_cmd: Option<SlashCommand> = None;

            ui.vertical(|ui| {
                ui.spacing_mut().item_spacing.y = 1.5;

                // Razor-thin top hairline separating floating bar from Spotlight palette
                let (div_rect, _) = ui.allocate_exact_size(vec2(ui.available_width(), 3.0), Sense::hover());
                if ui.is_rect_visible(div_rect) {
                    let y = div_rect.center().y;
                    ui.painter().line_segment(
                        [Pos2::new(div_rect.left(), y), Pos2::new(div_rect.right(), y)],
                        Stroke::new(1.0_f32, p.hairline),
                    );
                }

                if matches.is_empty() {
                    ui.add_space(76.0);
                    ui.vertical_centered(|ui| {
                        ui.label(
                            egui::RichText::new("No matching quick actions — press Enter to ask Simmy directly")
                                .font(FontId::proportional(12.0))
                                .color(p.fg_muted),
                        );
                    });
                    ui.add_space(78.0);
                } else {
                    for (idx, cmd) in matches.iter().enumerate() {
                        let selected = idx == self.palette_selected;
                        let resp = palette_command_row(ui, cmd.name, cmd.description, selected, p);
                        if resp.clicked() {
                            clicked_cmd = Some(*cmd);
                        }
                    }
                    let missing = SLASH_COMMANDS.len().saturating_sub(matches.len());
                    if missing > 0 {
                        ui.add_space(missing as f32 * 23.5);
                    }
                }

                ui.add_space(3.0);
                ui.horizontal(|ui| {
                    ui.add_space(10.0);
                    ui.label(
                        egui::RichText::new("↑↓ navigate · Enter run · Esc close")
                            .font(FontId::proportional(11.0))
                            .color(p.fg_muted),
                    );
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        ui.add_space(10.0);
                        let count_label = if matches.len() == 1 {
                            "1 action".to_string()
                        } else {
                            format!("{} actions", matches.len())
                        };
                        ui.label(
                            egui::RichText::new(count_label)
                                .font(FontId::proportional(11.0))
                                .color(p.fg_muted),
                        );
                    });
                });
            });

            if let Some(cmd) = clicked_cmd {
                self.run_slash_command(cmd);
            }
        }

        fn draw_conversation_panel(&mut self, ui: &mut egui::Ui) {
            let p = self.palette();
            hairline(ui, p);

            ui.horizontal(|ui| {
                let status = match self.mode {
                    Mode::Drive => "Desktop Control",
                    Mode::Guide => "Guide Mode",
                    Mode::Background => "Single App",
                    Mode::DryRun => "Preview Mode",
                };
                ui.label(egui::RichText::new(status).font(FontId::proportional(11.5)).color(p.fg_muted));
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
                .max_height(250.0)
                .show(ui, |ui| {
                    if self.chat.is_empty() && self.live_agent_partial.is_empty() {
                        ui.add_space(68.0);
                        ui.vertical_centered(|ui| {
                            ui.label(
                                egui::RichText::new("Type above or click Voice to talk to Simmy.")
                                    .font(FontId::proportional(13.0))
                                    .color(p.fg_muted),
                            );
                        });
                    } else {
                        for entry in &self.chat {
                            let is_simmy = entry.role.starts_with("Simmy");
                            egui::Frame::new()
                                .fill(if is_simmy { p.elevated } else { Color32::TRANSPARENT })
                                .stroke(if is_simmy {
                                    Stroke::new(1.0_f32, p.hairline)
                                } else {
                                    Stroke::NONE
                                })
                                .corner_radius(CornerRadius::same(10))
                                .inner_margin(egui::Margin::symmetric(12, 8))
                                .show(ui, |ui| {
                                    ui.set_width(ui.available_width());
                                    ui.label(
                                        egui::RichText::new(&entry.role)
                                            .font(semibold(11.5))
                                            .color(p.fg_muted),
                                    );
                                    ui.label(egui::RichText::new(&entry.text).color(p.fg));
                                });
                            ui.add_space(4.0);
                        }
                        if !self.live_agent_partial.is_empty() {
                            egui::Frame::new()
                                .fill(p.elevated)
                                .stroke(Stroke::new(1.0_f32, p.hairline))
                                .corner_radius(CornerRadius::same(10))
                                .inner_margin(egui::Margin::symmetric(12, 8))
                                .show(ui, |ui| {
                                    ui.set_width(ui.available_width());
                                    ui.label(egui::RichText::new("Simmy").font(semibold(11.5)).color(p.fg_muted));
                                    ui.label(egui::RichText::new(&self.live_agent_partial).color(p.fg));
                                });
                        }
                    }
                });
        }

        fn draw_onboarding(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
            let p = self.palette();
            let now = ctx.input(|i| i.time);

            // Clean borderless drag header with quiet top-right Quit button (no duplicate S emblem!)
            ui.horizontal(|ui| {
                let drag_w = (ui.available_width() - 32.0).max(40.0);
                let (_, drag_resp) = ui.allocate_exact_size(vec2(drag_w, 24.0), Sense::drag());
                if drag_resp.drag_started() {
                    ctx.send_viewport_cmd(egui::ViewportCommand::StartDrag);
                }
                if icon_button(ui, 26.0, p, false, "Quit Simmy", paint_close_icon).clicked() {
                    self.quit_cleanly(ctx);
                }
            });

            ui.vertical_centered(|ui| {
                let (rect, _) = ui.allocate_exact_size(vec2(58.0, 58.0), Sense::hover());
                paint_simmy_bot(ui.painter(), rect, p, BotMood::Happy, 0.0, now);
                ui.add_space(10.0);
                ui.label(egui::RichText::new("Simmy").font(semibold(22.0)).color(p.fg));
                ui.label(
                    egui::RichText::new("Real-time desktop assistant · Google Gemini 3.8 Live (Free Tier)")
                        .font(FontId::proportional(12.5))
                        .color(p.fg_secondary),
                );
            });

            ui.add_space(16.0);

            inset_card(ui, p, |ui| {
                setting_row(ui, "Gemini API Key", None, p, |ui| {
                    ui.label(
                        egui::RichText::new(if self.has_gemini_key { "Ready" } else { "Not found" })
                            .font(semibold(12.0))
                            .color(if self.has_gemini_key { p.fg } else { p.danger_bg }),
                    );
                });
                hairline(ui, p);
                setting_row(ui, "Global Shortcut", None, p, |ui| {
                    ui.label(
                        egui::RichText::new(&self.settings.hotkey)
                            .font(semibold(12.0))
                            .color(p.fg_secondary),
                    );
                });
                hairline(ui, p);
                setting_row(ui, "Audio & Engine", None, p, |ui| {
                    ui.label(
                        egui::RichText::new(format!(
                            "{} · {}",
                            self.audio_info,
                            if self.brain_connected { "Ready" } else { "Starting…" }
                        ))
                        .font(FontId::proportional(12.0))
                        .color(p.fg_secondary),
                    );
                });
            });

            ui.add_space(12.0);
            ui.label(
                egui::RichText::new(
                    "Screenshots & optional voice go only to Google Gemini Free Tier (₹0). Password fields are never read. Press Esc twice anytime to stop immediately.",
                )
                .font(FontId::proportional(11.5))
                .color(p.fg_muted),
            );

            ui.add_space(14.0);
            ui.horizontal(|ui| {
                ui.add_space(132.0);
                if primary_pill_button(ui, "Allow Desktop Control & Start", p, true).clicked() {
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
                ui.add_space(8.0);
                if ghost_pill_button(ui, "Guide Mode Only", p).clicked() {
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
            hairline(ui, p);
            ui.add_space(4.0);

            // macOS-style segmented tab strip
            ui.horizontal(|ui| {
                mac_segmented(
                    ui,
                    &mut self.settings_tab,
                    &[
                        (SettingsTab::General, "General"),
                        (SettingsTab::Voice, "Voice"),
                        (SettingsTab::Models, "Models"),
                        (SettingsTab::Memory, "Memory"),
                        (SettingsTab::System, "System"),
                    ],
                    p,
                );
            });

            ui.add_space(10.0);

            egui::ScrollArea::vertical().max_height(398.0).show(ui, |ui| match self.settings_tab {
                SettingsTab::General => {
                    inset_card(ui, p, |ui| {
                        setting_row(
                            ui,
                            "Appearance",
                            Some("Pure monochrome Obsidian Dark or Alabaster Light"),
                            p,
                            |ui| {
                                let mut theme = self.settings.theme;
                                // Note: setting_row lays out right-to-left, so pass Light then Dark to display [Dark | Light] right-aligned tightly.
                                if mac_segmented(
                                    ui,
                                    &mut theme,
                                    &[(ThemeMode::Light, "Light"), (ThemeMode::Dark, "Dark")],
                                    p,
                                ) {
                                    self.settings.theme = theme;
                                    let _ = settings::save(&self.settings);
                                    apply_luxury_theme(ctx, theme);
                                    self.applied_theme = theme;
                                }
                            },
                        );
                        hairline(ui, p);
                        setting_row(ui, "Desktop Mode", Some("Choose how Simmy interacts with apps"), p, |ui| {
                            let prev = self.mode;
                            egui::ComboBox::from_id_salt("settings-mode")
                                .selected_text(match self.mode {
                                    Mode::Drive => "Control (Drive)",
                                    Mode::Guide => "Guide (annotations)",
                                    Mode::Background => "Single App (UIA)",
                                    Mode::DryRun => "Preview (Dry run)",
                                })
                                .width(175.0)
                                .show_ui(ui, |ui| {
                                    ui.selectable_value(&mut self.mode, Mode::Drive, "Control (Drive)");
                                    ui.selectable_value(&mut self.mode, Mode::Guide, "Guide (annotations)");
                                    ui.selectable_value(&mut self.mode, Mode::Background, "Single App (UIA)");
                                    ui.selectable_value(&mut self.mode, Mode::DryRun, "Preview (Dry run)");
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
                        hairline(ui, p);
                        setting_row(ui, "Private Single App", Some("Restrict capture & input to one app"), p, |ui| {
                            if mac_toggle(ui, &mut self.settings.private_scope, p).changed() {
                                let _ = settings::save(&self.settings);
                                self.session_needs_reconnect = true;
                                let _ = self.ensure_session_connected();
                            }
                        });
                        if self.settings.private_scope || self.mode == Mode::Background {
                            ui.add_space(6.0);
                            ui.horizontal(|ui| {
                                ui.label(egui::RichText::new("Target app").color(p.fg_secondary));
                                let prev_app = self.settings.target_app.clone();
                                egui::ComboBox::from_id_salt("settings-target-app")
                                    .selected_text(if self.settings.target_app.is_empty() {
                                        "Select app…"
                                    } else {
                                        &self.settings.target_app
                                    })
                                    .width(190.0)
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
                    });

                    ui.add_space(8.0);
                    inset_card(ui, p, |ui| {
                        setting_row(ui, "Focus Behavior", Some("Where focus stays after pressing Enter"), p, |ui| {
                            let old_fp = self.settings.focus_policy;
                            egui::ComboBox::from_id_salt("focus-policy")
                                .selected_text(match self.settings.focus_policy {
                                    FocusPolicy::Automatic => "Automatic",
                                    FocusPolicy::KeepInSimmy => "Keep in Simmy",
                                    FocusPolicy::KeepInTarget => "Keep in target app",
                                })
                                .width(175.0)
                                .show_ui(ui, |ui| {
                                    ui.selectable_value(&mut self.settings.focus_policy, FocusPolicy::Automatic, "Automatic");
                                    ui.selectable_value(
                                        &mut self.settings.focus_policy,
                                        FocusPolicy::KeepInSimmy,
                                        "Keep in Simmy",
                                    );
                                    ui.selectable_value(
                                        &mut self.settings.focus_policy,
                                        FocusPolicy::KeepInTarget,
                                        "Keep in target app",
                                    );
                                });
                            if self.settings.focus_policy != old_fp {
                                let _ = settings::save(&self.settings);
                            }
                        });
                        hairline(ui, p);
                        setting_row(ui, "Action Speed", Some("Pointer & typing cadence in Control mode"), p, |ui| {
                            let old_sp = self.settings.action_speed;
                            egui::ComboBox::from_id_salt("action-speed")
                                .selected_text(format!("{:?}", self.settings.action_speed))
                                .width(120.0)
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
                        hairline(ui, p);
                        setting_row(ui, "Desktop Overlays", Some("Transparent click-through visual highlights"), p, |ui| {
                            if mac_toggle(ui, &mut self.settings.overlays_enabled, p).changed() {
                                let _ = settings::save(&self.settings);
                                if let Some(w) = &self.worker {
                                    w.send(WorkerCmd::SetOverlaysPaused(!self.settings.overlays_enabled));
                                }
                                self.session_needs_reconnect = true;
                            }
                            if ui.small_button("Test").clicked()
                                && let Some(ov) = &self.overlay
                            {
                                let _ = ov.apply(OverlayOp::Add(OverlayItem {
                                    id: Some("simmy_test_box".into()),
                                    shape: OverlayShape::Box {
                                        rect: [160.0, 160.0, 290.0, 80.0],
                                    },
                                    color: [245, 245, 247, 235],
                                    width: 2.5,
                                    label: Some("Simmy overlay".into()),
                                    keep: false,
                                    ttl_ms: 3000,
                                }));
                            }
                        });
                    });
                }

                SettingsTab::Voice => {
                    inset_card(ui, p, |ui| {
                        setting_row(ui, "Live Microphone", Some(&self.audio_info), p, |ui| {
                            if mac_toggle(ui, &mut self.settings.voice_enabled, p).changed() {
                                let _ = settings::save(&self.settings);
                            }
                        });
                        hairline(ui, p);
                        setting_row(
                            ui,
                            "Speaker Echo Guard",
                            Some("Adaptive speaker-echo suppression with loud-voice barge-in (off on headphones)"),
                            p,
                            |ui| {
                                if mac_toggle(ui, &mut self.settings.echo_guard, p).changed() {
                                    let _ = settings::save(&self.settings);
                                    if let Some(w) = &self.worker {
                                        w.send(WorkerCmd::SetEchoGuard(self.settings.echo_guard));
                                    }
                                }
                            },
                        );
                        hairline(ui, p);
                        setting_row(
                            ui,
                            "Auto-Resume After Takeover",
                            Some("Return to ready state 3 seconds after manual input"),
                            p,
                            |ui| {
                                if mac_toggle(ui, &mut self.settings.auto_resume_on_idle, p).changed() {
                                    let _ = settings::save(&self.settings);
                                    self.session_needs_reconnect = true;
                                }
                            },
                        );
                    });
                }

                SettingsTab::Models => {
                    inset_card(ui, p, |ui| {
                        setting_row(
                            ui,
                            "Gemini 3.8 Live Primary",
                            Some("Google Gemini Free Tier only (₹0 · zero paid fallback · zero local weights)"),
                            p,
                            |ui| {
                                if mac_toggle(ui, &mut self.settings.live_primary, p).changed() {
                                    let _ = settings::save(&self.settings);
                                }
                            },
                        );
                        hairline(ui, p);
                        setting_row(ui, "Live Engine", Some("Real-time voice, vision & computer-use"), p, |ui| {
                            let old_l = self.settings.live_model.clone();
                            egui::ComboBox::from_id_salt("live-model")
                                .selected_text(&self.settings.live_model)
                                .width(220.0)
                                .show_ui(ui, |ui| {
                                    for &m in PERMITTED_LIVE_MODELS {
                                        ui.selectable_value(&mut self.settings.live_model, m.to_string(), m);
                                    }
                                });
                            if self.settings.live_model != old_l {
                                let _ = settings::save(&self.settings);
                            }
                        });
                        hairline(ui, p);
                        setting_row(ui, "Visual Grounder / Fallback", Some("Used only when Windows UIA misses"), p, |ui| {
                            let old_p = self.settings.planner_model.clone();
                            egui::ComboBox::from_id_salt("planner-model")
                                .selected_text(&self.settings.planner_model)
                                .width(220.0)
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
                    });
                }

                SettingsTab::Memory => {
                    inset_card(ui, p, |ui| {
                        ui.label(egui::RichText::new("Custom Instructions").font(semibold(13.0)).color(p.fg));
                        ui.add_space(4.0);
                        ui.add(
                            egui::TextEdit::multiline(&mut self.settings.custom_instructions)
                                .hint_text("e.g. Keep spoken replies concise. Prefer Chrome for web searches.")
                                .desired_rows(3)
                                .desired_width(f32::INFINITY),
                        );
                        ui.add_space(6.0);
                        ui.horizontal(|ui| {
                            if primary_pill_button(ui, "Save", p, true).clicked() {
                                let _ = settings::save(&self.settings);
                                if let Some(w) = &self.worker {
                                    w.send(WorkerCmd::UpdateMemory(self.settings.custom_instructions.clone()));
                                }
                                self.settings_status = "Saved".into();
                            }
                            if ghost_pill_button(ui, "Clear Memory", p).clicked() {
                                self.settings.custom_instructions.clear();
                                self.chat.clear();
                                let _ = settings::save(&self.settings);
                                if let Some(w) = &self.worker {
                                    w.send(WorkerCmd::UpdateMemory(String::new()));
                                }
                                self.settings_status = "Cleared".into();
                            }
                            if !self.settings_status.is_empty() {
                                ui.label(egui::RichText::new(&self.settings_status).small().color(p.fg_muted));
                            }
                        });
                    });

                    ui.add_space(8.0);
                    inset_card(ui, p, |ui| {
                        ui.label(egui::RichText::new("Private App Note").font(semibold(13.0)).color(p.fg));
                        ui.add_space(4.0);
                        ui.horizontal(|ui| {
                            ui.add(
                                egui::TextEdit::singleline(&mut self.note_app_draft)
                                    .desired_width(115.0)
                                    .hint_text("App name"),
                            );
                            ui.add(
                                egui::TextEdit::singleline(&mut self.note_text_draft)
                                    .desired_width(250.0)
                                    .hint_text("Note sent only in Private mode…"),
                            );
                            if ui.small_button("Save").clicked() {
                                let app = self.note_app_draft.trim().to_string();
                                let note = self.note_text_draft.trim().to_string();
                                self.note_status = match app_notes::command(&["set".into(), app.clone(), note]) {
                                    Ok(()) => format!("Saved for {app}"),
                                    Err(e) => e,
                                };
                            }
                            if ui.small_button("Remove").clicked() {
                                let app = self.note_app_draft.trim().to_string();
                                self.note_status = match app_notes::command(&["remove".into(), app.clone()]) {
                                    Ok(()) => format!("Removed {app}"),
                                    Err(e) => e,
                                };
                            }
                        });
                        if !self.note_status.is_empty() {
                            ui.label(egui::RichText::new(&self.note_status).small().color(p.fg_muted));
                        }
                    });
                }

                SettingsTab::System => {
                    inset_card(ui, p, |ui| {
                        setting_row(ui, "Global Shortcut", Some(&self.hotkey_status), p, |ui| {
                            if ui.small_button("Apply").clicked() {
                                self.settings.hotkey = self.hotkey_draft.trim().to_string();
                                if let Some(t) = &self.tray {
                                    t.set_hotkey(&self.settings.hotkey);
                                }
                                let _ = settings::save(&self.settings);
                            }
                            ui.add(egui::TextEdit::singleline(&mut self.hotkey_draft).desired_width(150.0));
                        });
                        hairline(ui, p);
                        setting_row(ui, "Launch at Windows Login", Some("Start minimized in system tray"), p, |ui| {
                            if mac_toggle(ui, &mut self.settings.autostart_on_login, p).changed()
                                && let Ok(exe) = std::env::current_exe()
                            {
                                match set_login_autostart(self.settings.autostart_on_login, &exe) {
                                    Ok(()) => {
                                        let _ = settings::save(&self.settings);
                                    }
                                    Err(e) => {
                                        self.settings.autostart_on_login = !self.settings.autostart_on_login;
                                        self.settings_status = e;
                                    }
                                }
                            }
                        });
                        hairline(ui, p);
                        setting_row(ui, "Overlay Fade Duration", Some("Seconds before annotations auto-fade"), p, |ui| {
                            if ui
                                .add(egui::Slider::new(&mut self.settings.overlay_ttl_s, 1.5..=20.0).max_decimals(1))
                                .changed()
                            {
                                let _ = settings::save(&self.settings);
                            }
                        });
                    });

                    ui.add_space(8.0);
                    inset_card(ui, p, |ui| {
                        ui.horizontal(|ui| {
                            if ghost_pill_button(ui, "Restart Engine", p).clicked() {
                                self.restart_brain();
                            }
                            if ghost_pill_button(ui, "Onboarding", p).clicked() {
                                self.panel = ActivePanel::Onboarding;
                            }
                            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                                if ghost_pill_button(ui, "Quit Simmy", p).clicked() {
                                    self.quit_cleanly(ctx);
                                }
                            });
                        });
                        ui.add_space(6.0);
                        egui::CollapsingHeader::new(egui::RichText::new("Activity Log").small().color(p.fg_muted))
                            .show(ui, |ui| {
                                egui::ScrollArea::vertical()
                                    .id_salt("diag-log-scroll")
                                    .stick_to_bottom(true)
                                    .max_height(88.0)
                                    .show(ui, |ui| {
                                        for line in &self.logs {
                                            ui.monospace(egui::RichText::new(line).small().color(p.fg_muted));
                                        }
                                    });
                            });
                    });
                }
            });
        }

        fn draw_modals(&mut self, ctx: &egui::Context) {
            let p = self.palette();
            if self.pending_drive_consent {
                let resp = egui::Modal::new(egui::Id::new("drive-consent-modal")).show(ctx, |ui| {
                    ui.label(egui::RichText::new("Allow Desktop Control?").font(semibold(16.0)).color(p.fg));
                    ui.add_space(6.0);
                    ui.label(
                        egui::RichText::new("Simmy will move your mouse, type, and open apps via Windows SendInput.")
                            .color(p.fg_secondary),
                    );
                    ui.label(
                        egui::RichText::new(
                            "• Manual mouse or keyboard input pauses Simmy immediately.\n• Press Esc twice anytime to stop everything.\n• Sensitive actions pause for your approval.",
                        )
                        .small()
                        .color(p.fg_muted),
                    );
                    ui.add_space(10.0);
                    ui.horizontal(|ui| {
                        mac_toggle(ui, &mut self.drive_consent_checkbox, p);
                        ui.label(egui::RichText::new("I allow Simmy to control my desktop").color(p.fg));
                    });
                    ui.add_space(12.0);
                    ui.horizontal(|ui| {
                        let ok = primary_pill_button(ui, "Allow Control", p, self.drive_consent_checkbox).clicked();
                        let cancel = ghost_pill_button(ui, "Cancel", p).clicked();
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
                    ui.label(egui::RichText::new("Approve action?").font(semibold(16.0)).color(p.fg));
                    ui.add_space(6.0);
                    inset_card(ui, p, |ui| {
                        ui.monospace(egui::RichText::new(&pend.summary).color(p.fg));
                    });
                    ui.add_space(6.0);
                    ui.label(egui::RichText::new(format!("Auto-denies in {:.0}s", rem)).small().color(p.fg_muted));
                    ui.add_space(10.0);
                    ui.horizontal(|ui| {
                        let approve = primary_pill_button(ui, "Approve once", p, true).clicked();
                        let deny = ghost_pill_button(ui, "Deny", p).clicked();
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
                        .inner_margin(egui::Margin::symmetric(14, 12))
                        .stroke(Stroke::NONE)
                        .corner_radius(CornerRadius::ZERO),
                )
                .show(ctx, |ui| {
                    if self.panel == ActivePanel::Onboarding {
                        self.draw_onboarding(ui, ctx);
                    } else {
                        self.draw_floating_bar(ui, ctx);
                        match self.panel {
                            ActivePanel::Compact => {
                                if self.is_palette_open() {
                                    self.draw_command_palette(ui);
                                }
                            }
                            ActivePanel::Conversation => self.draw_conversation_panel(ui),
                            ActivePanel::Settings => self.draw_settings(ui, ctx),
                            ActivePanel::Onboarding => {}
                        }
                    }
                });

            self.draw_modals(ctx);
            self.sync_window_size(ctx);

            if self.visible {
                let now = ctx.input(|i| i.time);
                let mood = self.current_bot_mood();
                let blink_phase = now.rem_euclid(4.2);
                let in_blink_window = mood == BotMood::Idle && blink_phase > 3.95;
                let repaint = if self.mic_on {
                    Duration::from_millis(50)
                } else if self.is_busy() || !self.action_status.is_empty() || self.pending_confirm.is_some() {
                    Duration::from_millis(100)
                } else if in_blink_window || matches!(mood, BotMood::Thinking | BotMood::Happy) {
                    Duration::from_millis(120)
                } else if self.cooldown_until.is_some() {
                    Duration::from_millis(250)
                } else if !self.brain_connected {
                    Duration::from_secs(1)
                } else if mood == BotMood::Idle {
                    // Ultra-low idle CPU (~1.5s), waking smoothly right as the blink window starts.
                    Duration::from_secs_f64((3.96 - blink_phase).clamp(0.05, 1.5))
                } else {
                    Duration::from_millis(1500)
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
