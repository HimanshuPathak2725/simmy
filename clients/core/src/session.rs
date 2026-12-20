//! One client session with the brain: send frames and element tables, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults are the safe ones: dry-run mode (plan, post nothing), full-screen
//! capture unless the user picks Private mode, confirmations denied by a
//! client without UI, Esc twice stops everything.

use std::collections::VecDeque;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::{Value, json};

use crate::backend::{AxAction, Backends};
use crate::draw::{self, OverlayItem, OverlayOp, OverlayShape};
use crate::lines::{self, Line};
use crate::media::{self, MediaKind};
use crate::plan::{self, ActionSpeed, Mapping};
use crate::privacy::{self, CaptureScope, FrameGuard, TargetBinding};
use crate::protocol::*;
use crate::safety::{self, ConfirmPolicy, Decision, InputArbiter, UserEvent, UserEventKind};
use crate::transport::{Incoming, Transport};

#[derive(Debug, Clone)]
pub struct ClientConfig {
    /// `client` in session.create, e.g. "openskydive-windows/0.1".
    pub client_name: String,
    pub mode: Mode,
    pub scope: CaptureScope,
    pub drive_consent: bool,
    pub confirm: ConfirmPolicy,
    /// `platform` in session.create (macos, windows, linux): the brain plans
    /// ctrl shortcuts on Windows and Linux. From the client name by default.
    pub platform: Option<String>,
    /// Advertise `draw` capability and route draw commands to the overlay handler.
    pub enable_draw: bool,
    /// Advertise `live` + `voice.out` capabilities for Gemini Live bidirectional audio.
    pub enable_live: bool,
    /// Action / mouse glide speed (Deliberate, Balanced, Fast).
    pub action_speed: ActionSpeed,
    /// Default overlay auto-fade duration in ms.
    pub overlay_ttl_ms: u64,
}

impl ClientConfig {
    pub fn new(client_name: &str) -> Self {
        ClientConfig {
            client_name: client_name.to_string(),
            mode: Mode::DryRun,
            scope: CaptureScope::FullScreen { display: 1 },
            drive_consent: false,
            confirm: ConfirmPolicy::Deny,
            platform: platform_of(client_name).map(str::to_string),
            enable_draw: false,
            enable_live: false,
            action_speed: ActionSpeed::Fast,
            overlay_ttl_ms: draw::DEFAULT_TTL_MS,
        }
    }
}

/// Drains the user's input since the last call (the OS monitor).
pub type UserMonitor = Box<dyn FnMut() -> Vec<UserEvent>>;

/// Interactive confirmation callback (GUI approval modal). Returning `false`
/// denies the action (fail-closed).
pub type ConfirmHandler = Box<dyn FnMut(&ConfirmRequest) -> bool>;

/// Live line observer called as events, commands, and replies happen.
pub type EventObserver = Box<dyn FnMut(&str)>;

/// Desktop overlay callback receiving global-pixel [`OverlayOp`] instructions.
pub type OverlayHandler = Box<dyn FnMut(OverlayOp) -> Result<(), String>>;

/// Agent spoken audio callback receiving raw 24 kHz mono PCM16 bytes (`MediaKind::VoiceOut`).
pub type VoiceOutHandler = Box<dyn FnMut(&[u8])>;

const KEEP_FRAMES: usize = 16;
const KEEP_TABLES: usize = 8;

pub struct Client<T: Transport> {
    pub cfg: ClientConfig,
    t: T,
    b: Backends,
    started: Instant,
    ids: u64,
    pub session: Option<String>,
    seq: u32,
    audio_seq: u32,
    frames: VecDeque<(u32, Mapping)>,
    guard: FrameGuard,
    tables: VecDeque<(String, Vec<AxElement>)>,
    last_table: Option<(Vec<AxElement>, [u32; 2])>,
    table_serial: u32,
    arbiter: InputArbiter,
    in_flight: Vec<String>,
    stopped: bool,
    paused_by_user: bool,
    last_pointer: Option<(f64, f64)>,
    /// When true, Esc presses are inside Simmy's own input box and do not fire
    /// the global Esc-twice kill switch.
    input_focused: Option<Arc<AtomicBool>>,
    /// The OS user-input monitor (low-level hooks on Windows), polled between
    /// brain messages and before every command, so takeover and Esc twice
    /// fire while a batch runs.
    monitor: Option<UserMonitor>,
    /// Interactive confirmation callback (used when a GUI consent/approval flow is attached).
    confirm_handler: Option<ConfirmHandler>,
    /// Optional real-time event observer for streaming UI updates.
    observer: Option<EventObserver>,
    /// Optional desktop overlay renderer for draw commands and `ink.draw`.
    overlay_handler: Option<OverlayHandler>,
    /// Optional speaker playback callback for `MediaKind::VoiceOut` audio.
    voice_out_handler: Option<VoiceOutHandler>,
    /// Local-only notes (never sent to the brain or a model).
    pub log: Vec<String>,
    pub said: Vec<String>,
    pub labels: Vec<String>,
    pub results: Vec<CommandResult>,
}

impl<T: Transport> Client<T> {
    pub fn new(cfg: ClientConfig, t: T, b: Backends) -> Self {
        let guard = FrameGuard::new(&cfg.scope);
        Client {
            cfg,
            t,
            b,
            started: Instant::now(),
            ids: 0,
            session: None,
            seq: 0,
            audio_seq: 0,
            frames: VecDeque::new(),
            guard,
            tables: VecDeque::new(),
            last_table: None,
            table_serial: 0,
            arbiter: InputArbiter::new(),
            in_flight: Vec::new(),
            stopped: false,
            paused_by_user: false,
            last_pointer: None,
            input_focused: None,
            monitor: None,
            confirm_handler: None,
            observer: None,
            overlay_handler: None,
            voice_out_handler: None,
            log: Vec::new(),
            said: Vec::new(),
            labels: Vec::new(),
            results: Vec::new(),
        }
    }

    pub fn now(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    /// Attach an interactive human-approval callback for `confirm.request`.
    pub fn set_confirm_handler(&mut self, handler: ConfirmHandler) {
        self.confirm_handler = Some(handler);
    }

    /// Attach a real-time observer for status, say, error, and step lines.
    pub fn set_observer(&mut self, observer: EventObserver) {
        self.observer = Some(observer);
    }

    fn emit_line(&mut self, line: impl AsRef<str>) {
        if let Some(obs) = self.observer.as_mut() {
            obs(line.as_ref());
        }
    }

    /// Attach an interactive desktop overlay handler for `draw` and `ink.draw`.
    pub fn set_overlay_handler(&mut self, handler: OverlayHandler) {
        self.overlay_handler = Some(handler);
    }

    /// Attach a speaker output callback for incoming Gemini Live 24 kHz PCM16 audio.
    pub fn set_voice_out_handler(&mut self, handler: VoiceOutHandler) {
        self.voice_out_handler = Some(handler);
    }

    /// Share Simmy's text-input focus flag so Esc inside the input field does not
    /// trigger the global Esc-twice emergency stop.
    pub fn set_input_focused_flag(&mut self, flag: Arc<AtomicBool>) {
        self.input_focused = Some(flag);
    }

    pub fn stopped(&self) -> bool {
        self.stopped
    }

    pub fn paused_by_user(&self) -> bool {
        self.paused_by_user
    }

    /// Resume a persistent session after manual stop or user takeover.
    pub fn resume_after_stop(&mut self) {
        self.stopped = false;
        self.paused_by_user = false;
        self.arbiter.kill.reset();
    }

    /// Immediately release active OS capture streams so capture indicators
    /// (such as Windows's yellow capture border) disappear right away.
    pub fn stop_capture(&mut self) {
        self.b.capture.stop_capture();
    }

    /// Send an immediate emergency stop to the brain and release held input.
    pub fn send_user_stop(&mut self) -> Result<Vec<String>, String> {
        self.stopped = true;
        self.b.capture.stop_capture();
        let released = self.release_input();
        let nack = InputNack {
            scope: NackScope::Escape,
            cmd_ids: self.in_flight.clone(),
            released: released.clone(),
        };
        self.in_flight.clear();
        let _ = self.send(ev::INPUT_NACK, &nack);
        Ok(released)
    }

    /// Stream one chunk of 24 kHz mono PCM16 microphone audio (`MediaKind::AudioIn`).
    pub fn send_audio(&mut self, pcm_24k: &[u8]) -> Result<(), String> {
        if pcm_24k.is_empty() {
            return Ok(());
        }
        self.audio_seq = self.audio_seq.wrapping_add(1);
        self.t
            .send_binary(media::encode(MediaKind::AudioIn, self.now(), self.audio_seq, pcm_24k))
    }

    /// Start a Gemini Live bidirectional voice+video session on this connection.
    pub fn start_live(&mut self, provider: Option<&str>) -> Result<(), String> {
        let data = match provider {
            Some(p) => json!({ "provider": p }),
            None => json!({}),
        };
        self.send(ev::LIVE_START, &data)
    }

    /// Stop the active Gemini Live voice session without closing this connection.
    pub fn stop_live(&mut self) -> Result<(), String> {
        self.send(ev::LIVE_STOP, &json!({}))
    }

    /// Signal microphone pause/mute so Gemini Live flushes server VAD immediately.
    pub fn send_audio_end(&mut self) -> Result<(), String> {
        self.send(ev::INPUT_AUDIO_END, &json!({}))
    }

    /// Report an overlay event (`cleared`, `dismissed`, `paused`, `resumed`) to the brain.
    pub fn send_draw_event(&mut self, kind: &str, ids: Vec<String>, by: &str) -> Result<(), String> {
        self.send(ev::DRAW_EVENT, &json!({ "kind": kind, "ids": ids, "by": by }))
    }

    fn send(&mut self, kind: &str, data: &impl Serialize) -> Result<(), String> {
        self.ids += 1;
        let text = encode(kind, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_text(text)
    }

    fn binding(&self) -> Option<TargetBinding> {
        self.cfg.scope.binding()
    }

    /// Send `session.create` and wait for `session.created`.
    pub fn start(&mut self, timeout: Duration) -> Result<SessionCreated, String> {
        let mut modes = vec![Mode::DryRun];
        if self.cfg.mode != Mode::DryRun {
            modes.push(self.cfg.mode);
        }
        let target_app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => Some(name.clone()),
            CaptureScope::FullScreen { .. } => None,
        };
        let mut capabilities = vec![CAPABILITIES[0].to_string()];
        if target_app.is_some() {
            capabilities.push(CAPABILITIES[1].to_string()); // element tables need a bound target
        }
        if self.cfg.enable_live {
            capabilities.push("live".into());
            capabilities.push("voice.out".into());
        }
        if self.cfg.enable_draw {
            capabilities.push("draw".into());
        }
        let create = SessionCreate {
            client: self.cfg.client_name.clone(),
            displays: self.b.capture.displays(),
            modes,
            mode: self.cfg.mode,
            input_backend: if self.cfg.mode.posts_nothing() {
                "dry-run".into()
            } else {
                self.b.input.name().into()
            },
            target_app,
            capabilities,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
            platform: self.cfg.platform.clone(),
        };
        self.send(ev::SESSION_CREATE, &create)?;
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if let Some(BrainEvent::SessionCreated(c)) = self.pump(deadline - Instant::now())? {
                return Ok(c);
            }
        }
        Err("no session.created from the brain".into())
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        self.send(ev::INPUT_TEXT_APPEND, &json!({ "text": text }))
    }

    /// Send private planner context supplied by the local client. App-scoped
    /// notes are never sent unless the client has a Private-mode target.
    pub fn set_memory(&mut self, text: &str) -> Result<(), String> {
        if text.chars().count() > 2_000 {
            return Err("memory context is too long".into());
        }
        self.send(ev::MEMORY_SET, &json!({ "text": text }))
    }

    /// Capture and send one frame if the scope allows it, then the target's
    /// element table (Private mode). Returns whether a frame was sent.
    pub fn capture_once(&mut self) -> Result<bool, String> {
        if self.stopped || self.guard.tripped().is_some() {
            return Ok(false);
        }
        let display = self.cfg.scope.display();
        let bounds = self.b.capture.display_bounds(display).ok_or("unknown display")?;
        let windows = self.b.capture.windows();
        let plan = match privacy::plan_capture(&self.cfg.scope, bounds, &windows) {
            Ok(p) => p,
            Err(why) => {
                self.log.push(format!("no frame: {why:?}"));
                return Ok(false);
            }
        };
        let frame = self.b.capture.grab(display, &plan)?;
        if !self.guard.allow(frame.owner, self.b.probe.as_ref()) {
            self.b.capture.stop_capture();
            self.log
                .push(format!("capture stopped: {}", self.guard.tripped().unwrap_or("guard")));
            return Ok(false);
        }
        self.seq += 1;
        let seq = self.seq;
        let size = [frame.width, frame.height];
        self.t
            .send_binary(media::encode(MediaKind::ScreenFrame, self.now(), seq, &frame.jpeg))?;
        let private = plan.keep.is_some();
        let meta = FrameMeta {
            seq,
            width: frame.width,
            height: frame.height,
            display,
            scale: frame.width as f64 / plan.region[2],
            changed_rect: None,
            region: private.then_some(plan.region),
            windows: plan.windows,
        };
        self.send(ev::FRAME_META, &meta)?;
        self.frames.push_back((
            seq,
            Mapping {
                region: plan.region,
                frame: size,
            },
        ));
        while self.frames.len() > KEEP_FRAMES {
            self.frames.pop_front();
        }
        if let Some(target) = self.binding() {
            self.send_table(target, seq, plan.region, size)?;
        }
        Ok(true)
    }

    fn send_table(&mut self, target: TargetBinding, seq: u32, region: [f64; 4], size: [u32; 2]) -> Result<(), String> {
        let tree = self.b.ax.tree(target, region, size)?;
        let (elements, truncated) = privacy::element_table(&tree, target, size);
        if self.last_table.as_ref() == Some(&(elements.clone(), size))
            && let Some((table, _)) = self.tables.back()
        {
            let table = table.clone();
            return self.send(
                ev::AX_ELEMENTS,
                &AxElements {
                    table,
                    frame_seq: seq,
                    frame: size,
                    elements: None,
                    truncated: None,
                    unchanged: Some(true),
                },
            );
        }
        self.table_serial += 1;
        let table = format!("t{}", self.table_serial);
        self.tables.push_back((table.clone(), elements.clone()));
        while self.tables.len() > KEEP_TABLES {
            self.tables.pop_front();
        }
        self.last_table = Some((elements.clone(), size));
        self.send(
            ev::AX_ELEMENTS,
            &AxElements {
                table,
                frame_seq: seq,
                frame: size,
                elements: Some(elements),
                truncated: truncated.then_some(true),
                unchanged: None,
            },
        )
    }

    /// Receive and handle at most one message.
    pub fn pump(&mut self, timeout: Duration) -> Result<Option<BrainEvent>, String> {
        let text = match self.t.recv(timeout)? {
            None => return Ok(None),
            Some(Incoming::Binary(bytes)) => {
                if let Ok((MediaKind::VoiceOut, _ts, _seq, payload)) = media::decode(&bytes)
                    && let Some(handler) = self.voice_out_handler.as_mut()
                {
                    handler(payload);
                }
                return Ok(None);
            }
            Some(Incoming::Closed) => return Err("brain closed the session".into()),
            Some(Incoming::Text(t)) => t,
        };
        let event = BrainEvent::parse(&text)?;
        self.handle(&event)?;
        Ok(Some(event))
    }

    fn handle(&mut self, event: &BrainEvent) -> Result<(), String> {
        match event {
            BrainEvent::SessionCreated(c) => self.session = Some(c.session.clone()),
            BrainEvent::Label(l) => {
                self.labels.push(l.label.clone());
                self.emit_line(format!("status: {}", l.label));
            }
            BrainEvent::Say(s) => {
                self.said.push(s.text.clone());
                self.emit_line(format!("say: {}", s.text));
            }
            BrainEvent::Error(e) => {
                let msg = format!("brain error {}: {}", e.code, e.message);
                self.log.push(msg.clone());
                self.emit_line(msg);
            }
            BrainEvent::Commands(c) => {
                let mut results: Vec<CommandResult> = Vec::new();
                for (i, cmd) in c.cmds.iter().enumerate() {
                    // In flight: this command and the ones after it.
                    self.in_flight = c.cmds[i..].iter().map(|c| c.cmd_id.clone()).collect();
                    // The user moves first: a takeover or Esc twice since the
                    // last command NACKs the rest, which then never run.
                    if self.poll_user()? != Decision::Ignore {
                        let at = self.now();
                        results.extend(c.cmds[i..].iter().map(|c| CommandResult {
                            cmd_id: c.cmd_id.clone(),
                            ok: false,
                            at,
                            error: Some("bad_command: interrupted by the user".into()),
                            observed: None,
                        }));
                        break;
                    }
                    let res = self.execute(cmd);
                    if res.ok {
                        let via = res
                            .observed
                            .as_ref()
                            .and_then(|v| v.get("via"))
                            .and_then(|v| v.as_str())
                            .unwrap_or("ok");
                        self.emit_line(format!("step {}: {} -> ok ({via})", cmd.cmd_id, cmd.line));
                    } else {
                        let err = res.error.as_deref().unwrap_or("failed");
                        self.emit_line(format!("step {}: {} -> error ({err})", cmd.cmd_id, cmd.line));
                    }
                    results.push(res);
                }
                self.in_flight.clear();
                self.results.extend(results.iter().cloned());
                self.send(ev::COMMAND_RESULTS, &CommandResults { results })?;
            }
            BrainEvent::ConfirmRequest(r) => {
                let approved = if self.stopped {
                    false
                } else if let Some(handler) = self.confirm_handler.as_mut() {
                    handler(r)
                } else {
                    self.cfg.confirm == ConfirmPolicy::Approve
                };
                // Re-check stop state in case Esc twice fired during confirmation wait.
                let _ = self.poll_user();
                let approved = approved && !self.stopped;
                let verdict = if approved { "approved" } else { "denied" };
                let note = format!("confirm {verdict}: {}", r.summary);
                self.log.push(note.clone());
                self.emit_line(note);
                self.send(
                    ev::CONFIRM_REPLY,
                    &ConfirmReply {
                        confirm_id: r.confirm_id.clone(),
                        approved,
                    },
                )?;
            }
            BrainEvent::AxQuery(q) => {
                // Private mode: strictly only the bound target's elements.
                // Full-screen mode: inspect the active foreground window (or topmost
                // non-Simmy window if Simmy's bar has focus), excluding password fields,
                // for instant ~25 ms pixel-exact targeting & window context.
                let mut fg_app: Option<String> = None;
                let (elements, frame) = match (self.binding(), self.frames.back().map(|(_, m)| *m)) {
                    (Some(target), Some(m)) => {
                        let tree = self.b.ax.tree(target, m.region, m.frame)?;
                        (privacy::element_table(&tree, target, m.frame).0, Some(m.frame))
                    }
                    (None, Some(m)) => match self.b.ax.foreground_tree(m.region, m.frame) {
                        Ok(Some((fg_binding, label, tree))) => {
                            fg_app = label;
                            (privacy::element_table(&tree, fg_binding, m.frame).0, Some(m.frame))
                        }
                        _ => (Vec::new(), None),
                    },
                    _ => (Vec::new(), None),
                };
                let app = match &self.cfg.scope {
                    CaptureScope::Private { name, .. } => Some(name.clone()),
                    CaptureScope::FullScreen { .. } => fg_app,
                };
                self.send(
                    ev::AX_RESULT,
                    &AxResult {
                        query_id: q.query_id.clone(),
                        app,
                        elements,
                        frame,
                    },
                )?;
            }
            BrainEvent::InkDraw(ink) => {
                if let (Some(handler), Some((_, m))) = (self.overlay_handler.as_mut(), self.frames.back().copied())
                    && let Ok(op) = draw::from_ink_draw(ink, &m)
                {
                    let _ = handler(op);
                }
            }
            BrainEvent::LiveState(st) => {
                let state_str = if st.on { "on" } else { "off" };
                let prov = st.provider.as_deref().unwrap_or("gemini-live");
                let err = st
                    .error
                    .as_deref()
                    .map(|e| format!(" ({e})"))
                    .unwrap_or_default();
                self.emit_line(format!("live {state_str}: {prov}{err}"));
            }
            BrainEvent::LiveTranscript(tr) => {
                if tr.is_final == Some(true) {
                    self.emit_line(format!("live {}: {}", tr.role, tr.text));
                }
            }
            BrainEvent::LiveActivity(_) | BrainEvent::TaskUpdated(_) | BrainEvent::Other(_) => {}
        }
        Ok(())
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        let outcome = self.run(c);
        let at = self.now();
        match outcome {
            Ok(observed) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: true,
                at,
                error: None,
                observed: Some(observed),
            },
            Err(error) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: false,
                at,
                error: Some(error),
                observed: None,
            },
        }
    }

    fn run(&mut self, c: &WireCommand) -> Result<Value, String> {
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
        }
        let line = lines::parse(&c.line).map_err(|e| format!("bad_command: {e}"))?;
        if let Line::Draw { raw } = &line {
            return self.run_draw(c, raw);
        }
        if !line.posts_input() {
            return Ok(json!({ "via": "noop" }));
        }
        let target = self.binding();
        // A full-screen Background session has no bound app until one is
        // launched. Allow explicit launcher/window/media verbs in that state
        // so the user can launch/manage apps or media without pointer input.
        let open_to_start_app = self.cfg.mode == Mode::Background
            && target.is_none()
            && matches!(
                &line,
                Line::Open { .. }
                    | Line::Close { .. }
                    | Line::OpenUrl { .. }
                    | Line::FocusWindow { .. }
                    | Line::ArrangeWindow { .. }
                    | Line::Media { .. }
            )
            && c.mode.map(|mode| mode == self.cfg.mode).unwrap_or(true);
        if !open_to_start_app {
            safety::check_mode(self.cfg.mode, c.mode, self.cfg.drive_consent, target.is_some())?;
        }
        if line.is_element() {
            return self.run_element(c, &line);
        }
        if matches!(&line, Line::Release { key } if key == "all") {
            if self.cfg.mode == Mode::DryRun {
                return Ok(json!({ "via": "dry-run", "planned": ["release all"] }));
            }
            let released = self.release_input();
            return Ok(json!({ "via": "hid-events", "released": released }));
        }
        if let Line::Open { target } = &line {
            return self.open(target);
        }
        if let Line::Close { target } = &line {
            return self.close_app(target);
        }
        if let Line::OpenUrl { url } = &line {
            return self.open_url(url);
        }
        if let Line::FocusWindow { target } = &line {
            return self.focus_win(target);
        }
        if let Line::ArrangeWindow { target, layout } = &line {
            return self.arrange_win(target, layout);
        }
        if let Line::Media { action } = &line {
            return self.media(action);
        }
        let seq = c.frame_seq.or(c.seq).ok_or("no_frame_mapping")?;
        let mapping = self
            .frames
            .iter()
            .find(|(s, _)| *s == seq)
            .map(|(_, m)| *m)
            .ok_or("no_frame_mapping")?;
        let events = if self.cfg.mode == Mode::Drive {
            plan::plan_with_speed(&line, &mapping, self.cfg.action_speed, self.last_pointer)?
        } else {
            plan::plan(&line, &mapping)?
        };
        if let Some((gx, gy)) = events.iter().rev().find_map(|e| match *e {
            plan::PlannedEvent::MouseMove { x, y } => Some((x, y)),
            _ => None,
        }) {
            self.last_pointer = Some((gx, gy));
            // Live monochrome action pill & drag-path arrow on the desktop overlay when acting.
            if self.cfg.mode != Mode::DryRun
                && let Some(handler) = self.overlay_handler.as_mut()
            {
                match &line {
                    Line::Drag { x1, y1, x2, y2 } => {
                        if let (Ok((gx1, gy1)), Ok((gx2, gy2))) =
                            (mapping.to_global(*x1, *y1), mapping.to_global(*x2, *y2))
                        {
                            let _ = handler(OverlayOp::Add(OverlayItem {
                                id: Some("_simmy_drag".into()),
                                shape: OverlayShape::Arrow {
                                    x1: gx1,
                                    y1: gy1,
                                    x2: gx2,
                                    y2: gy2,
                                    straight: true,
                                },
                                color: [245, 245, 247, 235],
                                width: 2.5,
                                label: Some("Dragging".into()),
                                keep: false,
                                ttl_ms: 1100,
                            }));
                        }
                    }
                    Line::Stroke { points } => {
                        if let Some(&(sx, sy)) = points.first()
                            && let Ok((gx0, gy0)) = mapping.to_global(sx, sy)
                        {
                            let _ = handler(OverlayOp::Add(OverlayItem {
                                id: Some("_simmy_action".into()),
                                shape: OverlayShape::Point { x: gx0, y: gy0 },
                                color: [245, 245, 247, 235],
                                width: 2.5,
                                label: Some("Drawing".into()),
                                keep: false,
                                ttl_ms: 900,
                            }));
                        }
                    }
                    Line::Click { .. } => {
                        let _ = handler(OverlayOp::Add(OverlayItem {
                            id: Some("_simmy_action".into()),
                            shape: OverlayShape::Point { x: gx, y: gy },
                            color: [245, 245, 247, 235],
                            width: 2.5,
                            label: Some("Click".into()),
                            keep: false,
                            ttl_ms: 850,
                        }));
                    }
                    Line::Double { .. } => {
                        let _ = handler(OverlayOp::Add(OverlayItem {
                            id: Some("_simmy_action".into()),
                            shape: OverlayShape::Point { x: gx, y: gy },
                            color: [245, 245, 247, 235],
                            width: 2.5,
                            label: Some("Double-click".into()),
                            keep: false,
                            ttl_ms: 850,
                        }));
                    }
                    _ => {
                        let _ = handler(OverlayOp::Add(OverlayItem {
                            id: Some("_simmy_action".into()),
                            shape: OverlayShape::Point { x: gx, y: gy },
                            color: [245, 245, 247, 235],
                            width: 2.5,
                            label: None,
                            keep: false,
                            ttl_ms: 900,
                        }));
                    }
                }
            }
        }
        if self.cfg.mode == Mode::DryRun {
            let planned: Vec<String> = events.iter().map(ToString::to_string).collect();
            return Ok(json!({ "via": "dry-run", "planned": planned }));
        }
        match self.b.input.post(&events, self.cfg.mode, target) {
            Ok(via) => Ok(json!({ "via": via })),
            Err(e) => {
                // Part of the events may have gone out: let go of anything
                // the agent still holds before reporting the failure.
                let released = self.release_input();
                if !released.is_empty() {
                    self.log.push(format!("released after a failed post: {released:?}"));
                }
                Err(e)
            }
        }
    }

    /// Let go of every key and button the agent holds (drive mode). Returns
    /// the names released; a failure is logged, never fatal.
    pub fn release_input(&mut self) -> Vec<String> {
        if self.cfg.mode.posts_nothing() {
            return Vec::new();
        }
        match self.b.input.release_all() {
            Ok(names) => names,
            Err(e) => {
                self.log.push(format!("release failed: {e}"));
                Vec::new()
            }
        }
    }

    /// The OS user-input monitor, polled between brain messages and before
    /// every command.
    pub fn set_user_monitor(&mut self, monitor: UserMonitor) {
        self.monitor = Some(monitor);
    }

    /// Feed everything the user did since the last poll to the session.
    /// Returns the strongest decision (KillAll over Interrupt over Ignore).
    pub fn poll_user(&mut self) -> Result<Decision, String> {
        let events = match self.monitor.as_mut() {
            Some(m) => m(),
            None => return Ok(Decision::Ignore),
        };
        let mut strongest = Decision::Ignore;
        for e in events {
            match self.on_user_event(e)? {
                Decision::KillAll => strongest = Decision::KillAll,
                Decision::Interrupt if strongest == Decision::Ignore => strongest = Decision::Interrupt,
                _ => {}
            }
        }
        Ok(strongest)
    }

    /// `open "name"`: no input events. A session with a target app opens only
    /// that app (`Notepad` is `notepad.exe`). Dry-run plans it; acting delegates
    /// to the platform launcher.
    fn open(&mut self, name: &str) -> Result<Value, String> {
        let app = |s: &str| s.trim().to_lowercase().trim_end_matches(".exe").to_string();
        if let CaptureScope::Private { name: target, .. } = &self.cfg.scope
            && app(name) != app(target)
        {
            return Err("off_target_app".into());
        }
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": ["open"] }));
        }
        let via = self.b.launcher.open_app(name)?;
        Ok(json!({ "via": via }))
    }

    /// `close "name"`: politely close an app's window(s) without raw input
    /// events. A session with a Private target app closes only that app.
    /// Dry-run plans it; acting delegates to the platform launcher.
    fn close_app(&mut self, name: &str) -> Result<Value, String> {
        let app = |s: &str| s.trim().to_lowercase().trim_end_matches(".exe").to_string();
        if let CaptureScope::Private { name: target, .. } = &self.cfg.scope
            && app(name) != app(target)
        {
            return Err("off_target_app".into());
        }
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": ["close"] }));
        }
        let via = self.b.launcher.close_app(name)?;
        Ok(json!({ "via": via }))
    }

    /// `url "https://..."`: open a validated HTTP(S) URL in the default browser.
    /// Refused in Private mode to preserve single-app isolation.
    fn open_url(&mut self, url: &str) -> Result<Value, String> {
        if matches!(&self.cfg.scope, CaptureScope::Private { .. }) {
            return Err("off_target_app".into());
        }
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": ["url"] }));
        }
        let via = self.b.launcher.open_url(url)?;
        Ok(json!({ "via": via }))
    }

    /// `focus_win "target"`: focus/restore a top-level window. Private mode
    /// permits focusing only the bound target app.
    fn focus_win(&mut self, name: &str) -> Result<Value, String> {
        let app = |s: &str| s.trim().to_lowercase().trim_end_matches(".exe").to_string();
        if let CaptureScope::Private { name: target, .. } = &self.cfg.scope
            && app(name) != app(target)
        {
            return Err("off_target_app".into());
        }
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": ["focus_win"] }));
        }
        let via = self.b.launcher.focus_window(name)?;
        Ok(json!({ "via": via }))
    }

    /// `arrange "target" <layout>`: tile, center, maximize, minimize, or restore
    /// a window. Private mode permits arranging only the bound target app.
    fn arrange_win(&mut self, name: &str, layout: &str) -> Result<Value, String> {
        let app = |s: &str| s.trim().to_lowercase().trim_end_matches(".exe").to_string();
        if let CaptureScope::Private { name: target, .. } = &self.cfg.scope
            && app(name) != app(target)
        {
            return Err("off_target_app".into());
        }
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": [format!("arrange {layout}")] }));
        }
        let via = self.b.launcher.arrange_window(name, layout)?;
        Ok(json!({ "via": via }))
    }

    /// `media <action>`: dispatch a system media/volume key.
    fn media(&mut self, action: &str) -> Result<Value, String> {
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": [format!("media {action}")] }));
        }
        let via = self.b.launcher.media_action(action)?;
        Ok(json!({ "via": via }))
    }

    fn run_draw(&mut self, c: &WireCommand, raw: &str) -> Result<Value, String> {
        let Some(handler) = self.overlay_handler.as_mut() else {
            return Ok(json!({ "via": "noop" }));
        };
        let seq = c.frame_seq.or(c.seq);
        let mapping = seq
            .and_then(|s| self.frames.iter().find(|(k, _)| *k == s).map(|(_, m)| *m))
            .or_else(|| self.frames.back().map(|(_, m)| *m))
            .unwrap_or(Mapping {
                region: [0.0, 0.0, 1920.0, 1080.0],
                frame: [1280, 720],
            });
        let resolved_el = c.element.as_ref().and_then(|r| {
            self.tables
                .iter()
                .find(|(t, _)| *t == r.table)
                .and_then(|(_, tbl)| tbl.iter().find(|e| e.n == Some(r.n)))
                .cloned()
        });
        let op = draw::parse_draw_line(raw, &mapping, resolved_el.as_ref(), self.cfg.overlay_ttl_ms)?;
        handler(op)?;
        Ok(json!({ "via": "overlay" }))
    }

    fn run_element(&mut self, c: &WireCommand, line: &Line) -> Result<Value, String> {
        let target = self.binding().ok_or("no_target_app")?;
        let r = c.element.as_ref().ok_or("bad_command: element line without a table")?;
        let n = match line {
            Line::PressElement { n } | Line::TypeElement { n, .. } | Line::FocusElement { n } => *n,
            _ => unreachable!(),
        };
        if n != r.n {
            return Err("bad_command: element id differs from the table reference".into());
        }
        let (_, table) = self.tables.iter().find(|(t, _)| *t == r.table).ok_or("stale_target")?;
        let el = table.iter().find(|e| e.n == Some(n)).cloned().ok_or("stale_target")?;
        // Re-read: the element must still be there with the same role, name and frame.
        let m = self.frames.back().map(|(_, m)| *m).ok_or("no_frame_mapping")?;
        let tree = self.b.ax.tree(target, m.region, m.frame)?;
        let (now, _) = privacy::element_table(&tree, target, m.frame);
        let same = |e: &AxElement| {
            e.role == el.role
                && (
                    e.title.as_ref(),
                    e.label.as_ref(),
                    e.placeholder.as_ref(),
                    e.id.as_ref(),
                ) == (
                    el.title.as_ref(),
                    el.label.as_ref(),
                    el.placeholder.as_ref(),
                    el.id.as_ref(),
                )
                && (e.x - el.x).abs() <= 1
                && (e.y - el.y).abs() <= 1
                && (e.w - el.w).abs() <= 1
                && (e.h - el.h).abs() <= 1
        };
        let current = now.into_iter().find(same).ok_or("stale_target")?;
        let action = match line {
            Line::PressElement { .. } => AxAction::Press,
            Line::FocusElement { .. } => AxAction::Focus,
            Line::TypeElement { text, .. } => AxAction::Insert(text.clone()),
            _ => unreachable!(),
        };
        if current.enabled == Some(false) && action != AxAction::Focus {
            return Err("element_disabled".into());
        }
        let read_back = json!({ "role": current.role, "title": current.title, "label": current.label });
        if self.cfg.mode == Mode::DryRun {
            let verb = match action {
                AxAction::Press => "press",
                AxAction::Focus => "focus",
                AxAction::Insert(_) => "insert",
            };
            return Ok(json!({ "via": "dry-run", "planned": [format!("ax {verb} #{n}")], "element": read_back }));
        }
        let via = self.b.ax.act(target, &current, &action)?;
        Ok(json!({ "via": via, "element": read_back }))
    }

    /// Feed one user input event from the OS monitor. Esc twice stops the
    /// session for good; other user input NACKs what is in flight.
    ///
    /// Takeover follows the macOS client: it applies while commands are in
    /// flight or the agent holds a key or button, and not in background or
    /// guide mode (the user keeps working elsewhere there). Esc twice applies
    /// in every mode. Both let go of whatever the agent holds.
    pub fn on_user_event(&mut self, e: UserEvent) -> Result<Decision, String> {
        // Ignore Esc presses when typing inside Simmy's own input box (Skydive spec).
        if matches!(e.kind, UserEventKind::KeyDown { escape: true })
            && self
                .input_focused
                .as_ref()
                .is_some_and(|f| f.load(Ordering::Relaxed))
        {
            return Ok(Decision::Ignore);
        }
        let interrupts = !matches!(self.cfg.mode, Mode::Background | Mode::Guide);
        let busy = interrupts && (!self.in_flight.is_empty() || !self.b.input.held().is_empty());
        let d = self.arbiter.observe(e, busy);
        let scope = match d {
            Decision::Ignore => return Ok(d),
            Decision::Interrupt => {
                self.paused_by_user = true;
                self.emit_line("interrupted: user input detected (takeover)");
                NackScope::UserInput
            }
            Decision::KillAll => {
                self.stopped = true;
                self.b.capture.stop_capture();
                self.emit_line("stopped: Esc pressed twice");
                NackScope::Escape
            }
        };
        let released = self.release_input();
        let nack = InputNack {
            scope,
            cmd_ids: self.in_flight.clone(),
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        Ok(d)
    }

    /// `client.state` with the pointer and held keys. `frontmost` is the
    /// frontmost app instance; only the target's name is ever sent.
    pub fn send_state(
        &mut self,
        held: Vec<String>,
        pointer: Point,
        frontmost: Option<TargetBinding>,
    ) -> Result<(), String> {
        let state = ClientState {
            held,
            frontmost_app: privacy::frontmost_for_wire(frontmost, &self.cfg.scope),
            pointer,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
        };
        self.send(ev::CLIENT_STATE, &state)
    }
}

/// Exit, an error or a panic: never leave a capture stream open or a key/button down.
impl<T: Transport> Drop for Client<T> {
    fn drop(&mut self) {
        self.b.capture.stop_capture();
        let _ = self.release_input();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fakes::{self, FakeLauncher};
    use crate::transport::mem_pair;

    fn wire_cmd(line: &str, mode: Mode) -> WireCommand {
        WireCommand {
            cmd_id: "c1".into(),
            line: line.into(),
            frame_seq: None,
            seq: None,
            mode: Some(mode),
            target: None,
            element: None,
        }
    }

    #[test]
    fn stop_capture_is_exposed_and_called_on_drop() {
        let (client_end, _brain_end) = mem_pair();
        let (backends, handles) = fakes::backends(None);
        let mut client = Client::new(ClientConfig::new("openskydive-windows/0.1"), client_end, backends);
        assert_eq!(*handles.stops.borrow(), 0);
        client.stop_capture();
        assert_eq!(*handles.stops.borrow(), 1);
        drop(client);
        assert_eq!(*handles.stops.borrow(), 2);
    }

    #[test]
    fn close_respects_mode_dry_run_and_private_target() {
        let (client_end, _brain_end) = mem_pair();
        let (mut backends, _handles) = fakes::backends(None);
        let launcher = FakeLauncher::default();
        let calls = launcher.calls.clone();
        backends.launcher = Box::new(launcher);

        // DryRun plans close without invoking launcher.
        let mut dry = Client::new(ClientConfig::new("openskydive-windows/0.1"), client_end, backends);
        let res = dry.run(&wire_cmd(r#"close "Notepad""#, Mode::DryRun)).unwrap();
        assert_eq!(res, json!({ "via": "dry-run", "planned": ["close"] }));
        assert!(calls.borrow().is_empty());

        // Full-screen Background allows close.
        let (client_end, _brain_end) = mem_pair();
        let (mut backends, _handles) = fakes::backends(None);
        let launcher = FakeLauncher::default();
        let calls = launcher.calls.clone();
        backends.launcher = Box::new(launcher);
        let mut cfg = ClientConfig::new("openskydive-windows/0.1");
        cfg.mode = Mode::Background;
        let mut bg = Client::new(cfg, client_end, backends);
        let res = bg.run(&wire_cmd(r#"close "Notepad""#, Mode::Background)).unwrap();
        assert_eq!(res, json!({ "via": "fake-close" }));
        assert_eq!(*calls.borrow(), ["close:Notepad"]);

        // Drive mode with consent allows close.
        let (client_end, _brain_end) = mem_pair();
        let (mut backends, _handles) = fakes::backends(None);
        let launcher = FakeLauncher::default();
        let calls = launcher.calls.clone();
        backends.launcher = Box::new(launcher);
        let mut cfg = ClientConfig::new("openskydive-windows/0.1");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        let mut drive = Client::new(cfg, client_end, backends);
        let res = drive.run(&wire_cmd(r#"close "Chrome""#, Mode::Drive)).unwrap();
        assert_eq!(res, json!({ "via": "fake-close" }));
        assert_eq!(*calls.borrow(), ["close:Chrome"]);

        // Private mode enforces off_target_app on close.
        let target = TargetBinding { pid: 10, start_time: 1 };
        let (client_end, _brain_end) = mem_pair();
        let (mut backends, _handles) = fakes::backends(Some(target));
        let launcher = FakeLauncher::default();
        let calls = launcher.calls.clone();
        backends.launcher = Box::new(launcher);
        let mut cfg = ClientConfig::new("openskydive-windows/0.1");
        cfg.mode = Mode::Background;
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: target,
            name: "Notepad".into(),
        };
        let mut priv_client = Client::new(cfg, client_end, backends);
        assert_eq!(
            priv_client.run(&wire_cmd(r#"close "Chrome""#, Mode::Background)),
            Err("off_target_app".into())
        );
        let res = priv_client
            .run(&wire_cmd(r#"close "notepad.exe""#, Mode::Background))
            .unwrap();
        assert_eq!(res, json!({ "via": "fake-close" }));
        assert_eq!(*calls.borrow(), ["close:notepad.exe"]);
    }

    #[test]
    fn native_os_verbs_respect_dry_run_modes_and_private_isolation() {
        // 1. DryRun plans all 4 verbs without calling the launcher.
        let (client_end, _brain_end) = mem_pair();
        let (mut backends, _handles) = fakes::backends(None);
        let launcher = FakeLauncher::default();
        let calls = launcher.calls.clone();
        backends.launcher = Box::new(launcher);
        let mut dry = Client::new(ClientConfig::new("openskydive-windows/0.1"), client_end, backends);
        assert_eq!(
            dry.run(&wire_cmd(r#"url "https://example.com""#, Mode::DryRun))
                .unwrap(),
            json!({ "via": "dry-run", "planned": ["url"] })
        );
        assert_eq!(
            dry.run(&wire_cmd(r#"focus_win "Chrome""#, Mode::DryRun)).unwrap(),
            json!({ "via": "dry-run", "planned": ["focus_win"] })
        );
        assert_eq!(
            dry.run(&wire_cmd(r#"arrange "Chrome" left"#, Mode::DryRun)).unwrap(),
            json!({ "via": "dry-run", "planned": ["arrange left"] })
        );
        assert_eq!(
            dry.run(&wire_cmd("media play_pause", Mode::DryRun)).unwrap(),
            json!({ "via": "dry-run", "planned": ["media play_pause"] })
        );
        assert!(calls.borrow().is_empty());

        // 2. Full-screen Background allows all 4 verbs.
        let (client_end, _brain_end) = mem_pair();
        let (mut backends, _handles) = fakes::backends(None);
        let launcher = FakeLauncher::default();
        let calls = launcher.calls.clone();
        backends.launcher = Box::new(launcher);
        let mut cfg = ClientConfig::new("openskydive-windows/0.1");
        cfg.mode = Mode::Background;
        let mut bg = Client::new(cfg, client_end, backends);
        assert_eq!(
            bg.run(&wire_cmd(r#"url "https://example.com""#, Mode::Background))
                .unwrap(),
            json!({ "via": "fake-url" })
        );
        assert_eq!(
            bg.run(&wire_cmd(r#"focus_win "Chrome""#, Mode::Background)).unwrap(),
            json!({ "via": "fake-focus" })
        );
        assert_eq!(
            bg.run(&wire_cmd(r#"arrange "_active" top-right"#, Mode::Background))
                .unwrap(),
            json!({ "via": "fake-arrange" })
        );
        assert_eq!(
            bg.run(&wire_cmd("media vol_up", Mode::Background)).unwrap(),
            json!({ "via": "fake-media" })
        );
        assert_eq!(
            *calls.borrow(),
            [
                "url:https://example.com",
                "focus:Chrome",
                "arrange:_active:top-right",
                "media:vol_up"
            ]
        );

        // 3. Drive mode with consent allows all 4 verbs; without consent refuses.
        let (client_end, _brain_end) = mem_pair();
        let (mut backends, _handles) = fakes::backends(None);
        let launcher = FakeLauncher::default();
        let calls = launcher.calls.clone();
        backends.launcher = Box::new(launcher);
        let mut cfg = ClientConfig::new("openskydive-windows/0.1");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = false;
        let mut no_consent = Client::new(cfg, client_end, backends);
        assert!(no_consent.run(&wire_cmd("media mute", Mode::Drive)).is_err());
        assert!(calls.borrow().is_empty());

        let (client_end, _brain_end) = mem_pair();
        let (mut backends, _handles) = fakes::backends(None);
        let launcher = FakeLauncher::default();
        let calls = launcher.calls.clone();
        backends.launcher = Box::new(launcher);
        let mut cfg = ClientConfig::new("openskydive-windows/0.1");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        let mut drive = Client::new(cfg, client_end, backends);
        assert_eq!(
            drive
                .run(&wire_cmd(r#"arrange "VS Code" center"#, Mode::Drive))
                .unwrap(),
            json!({ "via": "fake-arrange" })
        );
        assert_eq!(*calls.borrow(), ["arrange:VS Code:center"]);

        // 4. Private mode refuses OpenUrl and off-target FocusWindow / ArrangeWindow.
        let target = TargetBinding { pid: 10, start_time: 1 };
        let (client_end, _brain_end) = mem_pair();
        let (mut backends, _handles) = fakes::backends(Some(target));
        let launcher = FakeLauncher::default();
        let calls = launcher.calls.clone();
        backends.launcher = Box::new(launcher);
        let mut cfg = ClientConfig::new("openskydive-windows/0.1");
        cfg.mode = Mode::Background;
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: target,
            name: "Notepad".into(),
        };
        let mut priv_client = Client::new(cfg, client_end, backends);
        assert_eq!(
            priv_client.run(&wire_cmd(r#"url "https://example.com""#, Mode::Background)),
            Err("off_target_app".into())
        );
        assert_eq!(
            priv_client.run(&wire_cmd(r#"focus_win "Chrome""#, Mode::Background)),
            Err("off_target_app".into())
        );
        assert_eq!(
            priv_client.run(&wire_cmd(r#"arrange "Chrome" left"#, Mode::Background)),
            Err("off_target_app".into())
        );
        assert_eq!(
            priv_client.run(&wire_cmd(r#"arrange "_active" left"#, Mode::Background)),
            Err("off_target_app".into())
        );
        // On-target focus & arrange and system media are permitted.
        assert_eq!(
            priv_client
                .run(&wire_cmd(r#"focus_win "notepad.exe""#, Mode::Background))
                .unwrap(),
            json!({ "via": "fake-focus" })
        );
        assert_eq!(
            priv_client
                .run(&wire_cmd(r#"arrange "Notepad" right"#, Mode::Background))
                .unwrap(),
            json!({ "via": "fake-arrange" })
        );
        assert_eq!(
            priv_client.run(&wire_cmd("media mute", Mode::Background)).unwrap(),
            json!({ "via": "fake-media" })
        );
        assert_eq!(
            *calls.borrow(),
            ["focus:notepad.exe", "arrange:Notepad:right", "media:mute"]
        );
    }

    #[test]
    fn emits_monochrome_drag_arrow_and_click_labels_on_overlay() {
        let (client_end, _brain_end) = mem_pair();
        let (backends, _handles) = fakes::backends(None);
        let mut cfg = ClientConfig::new("openskydive-windows/0.1");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        let mut client = Client::new(cfg, client_end, backends);
        client.capture_once().unwrap();

        let emitted = std::rc::Rc::new(std::cell::RefCell::new(Vec::<OverlayOp>::new()));
        let sink = emitted.clone();
        client.set_overlay_handler(Box::new(move |op| {
            sink.borrow_mut().push(op);
            Ok(())
        }));

        let mut cmd = wire_cmd("drag 100 100 400 300", Mode::Drive);
        cmd.frame_seq = Some(1);
        client.run(&cmd).unwrap();

        let mut click_cmd = wire_cmd("click 200 150", Mode::Drive);
        click_cmd.frame_seq = Some(1);
        client.run(&click_cmd).unwrap();

        let mut dbl_cmd = wire_cmd("double 220 180", Mode::Drive);
        dbl_cmd.frame_seq = Some(1);
        client.run(&dbl_cmd).unwrap();

        let ops = emitted.borrow();
        assert_eq!(ops.len(), 3);
        let OverlayOp::Add(drag_item) = &ops[0] else {
            panic!("expected drag overlay item");
        };
        assert_eq!(drag_item.id.as_deref(), Some("_simmy_drag"));
        assert_eq!(drag_item.label.as_deref(), Some("Dragging"));
        assert_eq!(drag_item.ttl_ms, 1100);
        assert_eq!(drag_item.color, [245, 245, 247, 235]);
        assert!(matches!(drag_item.shape, OverlayShape::Arrow { straight: true, .. }));

        let OverlayOp::Add(click_item) = &ops[1] else {
            panic!("expected click overlay item");
        };
        assert_eq!(click_item.id.as_deref(), Some("_simmy_action"));
        assert_eq!(click_item.label.as_deref(), Some("Click"));
        assert_eq!(click_item.ttl_ms, 850);

        let OverlayOp::Add(dbl_item) = &ops[2] else {
            panic!("expected double-click overlay item");
        };
        assert_eq!(dbl_item.id.as_deref(), Some("_simmy_action"));
        assert_eq!(dbl_item.label.as_deref(), Some("Double-click"));
        assert_eq!(dbl_item.ttl_ms, 850);
    }

    #[test]
    fn runs_drag_path_stroke_in_dry_run_and_drive_with_drawing_overlay() {
        // 1. DryRun plans drag_path without posting OS input or emitting overlay.
        let (client_end, _brain_end) = mem_pair();
        let (backends, handles) = fakes::backends(None);
        let mut dry = Client::new(ClientConfig::new("openskydive-windows/0.1"), client_end, backends);
        dry.capture_once().unwrap();
        let mut dry_cmd = wire_cmd("drag_path 100 100 250 50 400 100", Mode::DryRun);
        dry_cmd.frame_seq = Some(1);
        let dry_res = dry.run(&dry_cmd).unwrap();
        assert_eq!(dry_res["via"], "dry-run");
        let planned = dry_res["planned"].as_array().unwrap();
        assert_eq!(planned.len(), 5);
        assert!(planned[1].as_str().unwrap() == "mouse_down left");
        assert!(planned[4].as_str().unwrap() == "mouse_up left");
        assert!(handles.posted.borrow().is_empty());

        // 2. Drive mode with consent posts continuous brush-down events and emits monochrome "Drawing" point at start.
        let (client_end, _brain_end) = mem_pair();
        let (backends, handles) = fakes::backends(None);
        let mut cfg = ClientConfig::new("openskydive-windows/0.1");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        let mut drive = Client::new(cfg, client_end, backends);
        drive.capture_once().unwrap();

        let emitted = std::rc::Rc::new(std::cell::RefCell::new(Vec::<OverlayOp>::new()));
        let sink = emitted.clone();
        drive.set_overlay_handler(Box::new(move |op| {
            sink.borrow_mut().push(op);
            Ok(())
        }));

        let mut stroke_cmd = wire_cmd("drag_path 100 200 300 100 500 200 100 200", Mode::Drive);
        stroke_cmd.frame_seq = Some(1);
        let drive_res = drive.run(&stroke_cmd).unwrap();
        assert_eq!(drive_res["via"], "hid-events");
        assert!(!handles.posted.borrow().is_empty());

        let ops = emitted.borrow();
        assert_eq!(ops.len(), 1);
        let OverlayOp::Add(item) = &ops[0] else {
            panic!("expected drawing overlay point");
        };
        assert_eq!(item.id.as_deref(), Some("_simmy_action"));
        assert_eq!(item.label.as_deref(), Some("Drawing"));
        assert_eq!(item.ttl_ms, 900);
        assert_eq!(item.color, [245, 245, 247, 235]);
        assert!(matches!(item.shape, OverlayShape::Point { .. }));
    }
}
