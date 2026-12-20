//! The OS seams. Each client implements these for its platform; `fakes`
//! implements them for tests on any OS.

use crate::plan::PlannedEvent;
use crate::privacy::{AxNode, CapturePlan, ProcessProbe, TargetBinding, WindowInfo};
use crate::protocol::{AxElement, DisplayInfo, Mode};

/// One encoded frame.
#[derive(Debug, Clone)]
pub struct Frame {
    pub jpeg: Vec<u8>,
    pub width: u32,
    pub height: u32,
    /// The process the pixels came from: Some(binding) for a Private-mode
    /// frame built only from that process's windows, None for full screen.
    pub owner: Option<TargetBinding>,
}

pub trait Capture {
    fn displays(&self) -> Vec<DisplayInfo>;
    /// `[x, y, w, h]` of a display in global points.
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]>;
    /// Top-level windows with their owning process (for Private mode).
    fn windows(&self) -> Vec<WindowInfo>;
    /// Capture what `plan` allows: its region, masked to `plan.keep` when set.
    /// Windows: Windows.Graphics.Capture (per window in Private mode).
    /// Linux: X11 per-window capture, or the ScreenCast portal on Wayland.
    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String>;
    /// Immediately release active OS capture streams so capture indicators
    /// (such as Windows's yellow screen-recording border) disappear at once.
    fn stop_capture(&mut self) {}
}

#[derive(Debug, Clone, PartialEq)]
pub enum AxAction {
    Press,
    Focus,
    Insert(String),
}

pub trait Accessibility {
    /// The bound target's accessibility tree, rects in pixels of the frame
    /// that shows `region` at `frame` size. Reads only that process.
    /// Windows: UI Automation. Linux: AT-SPI.
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String>;
    /// Act on an element without the pointer (invoke, focus, set value).
    /// Returns the `observed.via` value: ax-press, ax-focus, ax-insert, ax-value.
    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String>;
    /// Full-screen mode: accessibility snapshot of the active foreground
    /// window (falling back to the topmost non-client window when the assistant
    /// bar itself has focus, always excluding password fields). Returns
    /// `(binding, active_window_label, nodes)`. Never invoked in Private mode.
    fn foreground_tree(
        &mut self,
        _region: [f64; 4],
        _frame: [u32; 2],
    ) -> Result<Option<(TargetBinding, Option<String>, Vec<AxNode>)>, String> {
        Ok(None)
    }
}

pub trait Input {
    /// `input_backend` in session.create.
    fn name(&self) -> &'static str;
    /// Post events. Background mode delivers to `target` only (no pointer
    /// takeover); drive mode posts system input. Returns `observed.via`.
    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String>;
    /// Keys and buttons the agent holds down now (`plan::Held::names`). A
    /// backend that posts system input tracks them, leaves them out of its
    /// "user holds a modifier" check, and lets go of them in `release_all`.
    fn held(&self) -> Vec<String> {
        Vec::new()
    }
    /// Let go of everything the agent holds; returns what was released. The
    /// session calls it on Esc twice, user takeover, a failed post, `release
    /// all` and exit. A backend whose post fails part way through also
    /// releases before returning the error.
    fn release_all(&mut self) -> Result<Vec<String>, String> {
        Ok(Vec::new())
    }
}

/// Opens or politely closes an application by name without passing through a shell,
/// and handles safe native OS actions (HTTP(S) URLs, window focus/tiling, media keys).
pub trait AppLauncher {
    fn open_app(&mut self, name: &str) -> Result<&'static str, String>;
    fn close_app(&mut self, _name: &str) -> Result<&'static str, String> {
        Err("close_unsupported".into())
    }
    fn open_url(&mut self, _url: &str) -> Result<&'static str, String> {
        Err("url_unsupported".into())
    }
    fn focus_window(&mut self, _target: &str) -> Result<&'static str, String> {
        Err("focus_unsupported".into())
    }
    fn arrange_window(&mut self, _target: &str, _layout: &str) -> Result<&'static str, String> {
        Err("arrange_unsupported".into())
    }
    fn media_action(&mut self, _action: &str) -> Result<&'static str, String> {
        Err("media_unsupported".into())
    }
}

/// Default for clients that do not implement app launching yet.
pub struct NoAppLauncher;

impl AppLauncher for NoAppLauncher {
    fn open_app(&mut self, _name: &str) -> Result<&'static str, String> {
        Err("bad_command: this client cannot open apps or folders yet".into())
    }
}

/// Every OS seam a client needs, boxed so the session is OS-neutral.
pub struct Backends {
    pub capture: Box<dyn Capture>,
    pub ax: Box<dyn Accessibility>,
    pub input: Box<dyn Input>,
    pub probe: Box<dyn ProcessProbe>,
    pub launcher: Box<dyn AppLauncher>,
}
