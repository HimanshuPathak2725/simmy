//! Persistent Windows session worker connecting Simmy's floating UI directly
//! to the local Gemini-only brain, native Windows.Graphics.Capture, UIA,
//! SendInput, low-level hooks, native transparent overlay, and native winmm
//! bidirectional audio (Gemini Live).

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use openskydive_client_core::plan::ActionSpeed;
use openskydive_client_core::privacy::CaptureScope;
use openskydive_client_core::protocol::{BrainEvent, ConfirmRequest, Mode};
use openskydive_client_core::safety::Decision;
use openskydive_client_core::transport::WsTransport;
use openskydive_client_core::{Client, ClientConfig};

#[cfg(windows)]
use openskydive_windows::win::audio::{MicStream, SpeakerStream};
#[cfg(windows)]
use openskydive_windows::win::overlay::OverlayHandle;
#[cfg(windows)]
use openskydive_windows::{CLIENT_NAME, app_notes, win};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AgentState {
    Disconnected,
    Idle,
    Listening,
    Thinking,
    Executing,
    WaitingApproval,
    Paused,
    Completed,
    Error,
}

impl AgentState {
    pub fn label(self) -> &'static str {
        match self {
            AgentState::Disconnected => "Offline",
            AgentState::Idle => "Ready",
            AgentState::Listening => "Listening",
            AgentState::Thinking => "Thinking",
            AgentState::Executing => "Executing",
            AgentState::WaitingApproval => "Waiting for approval",
            AgentState::Paused => "Paused",
            AgentState::Completed => "Done",
            AgentState::Error => "Error",
        }
    }
}

#[derive(Debug, Clone)]
pub struct SessionParams {
    pub brain_url: String,
    pub mode: Mode,
    pub target_app: Option<String>,
    pub drive_consent: bool,
    pub custom_instructions: String,
    pub action_speed: ActionSpeed,
    pub overlays_enabled: bool,
    pub overlay_ttl_ms: u64,
    pub auto_resume_on_idle: bool,
}

pub enum WorkerCmd {
    Connect(SessionParams),
    SendText(String),
    StartVoice { live_spec: String, with_mic: bool },
    StopVoice,
    SetMicMuted(bool),
    StopTask,
    Pause,
    Resume,
    UpdateMemory(String),
    ClearOverlays,
    SetOverlaysPaused(bool),
    Disconnect,
    Shutdown,
}

#[derive(Debug, Clone)]
pub enum WorkerEvent {
    Connected {
        session_id: String,
        provider: String,
        decider: String,
    },
    Disconnected(String),
    State(AgentState),
    LiveState {
        on: bool,
        provider: String,
        error: Option<String>,
    },
    Transcript {
        role: String,
        text: String,
        is_final: bool,
    },
    Say(String),
    Log(String),
    ConfirmRequest {
        confirm_id: String,
        summary: String,
        countdown_s: f64,
    },
    UserTakeover,
    EmergencyStop,
}

pub struct SessionWorker {
    tx: Sender<WorkerCmd>,
    rx: Receiver<WorkerEvent>,
    mic_level: Arc<AtomicU32>,
    thread: Option<JoinHandle<()>>,
}

impl SessionWorker {
    #[cfg(windows)]
    pub fn spawn(
        overlay: OverlayHandle,
        input_focused: Arc<AtomicBool>,
        wake_ui: Arc<dyn Fn() + Send + Sync>,
    ) -> Self {
        let (cmd_tx, cmd_rx) = mpsc::channel::<WorkerCmd>();
        let (ev_tx, ev_rx) = mpsc::channel::<WorkerEvent>();
        let mic_level = Arc::new(AtomicU32::new(0));
        let voice_active = Arc::new(AtomicBool::new(false));
        let mic_muted = Arc::new(AtomicBool::new(false));

        let mic_level_c = mic_level.clone();
        let thread = thread::Builder::new()
            .name("simmy-session-worker".into())
            .spawn(move || {
                run_windows_worker(
                    cmd_rx,
                    ev_tx,
                    overlay,
                    input_focused,
                    mic_level_c,
                    voice_active,
                    mic_muted,
                    wake_ui,
                );
            })
            .expect("spawn simmy worker");

        Self {
            tx: cmd_tx,
            rx: ev_rx,
            mic_level,
            thread: Some(thread),
        }
    }

    pub fn send(&self, cmd: WorkerCmd) {
        let _ = self.tx.send(cmd);
    }

    pub fn drain(&self) -> Vec<WorkerEvent> {
        self.rx.try_iter().collect()
    }

    pub fn mic_level(&self) -> f32 {
        f32::from_bits(self.mic_level.load(Ordering::Relaxed))
    }
}

impl Drop for SessionWorker {
    fn drop(&mut self) {
        let _ = self.tx.send(WorkerCmd::Shutdown);
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

#[cfg(windows)]
struct ActiveSession {
    client: Client<WsTransport>,
    confirm_rx: Receiver<(String, bool)>,
    params: SessionParams,
    mic: Option<MicStream>,
    speaker: Option<Arc<SpeakerStream>>,
    live_on: bool,
    task_active: bool,
    paused: bool,
    paused_at: Option<Instant>,
    last_frame_at: Instant,
}

#[cfg(windows)]
fn build_memory_text(custom_instructions: &str, target_app: Option<&str>) -> Option<String> {
    let mut parts = Vec::new();
    let custom = custom_instructions.trim();
    if !custom.is_empty() {
        parts.push(format!("User custom instructions: {custom}"));
    }
    if let Some(app) = target_app
        && let Ok(Some(note)) = app_notes::for_app(app)
        && !note.trim().is_empty()
    {
        parts.push(format!("App-only note for {app}: {}", note.trim()));
    }
    if parts.is_empty() {
        None
    } else {
        let joined = parts.join("\n");
        Some(joined.chars().take(1950).collect())
    }
}

#[cfg(windows)]
fn run_windows_worker(
    cmd_rx: Receiver<WorkerCmd>,
    ev_tx: Sender<WorkerEvent>,
    overlay: OverlayHandle,
    input_focused: Arc<AtomicBool>,
    mic_level: Arc<AtomicU32>,
    voice_active: Arc<AtomicBool>,
    mic_muted: Arc<AtomicBool>,
    wake_ui: Arc<dyn Fn() + Send + Sync>,
) {
    if let Err(e) = win::init() {
        let _ = ev_tx.send(WorkerEvent::Log(format!("Windows init warning: {e}")));
        wake_ui();
    }

    let mut active: Option<ActiveSession> = None;

    loop {
        // 1. Sleep longer when completely idle (near-0% CPU), wake instantly on commands.
        let busy = active.as_ref().is_some_and(|s| s.live_on || s.task_active);
        let wait = if busy {
            Duration::from_millis(12)
        } else if active.is_some() {
            Duration::from_millis(55)
        } else {
            Duration::from_millis(120)
        };
        let first_cmd = cmd_rx.recv_timeout(wait).ok();
        let mut cmds: Vec<WorkerCmd> = first_cmd.into_iter().collect();
        cmds.extend(cmd_rx.try_iter());
        let had_cmd = !cmds.is_empty();

        for cmd in cmds {
            match cmd {
                WorkerCmd::Shutdown => {
                    if let Some(mut s) = active.take() {
                        let _ = s.client.stop_live();
                        let _ = s.client.release_input();
                    }
                    overlay.clear();
                    voice_active.store(false, Ordering::Relaxed);
                    return;
                }
                WorkerCmd::Disconnect => {
                    if let Some(mut s) = active.take() {
                        let _ = s.client.stop_live();
                        let _ = s.client.release_input();
                    }
                    overlay.clear();
                    voice_active.store(false, Ordering::Relaxed);
                    let _ = ev_tx.send(WorkerEvent::State(AgentState::Disconnected));
                }
                WorkerCmd::ClearOverlays => {
                    overlay.clear();
                    if let Some(s) = active.as_mut() {
                        let _ = s.client.send_draw_event("cleared", vec![], "user");
                    }
                }
                WorkerCmd::SetOverlaysPaused(paused) => {
                    overlay.set_paused(paused);
                    if let Some(s) = active.as_mut() {
                        let kind = if paused { "paused" } else { "resumed" };
                        let _ = s.client.send_draw_event(kind, vec![], "user");
                    }
                }
                WorkerCmd::Connect(params) => {
                    if let Some(mut old) = active.take() {
                        let _ = old.client.stop_live();
                        let _ = old.client.release_input();
                    }
                    voice_active.store(false, Ordering::Relaxed);
                    match open_session(params, &overlay, &input_focused, &ev_tx) {
                        Ok(sess) => {
                            let _ = ev_tx.send(WorkerEvent::State(AgentState::Idle));
                            active = Some(sess);
                        }
                        Err(err) => {
                            let _ = ev_tx.send(WorkerEvent::Log(format!("Connect failed: {err}")));
                            let _ = ev_tx.send(WorkerEvent::Disconnected(err));
                            let _ = ev_tx.send(WorkerEvent::State(AgentState::Error));
                        }
                    }
                }
                WorkerCmd::SendText(text) => {
                    if let Some(s) = active.as_mut() {
                        if s.paused || s.client.stopped() {
                            s.client.resume_after_stop();
                            s.paused = false;
                            s.paused_at = None;
                        }
                        // Capture a fresh frame right before sending text so Gemini sees the current screen!
                        if let Err(e) = s.client.capture_once() {
                            let _ = ev_tx.send(WorkerEvent::Log(format!("Capture warning: {e}")));
                        }
                        s.last_frame_at = Instant::now();
                        if let Err(e) = s.client.send_text(&text) {
                            let _ = ev_tx.send(WorkerEvent::Log(format!("Send failed: {e}")));
                            let _ = ev_tx.send(WorkerEvent::Disconnected(e));
                            active = None;
                            voice_active.store(false, Ordering::Relaxed);
                        } else {
                            s.task_active = true;
                            let _ = ev_tx.send(WorkerEvent::State(AgentState::Thinking));
                        }
                    } else {
                        let _ = ev_tx.send(WorkerEvent::Log("Not connected to brain yet.".into()));
                    }
                }
                WorkerCmd::StartVoice { live_spec, with_mic } => {
                    if let Some(s) = active.as_mut() {
                        if s.live_on {
                            if with_mic && s.mic.is_none() {
                                if let Ok(m) = MicStream::start() {
                                    m.set_muted(false);
                                    mic_muted.store(false, Ordering::Relaxed);
                                    s.mic = Some(m);
                                }
                            }
                            continue;
                        }
                        if s.paused || s.client.stopped() {
                            s.client.resume_after_stop();
                            s.paused = false;
                        }
                        let mic = if with_mic {
                            match MicStream::start() {
                                Ok(m) => {
                                    m.set_muted(mic_muted.load(Ordering::Relaxed));
                                    Some(m)
                                }
                                Err(e) => {
                                    let _ = ev_tx.send(WorkerEvent::Log(format!(
                                        "Mic unavailable ({e}) — continuing Gemini Live with screen + speakers + typing."
                                    )));
                                    None
                                }
                            }
                        } else {
                            None
                        };
                        let speaker = match SpeakerStream::start() {
                            Ok(sp) => Some(Arc::new(sp)),
                            Err(e) => {
                                let _ = ev_tx.send(WorkerEvent::Log(format!(
                                    "Speaker output unavailable (transcripts still work): {e}"
                                )));
                                None
                            }
                        };
                        if let Some(sp) = &speaker {
                            let sp_c = sp.clone();
                            s.client.set_voice_out_handler(Box::new(move |pcm| {
                                sp_c.play(pcm);
                            }));
                        }
                        // Send initial frame before starting Live so gemini-3.8-live immediately sees the desktop.
                        let _ = s.client.capture_once();
                        s.last_frame_at = Instant::now();
                        if let Err(e) = s.client.start_live(Some(&live_spec)) {
                            let _ = ev_tx.send(WorkerEvent::LiveState {
                                on: false,
                                provider: live_spec,
                                error: Some(e.clone()),
                            });
                            let _ = ev_tx.send(WorkerEvent::Log(format!("Could not start Live session: {e}")));
                        } else {
                            s.mic = mic;
                            s.speaker = speaker;
                            s.live_on = true;
                            voice_active.store(true, Ordering::Relaxed);
                            let _ = ev_tx.send(WorkerEvent::State(AgentState::Listening));
                        }
                    }
                }
                WorkerCmd::StopVoice => {
                    if let Some(s) = active.as_mut() {
                        if let Some(sp) = &s.speaker {
                            sp.flush();
                        }
                        s.mic = None;
                        s.speaker = None;
                        s.live_on = false;
                        voice_active.store(false, Ordering::Relaxed);
                        mic_level.store(0, Ordering::Relaxed);
                        let _ = s.client.stop_live();
                        let _ = ev_tx.send(WorkerEvent::LiveState {
                            on: false,
                            provider: String::new(),
                            error: None,
                        });
                        if !s.task_active {
                            let _ = ev_tx.send(WorkerEvent::State(AgentState::Idle));
                        }
                    }
                }
                WorkerCmd::SetMicMuted(muted) => {
                    mic_muted.store(muted, Ordering::Relaxed);
                    if let Some(s) = active.as_mut() {
                        if let Some(m) = &s.mic {
                            m.set_muted(muted);
                        }
                        if muted && s.live_on {
                            let _ = s.client.send_audio_end();
                        }
                    }
                }
                WorkerCmd::StopTask => {
                    if let Some(s) = active.as_mut() {
                        if let Some(sp) = &s.speaker {
                            sp.flush();
                        }
                        let released = s.client.send_user_stop().unwrap_or_default();
                        s.task_active = false;
                        s.paused = true;
                        s.paused_at = Some(Instant::now());
                        if !released.is_empty() {
                            let _ = ev_tx.send(WorkerEvent::Log(format!("Released held input: {}", released.join(", "))));
                        }
                        let _ = ev_tx.send(WorkerEvent::EmergencyStop);
                        let _ = ev_tx.send(WorkerEvent::State(AgentState::Paused));
                    }
                }
                WorkerCmd::Pause => {
                    if let Some(s) = active.as_mut() {
                        if let Some(sp) = &s.speaker {
                            sp.flush();
                        }
                        let _ = s.client.send_user_stop();
                        s.task_active = false;
                        s.paused = true;
                        s.paused_at = Some(Instant::now());
                        let _ = ev_tx.send(WorkerEvent::State(AgentState::Paused));
                    }
                }
                WorkerCmd::Resume => {
                    if let Some(s) = active.as_mut() {
                        s.client.resume_after_stop();
                        s.paused = false;
                        s.paused_at = None;
                        let st = if s.live_on { AgentState::Listening } else { AgentState::Idle };
                        let _ = ev_tx.send(WorkerEvent::State(st));
                        let _ = ev_tx.send(WorkerEvent::Log("Session resumed.".into()));
                    }
                }
                WorkerCmd::UpdateMemory(custom) => {
                    if let Some(s) = active.as_mut() {
                        s.params.custom_instructions = custom;
                        let mem = build_memory_text(&s.params.custom_instructions, s.params.target_app.as_deref())
                            .unwrap_or_default();
                        let _ = s.client.set_memory(&mem);
                    }
                }
            }
        }

        // 2. Service active session: hooks, mic audio stream, periodic screen frames, incoming brain events.
        let mut disconnect_reason: Option<String> = None;
        if let Some(s) = active.as_mut() {
            // Poll user-input hooks (Esc x2 emergency stop + user mouse/keyboard takeover).
            match s.client.poll_user() {
                Ok(Decision::KillAll) => {
                    if let Some(sp) = &s.speaker {
                        sp.flush();
                    }
                    s.mic = None;
                    s.speaker = None;
                    s.live_on = false;
                    s.task_active = false;
                    s.paused = true;
                    s.paused_at = Some(Instant::now());
                    voice_active.store(false, Ordering::Relaxed);
                    mic_level.store(0, Ordering::Relaxed);
                    overlay.clear();
                    let _ = ev_tx.send(WorkerEvent::EmergencyStop);
                    let _ = ev_tx.send(WorkerEvent::State(AgentState::Paused));
                }
                Ok(Decision::Interrupt) => {
                    if let Some(sp) = &s.speaker {
                        sp.flush();
                    }
                    s.task_active = false;
                    s.paused = true;
                    s.paused_at = Some(Instant::now());
                    let _ = ev_tx.send(WorkerEvent::UserTakeover);
                    let _ = ev_tx.send(WorkerEvent::State(AgentState::Paused));
                }
                Ok(Decision::Ignore) => {}
                Err(e) => disconnect_reason = Some(e),
            }

            // Optional safe auto-resume when user becomes idle after takeover.
            if disconnect_reason.is_none()
                && s.paused
                && s.params.auto_resume_on_idle
                && s.client.paused_by_user()
                && !s.client.stopped()
                && s.paused_at.is_some_and(|t| t.elapsed() >= Duration::from_secs(3))
            {
                s.client.resume_after_stop();
                s.paused = false;
                s.paused_at = None;
                let _ = ev_tx.send(WorkerEvent::Log("User idle — safely ready again.".into()));
                let _ = ev_tx.send(WorkerEvent::State(if s.live_on {
                    AgentState::Listening
                } else {
                    AgentState::Idle
                }));
            }

            // Pump microphone PCM16 24 kHz chunks to Gemini Live when active.
            if disconnect_reason.is_none()
                && s.live_on
                && let Some(mic) = &s.mic
            {
                mic_level.store(mic.level().to_bits(), Ordering::Relaxed);
                for chunk in mic.drain() {
                    if let Err(e) = s.client.send_audio(&chunk) {
                        disconnect_reason = Some(e);
                        break;
                    }
                }
            }

            // Capture screen frames ONLY while Live voice or a task is actively running (zero idle capture!).
            if disconnect_reason.is_none() && (s.live_on || s.task_active) && !s.paused {
                let interval = if s.live_on {
                    Duration::from_millis(1000)
                } else {
                    Duration::from_millis(1200)
                };
                if s.last_frame_at.elapsed() >= interval {
                    if let Err(e) = s.client.capture_once() {
                        let _ = ev_tx.send(WorkerEvent::Log(format!("Frame skipped: {e}")));
                    }
                    s.last_frame_at = Instant::now();
                }
            }

            // Drain incoming WebSocket events (text + binary VoiceOut audio).
            let mut got_event = had_cmd;
            if disconnect_reason.is_none() {
                for _ in 0..16 {
                    match s.client.pump(Duration::from_millis(1)) {
                        Ok(None) => break,
                        Ok(Some(ev)) => {
                            got_event = true;
                            handle_brain_event(s, ev, &ev_tx, &voice_active, &mic_level);
                        }
                        Err(e) => {
                            disconnect_reason = Some(e);
                            break;
                        }
                    }
                }
            }
            if got_event {
                wake_ui();
            }

            // Also drain any stale confirm replies.
            while s.confirm_rx.try_recv().is_ok() {}
        }

        if let Some(reason) = disconnect_reason {
            if let Some(mut s) = active.take() {
                if let Some(sp) = &s.speaker {
                    sp.flush();
                }
                let _ = s.client.release_input();
            }
            voice_active.store(false, Ordering::Relaxed);
            mic_level.store(0, Ordering::Relaxed);
            let _ = ev_tx.send(WorkerEvent::Disconnected(reason));
            let _ = ev_tx.send(WorkerEvent::State(AgentState::Disconnected));
            wake_ui();
        }
    }
}

#[cfg(windows)]
fn handle_brain_event(
    s: &mut ActiveSession,
    ev: BrainEvent,
    ev_tx: &Sender<WorkerEvent>,
    voice_active: &Arc<AtomicBool>,
    mic_level: &Arc<AtomicU32>,
) {
    match ev {
        BrainEvent::Label(l) => {
            let st = match l.label.as_str() {
                "Thinking" => AgentState::Thinking,
                "Working" => AgentState::Executing,
                "Waiting for you" => AgentState::WaitingApproval,
                "Paused" => AgentState::Paused,
                "Listening" => {
                    if s.live_on {
                        AgentState::Listening
                    } else if s.task_active {
                        AgentState::Thinking
                    } else {
                        AgentState::Idle
                    }
                }
                _ => AgentState::Idle,
            };
            let _ = ev_tx.send(WorkerEvent::State(st));
        }
        BrainEvent::Say(say) => {
            let _ = ev_tx.send(WorkerEvent::Say(say.text));
        }
        BrainEvent::TaskUpdated(t) => {
            match t.state.as_str() {
                "done" => {
                    s.task_active = false;
                    let _ = ev_tx.send(WorkerEvent::State(if s.live_on {
                        AgentState::Listening
                    } else {
                        AgentState::Completed
                    }));
                }
                "stopped" => {
                    s.task_active = false;
                    let _ = ev_tx.send(WorkerEvent::State(if s.live_on {
                        AgentState::Listening
                    } else {
                        AgentState::Paused
                    }));
                }
                "active" => {
                    s.task_active = true;
                }
                _ => {}
            }
        }
        BrainEvent::LiveState(ls) => {
            s.live_on = ls.on;
            voice_active.store(ls.on, Ordering::Relaxed);
            if !ls.on {
                if let Some(sp) = &s.speaker {
                    sp.flush();
                }
                s.mic = None;
                s.speaker = None;
                mic_level.store(0, Ordering::Relaxed);
            }
            let _ = ev_tx.send(WorkerEvent::LiveState {
                on: ls.on,
                provider: ls.provider.unwrap_or_default(),
                error: ls.error,
            });
            let _ = ev_tx.send(WorkerEvent::State(if ls.on {
                AgentState::Listening
            } else {
                AgentState::Idle
            }));
        }
        BrainEvent::LiveTranscript(tr) => {
            let _ = ev_tx.send(WorkerEvent::Transcript {
                role: tr.role,
                text: tr.text,
                is_final: tr.is_final.unwrap_or(false),
            });
        }
        BrainEvent::LiveActivity(act) => {
            // Instant hardware barge-in flush when Gemini Live reports interruption!
            if (act.interrupted == Some(true) || (act.who == "user" && act.active))
                && let Some(sp) = &s.speaker
            {
                sp.flush();
            }
        }
        BrainEvent::Error(e) => {
            let _ = ev_tx.send(WorkerEvent::Log(format!("Brain ({}): {}", e.code, e.message)));
            if e.code != "audio" {
                s.task_active = false;
                let _ = ev_tx.send(WorkerEvent::State(AgentState::Error));
            }
        }
        _ => {}
    }
}

/// Separate channel for immediate confirmation replies while the session worker
/// is inside `Client::ConfirmHandler`.
static CONFIRM_REPLY_TX: std::sync::OnceLock<std::sync::Mutex<Option<Sender<(String, bool)>>>> =
    std::sync::OnceLock::new();

pub fn submit_confirm_reply(confirm_id: String, approved: bool) {
    if let Some(m) = CONFIRM_REPLY_TX.get()
        && let Ok(g) = m.lock()
        && let Some(tx) = g.as_ref()
    {
        let _ = tx.send((confirm_id, approved));
    }
}

#[cfg(windows)]
fn open_session(
    params: SessionParams,
    overlay: &OverlayHandle,
    input_focused: &Arc<AtomicBool>,
    ev_tx: &Sender<WorkerEvent>,
) -> Result<ActiveSession, String> {
    let target = match &params.target_app {
        Some(name) if !name.trim().is_empty() => Some(win::find_target(name.trim())?),
        _ => None,
    };
    let backends = win::backends(target)?;
    let monitor = win::monitor::Monitor::start()?;

    let mut cfg = ClientConfig::new(CLIENT_NAME);
    cfg.mode = params.mode;
    cfg.drive_consent = params.mode == Mode::Drive && params.drive_consent;
    cfg.enable_draw = params.overlays_enabled;
    cfg.enable_live = true;
    cfg.action_speed = params.action_speed;
    cfg.overlay_ttl_ms = params.overlay_ttl_ms;
    if let (Some(name), Some(binding)) = (params.target_app.as_ref().filter(|s| !s.trim().is_empty()), target) {
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding,
            name: name.trim().to_string(),
        };
    }

    let transport = WsTransport::connect(&params.brain_url, Duration::from_secs(5))?;
    let mut client = Client::new(cfg, transport, backends);
    client.set_input_focused_flag(input_focused.clone());
    client.set_user_monitor(Box::new(move || monitor.drain()));

    let ev_obs = ev_tx.clone();
    client.set_observer(Box::new(move |line| {
        let _ = ev_obs.send(WorkerEvent::Log(line.to_string()));
    }));

    let ov = overlay.clone();
    client.set_overlay_handler(Box::new(move |op| ov.apply(op)));

    let (confirm_tx, confirm_rx) = mpsc::channel::<(String, bool)>();
    let (cb_tx, cb_rx) = mpsc::channel::<(String, bool)>();
    let slot = CONFIRM_REPLY_TX.get_or_init(|| std::sync::Mutex::new(None));
    if let Ok(mut g) = slot.lock() {
        *g = Some(cb_tx);
    }
    let ev_conf = ev_tx.clone();
    client.set_confirm_handler(Box::new(move |req: &ConfirmRequest| {
        let _ = ev_conf.send(WorkerEvent::State(AgentState::WaitingApproval));
        let _ = ev_conf.send(WorkerEvent::ConfirmRequest {
            confirm_id: req.confirm_id.clone(),
            summary: req.summary.clone(),
            countdown_s: req.countdown_s,
        });
        let timeout = Duration::from_secs_f64(req.countdown_s.clamp(1.0, 120.0));
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            let rem = deadline.saturating_duration_since(Instant::now());
            match cb_rx.recv_timeout(rem.min(Duration::from_millis(150))) {
                Ok((id, approved)) if id == req.confirm_id => return approved,
                Ok(_) => continue,
                Err(mpsc::RecvTimeoutError::Timeout) => continue,
                Err(mpsc::RecvTimeoutError::Disconnected) => return false,
            }
        }
        false
    }));

    let created = client.start(Duration::from_secs(5))?;
    if let Some(mem) = build_memory_text(&params.custom_instructions, params.target_app.as_deref()) {
        let _ = client.set_memory(&mem);
    }

    let _ = ev_tx.send(WorkerEvent::Connected {
        session_id: created.session,
        provider: created.provider.unwrap_or_else(|| "gemini".into()),
        decider: created.decider.unwrap_or_else(|| "local".into()),
    });
    let _ = confirm_tx; // kept for symmetry

    Ok(ActiveSession {
        client,
        confirm_rx,
        params,
        mic: None,
        speaker: None,
        live_on: false,
        task_active: false,
        paused: false,
        paused_at: None,
        last_frame_at: Instant::now() - Duration::from_secs(5),
    })
}
