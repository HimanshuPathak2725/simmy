//! Persistent Windows session worker connecting Simmy's floating UI directly
//! to the local Gemini-only brain, native Windows.Graphics.Capture, UIA,
//! SendInput, low-level hooks, native transparent overlay, and native winmm
//! bidirectional audio (Gemini Live).

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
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
use openskydive_windows::win::audio::{MicStream, SpeakerStream, pcm16_rms};
#[cfg(windows)]
use openskydive_windows::win::overlay::OverlayHandle;
#[cfg(windows)]
use openskydive_windows::{CLIENT_NAME, app_notes, win};

/// Acoustic echo tail guard (ms) after speaker audio stops playing so a laptop's
/// built-in microphone never feeds Simmy's own voice back into Gemini 3.8 Live.
#[cfg(windows)]
const SPEAKER_ECHO_TAIL_MS: u64 = 650;

/// When Live is connected in text-only mode (mic off) and idle for this long
/// after finishing a reply, automatically close WGC capture so Windows removes
/// the yellow screen-recording border until the next request.
#[cfg(windows)]
const IDLE_CAPTURE_RELEASE_S: u64 = 4;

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
            AgentState::Executing => "Working",
            AgentState::WaitingApproval => "Approval needed",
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
    pub echo_guard: bool,
}

#[allow(dead_code)]
pub enum WorkerCmd {
    Connect(SessionParams),
    SendText(String),
    StartVoice { live_spec: String, with_mic: bool },
    StopMic,
    StopVoice,
    SetMicMuted(bool),
    SetEchoGuard(bool),
    StopTask,
    StopCapture,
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
        mic_on: bool,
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
    ActionStatus(String),
    Cooldown {
        seconds: u32,
        reason: String,
    },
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
    /// Epoch-relative ms of the last incoming VoiceOut audio chunk (for echo guard).
    last_voice_out_ms: Arc<AtomicU64>,
    epoch: Instant,
    speaker_guard_until: Option<Instant>,
    barge_in_streak: u8,
    live_on: bool,
    live_provider: String,
    task_active: bool,
    capture_active: bool,
    last_activity_at: Instant,
    paused: bool,
    paused_at: Option<Instant>,
    last_frame_at: Instant,
}

#[cfg(windows)]
impl ActiveSession {
    fn stop_capture_now(&mut self) {
        if self.capture_active {
            self.client.stop_capture();
            self.capture_active = false;
        }
    }

    fn capture_frame(&mut self) -> Result<bool, String> {
        let sent = self.client.capture_once()?;
        if sent {
            self.capture_active = true;
            self.last_frame_at = Instant::now();
        }
        Ok(sent)
    }

    fn flush_speaker(&mut self) {
        if let Some(sp) = &self.speaker {
            sp.flush();
        }
        self.speaker_guard_until = None;
        self.barge_in_streak = 0;
        self.last_voice_out_ms.store(0, Ordering::Relaxed);
    }

    fn is_echo_guarded(&mut self) -> bool {
        if !self.params.echo_guard {
            return false;
        }
        let now = Instant::now();
        let speaking = self.speaker.as_ref().is_some_and(|sp| sp.is_speaking());
        let last_chunk_ms = self.last_voice_out_ms.load(Ordering::Relaxed);
        let recent_chunk = last_chunk_ms > 0
            && now.duration_since(self.epoch).as_millis() as u64 <= last_chunk_ms + SPEAKER_ECHO_TAIL_MS;
        if speaking || recent_chunk {
            self.speaker_guard_until = Some(now + Duration::from_millis(SPEAKER_ECHO_TAIL_MS));
            return true;
        }
        self.speaker_guard_until.is_some_and(|until| now < until)
    }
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
        let busy = active
            .as_ref()
            .is_some_and(|s| s.mic.is_some() || s.task_active || s.live_on);
        let wait = if busy {
            Duration::from_millis(12)
        } else if active.is_some() {
            Duration::from_millis(60)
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
                        s.flush_speaker();
                        s.mic = None;
                        s.speaker = None;
                        let _ = s.client.stop_live();
                        let _ = s.client.release_input();
                        s.stop_capture_now();
                    }
                    overlay.clear();
                    voice_active.store(false, Ordering::Relaxed);
                    mic_level.store(0, Ordering::Relaxed);
                    return;
                }
                WorkerCmd::Disconnect => {
                    if let Some(mut s) = active.take() {
                        s.flush_speaker();
                        s.mic = None;
                        s.speaker = None;
                        let _ = s.client.stop_live();
                        let _ = s.client.release_input();
                        s.stop_capture_now();
                    }
                    overlay.clear();
                    voice_active.store(false, Ordering::Relaxed);
                    mic_level.store(0, Ordering::Relaxed);
                    let _ = ev_tx.send(WorkerEvent::ActionStatus(String::new()));
                    let _ = ev_tx.send(WorkerEvent::State(AgentState::Disconnected));
                }
                WorkerCmd::StopCapture => {
                    if let Some(s) = active.as_mut()
                        && s.mic.is_none()
                        && !s.task_active
                    {
                        s.stop_capture_now();
                    }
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
                WorkerCmd::SetEchoGuard(enabled) => {
                    if let Some(s) = active.as_mut() {
                        s.params.echo_guard = enabled;
                        if !enabled {
                            s.speaker_guard_until = None;
                            s.barge_in_streak = 0;
                        }
                    }
                }
                WorkerCmd::Connect(params) => {
                    if let Some(mut old) = active.take() {
                        old.flush_speaker();
                        old.mic = None;
                        old.speaker = None;
                        let _ = old.client.stop_live();
                        let _ = old.client.release_input();
                        old.stop_capture_now();
                    }
                    voice_active.store(false, Ordering::Relaxed);
                    mic_level.store(0, Ordering::Relaxed);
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
                        // User typed a new request/steering instruction -> cut off any prior speech cleanly.
                        s.flush_speaker();
                        let _ = ev_tx.send(WorkerEvent::ActionStatus(String::new()));
                        if let Err(e) = s.capture_frame() {
                            let _ = ev_tx.send(WorkerEvent::Log(format!("Capture warning: {e}")));
                        }
                        s.last_activity_at = Instant::now();
                        if let Err(e) = s.client.send_text(&text) {
                            let _ = ev_tx.send(WorkerEvent::Log(format!("Send failed: {e}")));
                            s.stop_capture_now();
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
                        if s.paused || s.client.stopped() {
                            s.client.resume_after_stop();
                            s.paused = false;
                            s.paused_at = None;
                        }
                        if s.live_on {
                            if with_mic && s.mic.is_none() {
                                match MicStream::start() {
                                    Ok(m) => {
                                        m.set_muted(false);
                                        mic_muted.store(false, Ordering::Relaxed);
                                        s.mic = Some(m);
                                        s.last_activity_at = Instant::now();
                                        let _ = s.capture_frame();
                                        let _ = ev_tx.send(WorkerEvent::LiveState {
                                            on: true,
                                            mic_on: true,
                                            provider: s.live_provider.clone(),
                                            error: None,
                                        });
                                        let _ = ev_tx.send(WorkerEvent::State(AgentState::Listening));
                                    }
                                    Err(e) => {
                                        let _ = ev_tx.send(WorkerEvent::Log(format!("Mic unavailable: {e}")));
                                    }
                                }
                            }
                            continue;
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
                            let last_ms = s.last_voice_out_ms.clone();
                            let epoch = s.epoch;
                            s.client.set_voice_out_handler(Box::new(move |pcm| {
                                let now_ms = Instant::now().duration_since(epoch).as_millis() as u64;
                                last_ms.store(now_ms.max(1), Ordering::Relaxed);
                                sp_c.play(pcm);
                            }));
                        }
                        // Send initial frame before starting Live so gemini-3.8-live immediately sees the desktop.
                        let _ = s.capture_frame();
                        s.last_activity_at = Instant::now();
                        if let Err(e) = s.client.start_live(Some(&live_spec)) {
                            s.stop_capture_now();
                            let _ = ev_tx.send(WorkerEvent::LiveState {
                                on: false,
                                mic_on: false,
                                provider: live_spec,
                                error: Some(e.clone()),
                            });
                            let _ = ev_tx.send(WorkerEvent::Log(format!("Could not start Live session: {e}")));
                        } else {
                            let has_mic = mic.is_some();
                            s.mic = mic;
                            s.speaker = speaker;
                            s.live_on = true;
                            s.live_provider = live_spec;
                            voice_active.store(true, Ordering::Relaxed);
                            let _ = ev_tx.send(WorkerEvent::State(if has_mic {
                                AgentState::Listening
                            } else {
                                AgentState::Thinking
                            }));
                        }
                    }
                }
                WorkerCmd::StopMic => {
                    if let Some(s) = active.as_mut() {
                        if s.mic.is_some() {
                            s.mic = None;
                            mic_level.store(0, Ordering::Relaxed);
                            if s.live_on {
                                let _ = s.client.send_audio_end();
                            }
                        }
                        if !s.task_active {
                            s.stop_capture_now();
                        }
                        let _ = ev_tx.send(WorkerEvent::LiveState {
                            on: s.live_on,
                            mic_on: false,
                            provider: s.live_provider.clone(),
                            error: None,
                        });
                        if !s.task_active {
                            let _ = ev_tx.send(WorkerEvent::State(AgentState::Idle));
                        }
                    }
                }
                WorkerCmd::StopVoice => {
                    if let Some(s) = active.as_mut() {
                        s.flush_speaker();
                        s.mic = None;
                        s.speaker = None;
                        s.live_on = false;
                        s.live_provider.clear();
                        voice_active.store(false, Ordering::Relaxed);
                        mic_level.store(0, Ordering::Relaxed);
                        let _ = s.client.stop_live();
                        if !s.task_active {
                            s.stop_capture_now();
                        }
                        let _ = ev_tx.send(WorkerEvent::LiveState {
                            on: false,
                            mic_on: false,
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
                        s.flush_speaker();
                        s.mic = None;
                        mic_level.store(0, Ordering::Relaxed);
                        let released = s.client.send_user_stop().unwrap_or_default();
                        s.task_active = false;
                        s.paused = true;
                        s.paused_at = Some(Instant::now());
                        s.stop_capture_now();
                        if !released.is_empty() {
                            let _ = ev_tx.send(WorkerEvent::Log(format!("Released held input: {}", released.join(", "))));
                        }
                        if s.live_on {
                            let _ = ev_tx.send(WorkerEvent::LiveState {
                                on: true,
                                mic_on: false,
                                provider: s.live_provider.clone(),
                                error: None,
                            });
                        }
                        let _ = ev_tx.send(WorkerEvent::ActionStatus(String::new()));
                        let _ = ev_tx.send(WorkerEvent::EmergencyStop);
                        let _ = ev_tx.send(WorkerEvent::State(AgentState::Paused));
                    }
                }
                WorkerCmd::Pause => {
                    if let Some(s) = active.as_mut() {
                        s.flush_speaker();
                        let _ = s.client.send_user_stop();
                        s.task_active = false;
                        s.paused = true;
                        s.paused_at = Some(Instant::now());
                        s.stop_capture_now();
                        let _ = ev_tx.send(WorkerEvent::ActionStatus(String::new()));
                        let _ = ev_tx.send(WorkerEvent::State(AgentState::Paused));
                    }
                }
                WorkerCmd::Resume => {
                    if let Some(s) = active.as_mut() {
                        s.client.resume_after_stop();
                        s.paused = false;
                        s.paused_at = None;
                        let st = if s.mic.is_some() {
                            AgentState::Listening
                        } else {
                            AgentState::Idle
                        };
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

        // 2. Service active session: hooks, echo-guarded mic stream, on-demand screen frames, brain events.
        let mut disconnect_reason: Option<String> = None;
        if let Some(s) = active.as_mut() {
            // Poll user-input hooks (Esc x2 emergency stop + user mouse/keyboard takeover).
            match s.client.poll_user() {
                Ok(Decision::KillAll) => {
                    s.flush_speaker();
                    s.mic = None;
                    s.speaker = None;
                    s.live_on = false;
                    s.live_provider.clear();
                    s.task_active = false;
                    s.paused = true;
                    s.paused_at = Some(Instant::now());
                    s.stop_capture_now();
                    voice_active.store(false, Ordering::Relaxed);
                    mic_level.store(0, Ordering::Relaxed);
                    overlay.clear();
                    let _ = ev_tx.send(WorkerEvent::LiveState {
                        on: false,
                        mic_on: false,
                        provider: String::new(),
                        error: None,
                    });
                    let _ = ev_tx.send(WorkerEvent::ActionStatus(String::new()));
                    let _ = ev_tx.send(WorkerEvent::EmergencyStop);
                    let _ = ev_tx.send(WorkerEvent::State(AgentState::Paused));
                }
                Ok(Decision::Interrupt) => {
                    s.flush_speaker();
                    s.task_active = false;
                    s.paused = true;
                    s.paused_at = Some(Instant::now());
                    if s.mic.is_none() {
                        s.stop_capture_now();
                    }
                    let _ = ev_tx.send(WorkerEvent::ActionStatus(String::new()));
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
                let _ = ev_tx.send(WorkerEvent::State(if s.mic.is_some() {
                    AgentState::Listening
                } else {
                    AgentState::Idle
                }));
            }

            // Pump microphone PCM16 24 kHz chunks to Gemini Live with adaptive speaker
            // Echo Guard and hands-free loud-voice barge-in.
            if disconnect_reason.is_none() && s.live_on && s.mic.is_some() {
                let echo_guarded = s.is_echo_guarded();
                let (chunks, live_mic_lvl) = match &s.mic {
                    Some(mic) => (mic.drain(), mic.level()),
                    None => (Vec::new(), 0.0),
                };
                if echo_guarded {
                    let sp_lvl = s.speaker.as_ref().map(|sp| sp.output_level()).unwrap_or(0.0);
                    let thresh = (sp_lvl * 1.9 + 0.05).max(0.16);
                    let mut barged_in = false;
                    let mut last_sent_rms = 0.0f32;
                    for chunk in chunks {
                        if barged_in {
                            last_sent_rms = pcm16_rms(&chunk);
                            if let Err(e) = s.client.send_audio(&chunk) {
                                disconnect_reason = Some(e);
                                break;
                            }
                            continue;
                        }
                        let chunk_rms = pcm16_rms(&chunk);
                        if chunk_rms >= thresh {
                            s.barge_in_streak = s.barge_in_streak.saturating_add(1);
                            if s.barge_in_streak >= 2 {
                                // ~80 ms of clear near-field human speech over speakers -> instant barge-in!
                                s.flush_speaker();
                                s.barge_in_streak = 0;
                                barged_in = true;
                                last_sent_rms = chunk_rms;
                                if let Err(e) = s.client.send_audio(&chunk) {
                                    disconnect_reason = Some(e);
                                    break;
                                }
                            }
                        } else {
                            // Discard normal speaker bleed below threshold so Simmy never loops on its own voice.
                            s.barge_in_streak = 0;
                        }
                    }
                    if barged_in {
                        mic_level.store(last_sent_rms.to_bits(), Ordering::Relaxed);
                    } else {
                        mic_level.store(0, Ordering::Relaxed);
                    }
                } else {
                    s.barge_in_streak = 0;
                    mic_level.store(live_mic_lvl.to_bits(), Ordering::Relaxed);
                    for chunk in chunks {
                        if let Err(e) = s.client.send_audio(&chunk) {
                            disconnect_reason = Some(e);
                            break;
                        }
                    }
                }
            }

            // Capture screen frames ONLY while mic is live OR a task is actively running (zero idle yellow border!).
            let should_capture = (s.mic.is_some() || s.task_active) && !s.paused;
            if disconnect_reason.is_none() && should_capture {
                let interval = if s.live_on {
                    Duration::from_millis(1000)
                } else {
                    Duration::from_millis(1200)
                };
                if s.last_frame_at.elapsed() >= interval {
                    if let Err(e) = s.capture_frame() {
                        let _ = ev_tx.send(WorkerEvent::Log(format!("Frame skipped: {e}")));
                    }
                }
            } else if s.capture_active
                && s.mic.is_none()
                && !s.task_active
                && s.last_activity_at.elapsed() >= Duration::from_secs(IDLE_CAPTURE_RELEASE_S)
            {
                // Release WGC capture automatically once idle so the Windows yellow border vanishes!
                s.stop_capture_now();
            }

            // Drain incoming WebSocket events (text + binary VoiceOut audio).
            let mut got_event = had_cmd;
            if disconnect_reason.is_none() {
                for _ in 0..24 {
                    match s.client.pump(Duration::from_millis(1)) {
                        Ok(None) => break,
                        Ok(Some(ev)) => {
                            got_event = true;
                            handle_brain_event(s, ev, &ev_tx, &voice_active, &mic_level, &wake_ui);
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
                s.flush_speaker();
                s.mic = None;
                s.speaker = None;
                let _ = s.client.release_input();
                s.stop_capture_now();
            }
            voice_active.store(false, Ordering::Relaxed);
            mic_level.store(0, Ordering::Relaxed);
            let _ = ev_tx.send(WorkerEvent::ActionStatus(String::new()));
            let _ = ev_tx.send(WorkerEvent::Disconnected(reason));
            let _ = ev_tx.send(WorkerEvent::State(AgentState::Disconnected));
            wake_ui();
        }
    }
}

#[cfg(windows)]
fn extract_first_quoted_or_arg(rest: &str) -> Option<&str> {
    let rest = rest.trim();
    if rest.is_empty() {
        return None;
    }
    if let Some(after_quote) = rest.strip_prefix('"') {
        if let Some(end) = after_quote.find('"') {
            let val = after_quote[..end].trim();
            if !val.is_empty() {
                return Some(val);
            }
        }
    }
    rest.split_whitespace().next().filter(|s| !s.is_empty())
}

#[cfg(windows)]
fn describe_action_line(line: &str) -> String {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return "Working…".to_string();
    }
    let mut parts = trimmed.splitn(2, char::is_whitespace);
    let verb = parts.next().unwrap_or("").to_ascii_lowercase();
    let rest = parts.next().unwrap_or("").trim();

    match verb.as_str() {
        "open" => match extract_first_quoted_or_arg(rest) {
            Some(name) => format!("Opening {name}…"),
            None => "Opening app…".to_string(),
        },
        "close" => match extract_first_quoted_or_arg(rest) {
            Some(name) => format!("Closing {name}…"),
            None => "Closing app…".to_string(),
        },
        "url" => "Opening link in browser…".to_string(),
        "focus_win" => match extract_first_quoted_or_arg(rest) {
            Some(name) => format!("Switching to {name}…"),
            None => "Switching window…".to_string(),
        },
        "arrange" => {
            let layout = if let Some(after_open) = rest.strip_prefix('"') {
                after_open
                    .find('"')
                    .and_then(|end| after_open[end + 1..].split_whitespace().next())
            } else {
                let mut toks = rest.split_whitespace();
                let first = toks.next();
                toks.next().or(first)
            };
            match layout {
                Some(l) if !l.is_empty() => format!("Snapping window ({l})…"),
                _ => "Snapping window…".to_string(),
            }
        }
        "media" => match rest.split_whitespace().next() {
            Some(act) if !act.is_empty() => format!("Media control ({act})…"),
            _ => "Media control…".to_string(),
        },
        "drag" => "Dragging…".to_string(),
        "click" | "double" => "Clicking…".to_string(),
        "press" => {
            if rest.starts_with('#') {
                "Clicking…".to_string()
            } else {
                "Pressing shortcut…".to_string()
            }
        }
        "type" => "Typing…".to_string(),
        "scroll" => "Scrolling…".to_string(),
        "box" | "circle" | "arrow" | "step" | "answer" => "Drawing overlay…".to_string(),
        _ => "Working…".to_string(),
    }
}

#[cfg(windows)]
fn parse_retry_seconds(message: &str) -> u32 {
    const DEFAULT_SECS: u32 = 15;
    let tokens: Vec<&str> = message
        .split(|c: char| {
            c.is_whitespace() || matches!(c, ':' | ',' | ';' | '"' | '\'' | '(' | ')' | '[' | ']' | '{' | '}')
        })
        .filter(|s| !s.is_empty())
        .collect();

    for (i, raw) in tokens.iter().enumerate() {
        let tok = raw.trim_matches(|c: char| !c.is_ascii_alphanumeric() && c != '.');
        if tok.is_empty() {
            continue;
        }
        let lower = tok.trim_end_matches('.').to_ascii_lowercase();

        for suffix in ["seconds", "second", "secs", "sec", "s"] {
            if let Some(num_str) = lower.strip_suffix(suffix) {
                let num_str = num_str.trim_end_matches('.');
                if !num_str.is_empty() && num_str.chars().all(|c| c.is_ascii_digit() || c == '.') {
                    if let Ok(val) = num_str.parse::<f64>() {
                        if val.is_finite() && val >= 0.1 {
                            return (val.ceil() as u32).clamp(1, 300);
                        }
                    }
                }
            }
        }

        let num_tok = lower.trim_end_matches('.');
        if !num_tok.is_empty() && num_tok.chars().all(|c| c.is_ascii_digit() || c == '.') {
            if let Ok(val) = num_tok.parse::<f64>() {
                if val.is_finite() && val >= 0.1 {
                    let next_is_sec = tokens.get(i + 1).is_some_and(|next| {
                        let n = next
                            .trim_matches(|c: char| !c.is_ascii_alphanumeric())
                            .to_ascii_lowercase();
                        matches!(n.as_str(), "s" | "sec" | "secs" | "second" | "seconds")
                    });
                    let prev_is_retry_after = i > 0 && {
                        let p = tokens[i - 1]
                            .trim_matches(|c: char| !c.is_ascii_alphanumeric() && c != '-' && c != '_')
                            .to_ascii_lowercase();
                        matches!(p.as_str(), "retry-after" | "retry_after" | "retrydelay" | "retry_delay")
                    };
                    if next_is_sec || prev_is_retry_after {
                        return (val.ceil() as u32).clamp(1, 300);
                    }
                }
            }
        }
    }
    DEFAULT_SECS
}

#[cfg(windows)]
fn detect_rate_limit_cooldown(code: &str, message: &str) -> Option<(u32, String)> {
    let lower_msg = message.to_ascii_lowercase();
    let is_rate_limit = code.eq_ignore_ascii_case("rate_limit")
        || message.contains("429")
        || lower_msg.contains("resource_exhausted")
        || lower_msg.contains("free tier quota");
    if !is_rate_limit {
        return None;
    }
    let seconds = parse_retry_seconds(message);
    let reason = if message.trim().is_empty() {
        "Gemini rate limit reached".to_string()
    } else {
        message.trim().to_string()
    };
    Some((seconds, reason))
}

#[cfg(windows)]
fn handle_brain_event(
    s: &mut ActiveSession,
    ev: BrainEvent,
    ev_tx: &Sender<WorkerEvent>,
    voice_active: &Arc<AtomicBool>,
    mic_level: &Arc<AtomicU32>,
    wake_ui: &Arc<dyn Fn() + Send + Sync>,
) {
    match ev {
        BrainEvent::Commands(cmds) => {
            s.last_activity_at = Instant::now();
            if let Some(primary) = cmds
                .cmds
                .iter()
                .find(|c| {
                    let first = c.line.trim_start().split_whitespace().next().unwrap_or("");
                    !matches!(
                        first.to_ascii_lowercase().as_str(),
                        "say" | "done" | "note" | "task" | "inspect" | "label" | "clear"
                    )
                })
                .or_else(|| cmds.cmds.first())
            {
                let _ = ev_tx.send(WorkerEvent::ActionStatus(describe_action_line(&primary.line)));
                wake_ui();
            }
            // Immediately capture & stream a fresh post-action desktop frame so
            // Gemini 3.8 Live sees the real Windows UI change before speaking!
            let has_window_change = cmds.cmds.iter().any(|c| {
                let lower = c.line.trim_start().to_ascii_lowercase();
                lower.starts_with("open ")
                    || lower.starts_with("url ")
                    || lower.starts_with("focus_win ")
                    || lower.starts_with("arrange ")
            });
            let has_mutating = cmds.cmds.iter().any(|c| {
                let first = c.line.trim_start().split_whitespace().next().unwrap_or("");
                !matches!(
                    first.to_ascii_lowercase().as_str(),
                    "say"
                        | "done"
                        | "note"
                        | "task"
                        | "inspect"
                        | "box"
                        | "circle"
                        | "arrow"
                        | "step"
                        | "label"
                        | "answer"
                        | "clear"
                        | "media"
                )
            });
            if has_mutating && !s.paused && !s.client.stopped() {
                let settle_ms = if has_window_change { 450 } else { 220 };
                thread::sleep(Duration::from_millis(settle_ms));
                let _ = s.capture_frame();
            }
        }
        BrainEvent::Label(l) => {
            let st = match l.label.as_str() {
                "Thinking" => AgentState::Thinking,
                "Working" => AgentState::Executing,
                "Waiting for you" => AgentState::WaitingApproval,
                "Paused" => AgentState::Paused,
                "Listening" => {
                    if s.mic.is_some() {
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
            s.last_activity_at = Instant::now();
            let _ = ev_tx.send(WorkerEvent::Say(say.text));
        }
        BrainEvent::TaskUpdated(t) => {
            s.last_activity_at = Instant::now();
            match t.state.as_str() {
                "done" => {
                    s.task_active = false;
                    if s.mic.is_none() {
                        s.stop_capture_now();
                    }
                    let _ = ev_tx.send(WorkerEvent::ActionStatus(String::new()));
                    let _ = ev_tx.send(WorkerEvent::State(if s.mic.is_some() {
                        AgentState::Listening
                    } else {
                        AgentState::Completed
                    }));
                }
                "stopped" => {
                    s.task_active = false;
                    if s.mic.is_none() {
                        s.stop_capture_now();
                    }
                    let _ = ev_tx.send(WorkerEvent::ActionStatus(String::new()));
                    let _ = ev_tx.send(WorkerEvent::State(if s.mic.is_some() {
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
            s.live_provider = ls.provider.clone().unwrap_or_default();
            voice_active.store(ls.on, Ordering::Relaxed);
            if !ls.on {
                s.flush_speaker();
                s.mic = None;
                s.speaker = None;
                s.task_active = false;
                s.stop_capture_now();
                mic_level.store(0, Ordering::Relaxed);
            }
            let mic_on = ls.on && s.mic.is_some();
            let _ = ev_tx.send(WorkerEvent::LiveState {
                on: ls.on,
                mic_on,
                provider: s.live_provider.clone(),
                error: ls.error,
            });
            let _ = ev_tx.send(WorkerEvent::State(if mic_on {
                AgentState::Listening
            } else {
                AgentState::Idle
            }));
        }
        BrainEvent::LiveTranscript(tr) => {
            s.last_activity_at = Instant::now();
            let is_final = tr.is_final.unwrap_or(false);
            if tr.role == "agent" && is_final {
                // Turn completed cleanly — allow idle WGC capture release when mic is off.
                s.task_active = false;
                let _ = ev_tx.send(WorkerEvent::ActionStatus(String::new()));
                let _ = ev_tx.send(WorkerEvent::State(if s.mic.is_some() {
                    AgentState::Listening
                } else {
                    AgentState::Idle
                }));
            }
            let _ = ev_tx.send(WorkerEvent::Transcript {
                role: tr.role,
                text: tr.text,
                is_final,
            });
        }
        BrainEvent::LiveActivity(act) => {
            s.last_activity_at = Instant::now();
            // Instant hardware barge-in flush when Gemini Live reports interruption!
            if act.interrupted == Some(true) || (act.who == "user" && act.active && !s.params.echo_guard) {
                s.flush_speaker();
            }
        }
        BrainEvent::Error(e) => {
            let _ = ev_tx.send(WorkerEvent::ActionStatus(String::new()));
            let _ = ev_tx.send(WorkerEvent::Log(format!("Brain ({}): {}", e.code, e.message)));
            if let Some((seconds, reason)) = detect_rate_limit_cooldown(&e.code, &e.message) {
                let _ = ev_tx.send(WorkerEvent::Cooldown { seconds, reason });
            }
            if e.code != "audio" {
                s.task_active = false;
                if s.mic.is_none() {
                    s.stop_capture_now();
                }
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
    let _ = confirm_tx;

    Ok(ActiveSession {
        client,
        confirm_rx,
        params,
        mic: None,
        speaker: None,
        last_voice_out_ms: Arc::new(AtomicU64::new(0)),
        epoch: Instant::now(),
        speaker_guard_until: None,
        barge_in_streak: 0,
        live_on: false,
        live_provider: String::new(),
        task_active: false,
        capture_active: false,
        last_activity_at: Instant::now(),
        paused: false,
        paused_at: None,
        last_frame_at: Instant::now() - Duration::from_secs(5),
    })
}

#[cfg(all(test, windows))]
mod tests {
    use super::*;

    #[test]
    fn describe_action_line_covers_all_verbs() {
        assert_eq!(describe_action_line(r#"open "Chrome""#), "Opening Chrome…");
        assert_eq!(describe_action_line(r#"close "Notepad""#), "Closing Notepad…");
        assert_eq!(
            describe_action_line(r#"url "https://example.com""#),
            "Opening link in browser…"
        );
        assert_eq!(
            describe_action_line(r#"focus_win "Visual Studio Code""#),
            "Switching to Visual Studio Code…"
        );
        assert_eq!(
            describe_action_line(r#"arrange "Chrome" left"#),
            "Snapping window (left)…"
        );
        assert_eq!(
            describe_action_line("media play_pause"),
            "Media control (play_pause)…"
        );
        assert_eq!(describe_action_line("drag 100 200 300 400"), "Dragging…");
        assert_eq!(describe_action_line("click 120 340"), "Clicking…");
        assert_eq!(describe_action_line("double 120 340"), "Clicking…");
        assert_eq!(describe_action_line("press #5"), "Clicking…");
        assert_eq!(describe_action_line("press ctrl+c"), "Pressing shortcut…");
        assert_eq!(describe_action_line(r#"type #2 "hello""#), "Typing…");
        assert_eq!(describe_action_line("scroll down 4"), "Scrolling…");
        assert_eq!(describe_action_line(r#"box 10 20 30 40 "btn""#), "Drawing overlay…");
        assert_eq!(describe_action_line("arrow 1 2 3 4"), "Drawing overlay…");
        assert_eq!(describe_action_line("answer 10 20 \"42\""), "Drawing overlay…");
        assert_eq!(describe_action_line("unknown_cmd foo"), "Working…");
    }

    #[test]
    fn detect_rate_limit_cooldown_parses_retry_and_defaults() {
        assert_eq!(detect_rate_limit_cooldown("audio", "mic hiccup"), None);

        let (s1, _) = detect_rate_limit_cooldown(
            "rate_limit",
            "HTTP 429 RESOURCE_EXHAUSTED: Please retry in 12.4s.",
        )
        .unwrap();
        assert_eq!(s1, 13);

        let (s2, _) = detect_rate_limit_cooldown(
            "brain",
            "Free Tier quota exceeded — try again in 25 seconds.",
        )
        .unwrap();
        assert_eq!(s2, 25);

        let (s3, _) = detect_rate_limit_cooldown("brain", "Error 429: RESOURCE_EXHAUSTED").unwrap();
        assert_eq!(s3, 15);

        let (s4, _) = detect_rate_limit_cooldown("rate_limit", r#"{"retryDelay":"28s"}"#).unwrap();
        assert_eq!(s4, 28);
    }
}
