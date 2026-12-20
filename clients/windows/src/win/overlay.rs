//! Native transparent, click-through, multi-monitor, per-monitor DPI v2
//! Windows desktop overlay renderer.
//!
//! Uses a dedicated Win32 layered topmost tool window (`WS_EX_LAYERED |
//! WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`)
//! spanning the entire virtual desktop (`SM_XVIRTUALSCREEN..SM_CYVIRTUALSCREEN`),
//! excluded from `Windows.Graphics.Capture` via `WDA_EXCLUDEFROMCAPTURE`, and
//! composited with per-pixel premultiplied alpha via `UpdateLayeredWindow`.

use std::ffi::c_void;
use std::sync::atomic::{AtomicBool, AtomicIsize, AtomicUsize, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::Arc;
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use openskydive_client_core::draw::{OverlayItem, OverlayOp, OverlayShape};
use windows::Win32::Foundation::{COLORREF, HINSTANCE, HWND, LPARAM, LRESULT, POINT, RECT, SIZE, WPARAM};
use windows::Win32::Graphics::Gdi::{
    AC_SRC_ALPHA, AC_SRC_OVER, BI_RGB, BITMAPINFO, BITMAPINFOHEADER, BLENDFUNCTION, CLEARTYPE_QUALITY,
    CreateCompatibleDC, CreateDIBSection, CreateFontW, DIB_RGB_COLORS, DT_LEFT, DT_NOPREFIX, DT_SINGLELINE,
    DT_WORDBREAK, DeleteDC, DeleteObject, DrawTextW, FONT_CHARSET, FONT_CLIP_PRECISION, FONT_OUTPUT_PRECISION,
    FW_BOLD, FW_SEMIBOLD, GetDC, ReleaseDC, SelectObject, SetBkMode, SetTextColor, TRANSPARENT,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetMessageW, GetSystemMetrics, HWND_TOPMOST,
    KillTimer, MSG, PostMessageW, PostQuitMessage, RegisterClassW, SM_CXSCREEN, SM_CXVIRTUALSCREEN, SM_CYSCREEN,
    SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SW_HIDE, SW_SHOWNOACTIVATE, SWP_NOACTIVATE, SetTimer,
    SetWindowDisplayAffinity, SetWindowPos, ShowWindow, TranslateMessage, ULW_ALPHA, UpdateLayeredWindow,
    WDA_EXCLUDEFROMCAPTURE, WM_APP, WM_DESTROY, WM_DISPLAYCHANGE, WM_TIMER, WNDCLASSW, WS_EX_LAYERED,
    WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_POPUP,
};
use windows::core::{PCWSTR, w};

const OVERLAY_CLASS: PCWSTR = w!("SimmyDesktopOverlayWindow");
const WM_OVERLAY_UPDATE: u32 = WM_APP + 10;
const TIMER_EXPIRE: usize = 1;
const MAX_OVERLAYS: usize = 24;
const MAX_KEPT: usize = 8;

enum OverlayCmd {
    Apply(OverlayOp),
    Clear,
    Shutdown,
}

/// Thread-safe handle to the native Windows transparent desktop overlay.
#[derive(Clone)]
pub struct OverlayHandle {
    tx: Sender<OverlayCmd>,
    hwnd: Arc<AtomicIsize>,
    count: Arc<AtomicUsize>,
    paused: Arc<AtomicBool>,
}

impl OverlayHandle {
    pub fn apply(&self, op: OverlayOp) -> Result<(), String> {
        if self.paused.load(Ordering::Relaxed) && !matches!(op, OverlayOp::Clear | OverlayOp::EraseId(_)) {
            return Err("draw_paused".into());
        }
        self.tx
            .send(OverlayCmd::Apply(op))
            .map_err(|_| "overlay window closed".to_string())?;
        self.poke();
        Ok(())
    }

    pub fn clear(&self) {
        let _ = self.tx.send(OverlayCmd::Clear);
        self.poke();
    }

    pub fn active_count(&self) -> usize {
        self.count.load(Ordering::Relaxed)
    }

    pub fn set_paused(&self, paused: bool) {
        self.paused.store(paused, Ordering::Relaxed);
        if paused {
            self.clear();
        }
    }

    pub fn is_paused(&self) -> bool {
        self.paused.load(Ordering::Relaxed)
    }

    pub fn hwnd(&self) -> isize {
        self.hwnd.load(Ordering::Relaxed)
    }

    fn poke(&self) {
        let h = self.hwnd.load(Ordering::Relaxed);
        if h != 0 {
            unsafe {
                let _ = PostMessageW(Some(HWND(h as *mut c_void)), WM_OVERLAY_UPDATE, WPARAM(0), LPARAM(0));
            }
        }
    }
}

/// Owns the overlay thread and closes the native window cleanly on drop.
pub struct OverlayHost {
    handle: OverlayHandle,
    thread: Option<JoinHandle<()>>,
}

impl OverlayHost {
    pub fn start() -> Result<Self, String> {
        let (tx, rx) = mpsc::channel::<OverlayCmd>();
        let hwnd_atom = Arc::new(AtomicIsize::new(0));
        let count_atom = Arc::new(AtomicUsize::new(0));
        let paused_atom = Arc::new(AtomicBool::new(false));
        let (ready_tx, ready_rx) = mpsc::channel::<Result<(), String>>();

        let hwnd_c = hwnd_atom.clone();
        let count_c = count_atom.clone();
        let thread = thread::Builder::new()
            .name("simmy-overlay".into())
            .spawn(move || run_overlay_thread(rx, hwnd_c, count_c, ready_tx))
            .map_err(|e| format!("overlay thread: {e}"))?;

        ready_rx
            .recv_timeout(Duration::from_secs(3))
            .map_err(|_| "overlay window did not start".to_string())??;

        Ok(Self {
            handle: OverlayHandle {
                tx,
                hwnd: hwnd_atom,
                count: count_atom,
                paused: paused_atom,
            },
            thread: Some(thread),
        })
    }

    pub fn handle(&self) -> OverlayHandle {
        self.handle.clone()
    }
}

impl Drop for OverlayHost {
    fn drop(&mut self) {
        let _ = self.handle.tx.send(OverlayCmd::Shutdown);
        self.handle.poke();
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

struct LiveItem {
    item: OverlayItem,
    expires_at: Option<Instant>,
}

struct OverlayState {
    rx: Receiver<OverlayCmd>,
    count: Arc<AtomicUsize>,
    items: Vec<LiveItem>,
    vrect: [i32; 4], // [vx, vy, vw, vh]
    visible: bool,
}

fn virtual_screen() -> [i32; 4] {
    unsafe {
        let x = GetSystemMetrics(SM_XVIRTUALSCREEN);
        let y = GetSystemMetrics(SM_YVIRTUALSCREEN);
        let w = GetSystemMetrics(SM_CXVIRTUALSCREEN).max(1);
        let h = GetSystemMetrics(SM_CYVIRTUALSCREEN).max(1);
        [x, y, w, h]
    }
}

fn primary_size() -> (i32, i32) {
    unsafe {
        (
            GetSystemMetrics(SM_CXSCREEN).max(640),
            GetSystemMetrics(SM_CYSCREEN).max(480),
        )
    }
}

impl OverlayState {
    fn apply_op(&mut self, op: OverlayOp) {
        match op {
            OverlayOp::Clear => self.items.clear(),
            OverlayOp::EraseId(id) => self.items.retain(|i| i.item.id.as_deref() != Some(id.as_str())),
            OverlayOp::EraseRect(r) => {
                self.items.retain(|it| !item_intersects(&it.item, r));
            }
            OverlayOp::Add(item) => {
                if let Some(id) = &item.id {
                    self.items.retain(|i| i.item.id.as_deref() != Some(id.as_str()));
                }
                if item.keep {
                    let kept = self.items.iter().filter(|i| i.item.keep).count();
                    if kept >= MAX_KEPT
                        && let Some(pos) = self.items.iter().position(|i| i.item.keep)
                    {
                        self.items.remove(pos);
                    }
                }
                while self.items.len() >= MAX_OVERLAYS {
                    if let Some(pos) = self.items.iter().position(|i| !i.item.keep) {
                        self.items.remove(pos);
                    } else {
                        self.items.remove(0);
                    }
                }
                let expires_at = if item.keep {
                    None
                } else {
                    Some(Instant::now() + Duration::from_millis(item.ttl_ms.max(400)))
                };
                self.items.push(LiveItem { item, expires_at });
            }
        }
        self.count.store(self.items.len(), Ordering::Relaxed);
    }

    fn expire(&mut self) -> bool {
        let now = Instant::now();
        let before = self.items.len();
        self.items.retain(|i| i.expires_at.is_none_or(|exp| exp > now));
        self.count.store(self.items.len(), Ordering::Relaxed);
        self.items.len() != before
    }
}

fn item_anchor(item: &OverlayItem) -> (f64, f64) {
    match &item.shape {
        OverlayShape::Box { rect } | OverlayShape::Ellipse { rect } => (rect[0] + rect[2] * 0.5, rect[1] + rect[3] * 0.5),
        OverlayShape::Circle { cx, cy, .. } => (*cx, *cy),
        OverlayShape::Line { x1, y1, x2, y2 } | OverlayShape::Arrow { x1, y1, x2, y2, .. } => {
            ((x1 + x2) * 0.5, (y1 + y2) * 0.5)
        }
        OverlayShape::Stroke { points, .. } => points.first().copied().unwrap_or((0.0, 0.0)),
        OverlayShape::Step { x, y, .. }
        | OverlayShape::Label { x, y, .. }
        | OverlayShape::Card { x, y, .. }
        | OverlayShape::Point { x, y } => (*x, *y),
        OverlayShape::Answer { x, y, .. } => (x.unwrap_or(0.0), y.unwrap_or(0.0)),
    }
}

fn item_intersects(item: &OverlayItem, r: [f64; 4]) -> bool {
    let (ax, ay) = item_anchor(item);
    ax >= r[0] && ax <= r[0] + r[2] && ay >= r[1] && ay <= r[1] + r[3]
}

unsafe extern "system" fn overlay_wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    match msg {
        WM_DESTROY => {
            unsafe { PostQuitMessage(0) };
            LRESULT(0)
        }
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

fn run_overlay_thread(
    rx: Receiver<OverlayCmd>,
    hwnd_atom: Arc<AtomicIsize>,
    count_atom: Arc<AtomicUsize>,
    ready_tx: Sender<Result<(), String>>,
) {
    unsafe {
        let instance = GetModuleHandleW(None).unwrap_or_default();
        let wc = WNDCLASSW {
            lpfnWndProc: Some(overlay_wndproc),
            hInstance: HINSTANCE(instance.0),
            lpszClassName: OVERLAY_CLASS,
            ..Default::default()
        };
        RegisterClassW(&wc);

        let vrect = virtual_screen();
        let ex = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW;
        let Ok(hwnd) = CreateWindowExW(
            ex,
            OVERLAY_CLASS,
            w!("Simmy Overlay"),
            WS_POPUP,
            vrect[0],
            vrect[1],
            vrect[2],
            vrect[3],
            None,
            None,
            Some(HINSTANCE(instance.0)),
            None,
        ) else {
            let _ = ready_tx.send(Err("Failed to create Win32 overlay window".into()));
            return;
        };

        // Exclude Simmy's own annotations from Windows.Graphics.Capture so models
        // never recursively capture our overlays.
        let _ = SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE);
        SetTimer(Some(hwnd), TIMER_EXPIRE, 250, None);
        hwnd_atom.store(hwnd.0 as isize, Ordering::SeqCst);
        let _ = ready_tx.send(Ok(()));

        let mut state = OverlayState {
            rx,
            count: count_atom,
            items: Vec::new(),
            vrect,
            visible: false,
        };

        let mut msg = MSG::default();
        while crate::hooks::pumped(GetMessageW(&mut msg, None, 0, 0).0) == crate::hooks::Pumped::Message {
            match msg.message {
                WM_OVERLAY_UPDATE => {
                    let mut dirty = false;
                    let mut shutdown = false;
                    while let Ok(cmd) = state.rx.try_recv() {
                        match cmd {
                            OverlayCmd::Apply(op) => {
                                state.apply_op(op);
                                dirty = true;
                            }
                            OverlayCmd::Clear => {
                                state.apply_op(OverlayOp::Clear);
                                dirty = true;
                            }
                            OverlayCmd::Shutdown => {
                                shutdown = true;
                                break;
                            }
                        }
                    }
                    if shutdown {
                        break;
                    }
                    if dirty {
                        render_overlay(hwnd, &mut state);
                    }
                }
                WM_TIMER if msg.wParam.0 == TIMER_EXPIRE => {
                    if state.expire() {
                        render_overlay(hwnd, &mut state);
                    }
                }
                WM_DISPLAYCHANGE => {
                    state.vrect = virtual_screen();
                    let _ = SetWindowPos(
                        hwnd,
                        Some(HWND_TOPMOST),
                        state.vrect[0],
                        state.vrect[1],
                        state.vrect[2],
                        state.vrect[3],
                        SWP_NOACTIVATE,
                    );
                    if !state.items.is_empty() {
                        render_overlay(hwnd, &mut state);
                    }
                }
                _ => {
                    let _ = TranslateMessage(&msg);
                    DispatchMessageW(&msg);
                }
            }
        }

        let _ = KillTimer(Some(hwnd), TIMER_EXPIRE);
        hwnd_atom.store(0, Ordering::SeqCst);
        let _ = DestroyWindow(hwnd);
    }
}

// ---------------------------------------------------------------------------
// Premultiplied 32-bit BGRA Canvas + Native Segoe UI Text Blitting
// ---------------------------------------------------------------------------

struct Canvas<'a> {
    w: i32,
    h: i32,
    ox: i32,
    oy: i32,
    px: &'a mut [u8],
}

impl<'a> Canvas<'a> {
    #[inline]
    fn blend_px(&mut self, gx: i32, gy: i32, rgba: [u8; 4], alpha_mul: f32) {
        let x = gx - self.ox;
        let y = gy - self.oy;
        if x < 0 || y < 0 || x >= self.w || y >= self.h {
            return;
        }
        let sa = ((rgba[3] as f32 / 255.0) * alpha_mul).clamp(0.0, 1.0);
        if sa <= 0.002 {
            return;
        }
        let inv = 1.0 - sa;
        let i = ((y * self.w + x) * 4) as usize;
        // Premultiplied BGRA over premultiplied BGRA
        let sb = rgba[2] as f32 * sa;
        let sg = rgba[1] as f32 * sa;
        let sr = rgba[0] as f32 * sa;
        let sa255 = sa * 255.0;
        self.px[i] = (sb + self.px[i] as f32 * inv).min(255.0) as u8;
        self.px[i + 1] = (sg + self.px[i + 1] as f32 * inv).min(255.0) as u8;
        self.px[i + 2] = (sr + self.px[i + 2] as f32 * inv).min(255.0) as u8;
        self.px[i + 3] = (sa255 + self.px[i + 3] as f32 * inv).min(255.0) as u8;
    }

    fn fill_rounded_rect(&mut self, rect: [f64; 4], radius: f64, rgba: [u8; 4]) {
        let [rx, ry, rw, rh] = rect;
        let r = radius.min(rw * 0.5).min(rh * 0.5).max(0.0);
        let x0 = rx.floor() as i32;
        let y0 = ry.floor() as i32;
        let x1 = (rx + rw).ceil() as i32;
        let y1 = (ry + rh).ceil() as i32;
        for y in y0..=y1 {
            for x in x0..=x1 {
                let d = rounded_rect_sdf(x as f64 + 0.5, y as f64 + 0.5, rx, ry, rw, rh, r);
                if d < 0.5 {
                    let cov = (0.5 - d).clamp(0.0, 1.0) as f32;
                    self.blend_px(x, y, rgba, cov);
                }
            }
        }
    }

    fn stroke_rounded_rect(&mut self, rect: [f64; 4], radius: f64, thickness: f64, rgba: [u8; 4]) {
        let [rx, ry, rw, rh] = rect;
        let r = radius.min(rw * 0.5).min(rh * 0.5).max(0.0);
        let half = (thickness * 0.5).max(1.0);
        let pad = half.ceil() as i32 + 2;
        let x0 = rx.floor() as i32 - pad;
        let y0 = ry.floor() as i32 - pad;
        let x1 = (rx + rw).ceil() as i32 + pad;
        let y1 = (ry + rh).ceil() as i32 + pad;
        for y in y0..=y1 {
            for x in x0..=x1 {
                let d = rounded_rect_sdf(x as f64 + 0.5, y as f64 + 0.5, rx, ry, rw, rh, r).abs();
                if d < half + 0.75 {
                    let cov = ((half + 0.75 - d) / 1.5).clamp(0.0, 1.0) as f32;
                    self.blend_px(x, y, rgba, cov);
                }
            }
        }
    }

    fn fill_circle(&mut self, cx: f64, cy: f64, r: f64, rgba: [u8; 4]) {
        let x0 = (cx - r - 1.0).floor() as i32;
        let y0 = (cy - r - 1.0).floor() as i32;
        let x1 = (cx + r + 1.0).ceil() as i32;
        let y1 = (cy + r + 1.0).ceil() as i32;
        for y in y0..=y1 {
            for x in x0..=x1 {
                let d = ((x as f64 + 0.5 - cx).hypot(y as f64 + 0.5 - cy)) - r;
                if d < 0.5 {
                    self.blend_px(x, y, rgba, (0.5 - d).clamp(0.0, 1.0) as f32);
                }
            }
        }
    }

    fn stroke_circle(&mut self, cx: f64, cy: f64, r: f64, thickness: f64, rgba: [u8; 4]) {
        let half = (thickness * 0.5).max(1.0);
        let outer = r + half + 1.5;
        let x0 = (cx - outer).floor() as i32;
        let y0 = (cy - outer).floor() as i32;
        let x1 = (cx + outer).ceil() as i32;
        let y1 = (cy + outer).ceil() as i32;
        for y in y0..=y1 {
            for x in x0..=x1 {
                let d = ((x as f64 + 0.5 - cx).hypot(y as f64 + 0.5 - cy) - r).abs();
                if d < half + 0.75 {
                    let cov = ((half + 0.75 - d) / 1.5).clamp(0.0, 1.0) as f32;
                    self.blend_px(x, y, rgba, cov);
                }
            }
        }
    }

    fn stroke_ellipse(&mut self, rect: [f64; 4], thickness: f64, rgba: [u8; 4]) {
        let cx = rect[0] + rect[2] * 0.5;
        let cy = rect[1] + rect[3] * 0.5;
        let rx = (rect[2] * 0.5).max(2.0);
        let ry = (rect[3] * 0.5).max(2.0);
        let steps = ((rx + ry) * 2.5).clamp(48.0, 360.0) as usize;
        let mut prev = (cx + rx, cy);
        for i in 1..=steps {
            let a = std::f64::consts::TAU * (i as f64 / steps as f64);
            let cur = (cx + rx * a.cos(), cy + ry * a.sin());
            self.draw_segment(prev.0, prev.1, cur.0, cur.1, thickness, rgba);
            prev = cur;
        }
    }

    fn draw_segment(&mut self, x1: f64, y1: f64, x2: f64, y2: f64, thickness: f64, rgba: [u8; 4]) {
        let half = (thickness * 0.5).max(0.8);
        let pad = half.ceil() as i32 + 2;
        let min_x = x1.min(x2).floor() as i32 - pad;
        let max_x = x1.max(x2).ceil() as i32 + pad;
        let min_y = y1.min(y2).floor() as i32 - pad;
        let max_y = y1.max(y2).ceil() as i32 + pad;
        let dx = x2 - x1;
        let dy = y2 - y1;
        let len2 = dx * dx + dy * dy;
        for y in min_y..=max_y {
            for x in min_x..=max_x {
                let px = x as f64 + 0.5;
                let py = y as f64 + 0.5;
                let t = if len2 > 1e-6 {
                    (((px - x1) * dx + (py - y1) * dy) / len2).clamp(0.0, 1.0)
                } else {
                    0.0
                };
                let d = (px - (x1 + t * dx)).hypot(py - (y1 + t * dy));
                if d < half + 0.75 {
                    let cov = ((half + 0.75 - d) / 1.5).clamp(0.0, 1.0) as f32;
                    self.blend_px(x, y, rgba, cov);
                }
            }
        }
    }

    fn draw_arrow(&mut self, x1: f64, y1: f64, x2: f64, y2: f64, straight: bool, thickness: f64, rgba: [u8; 4]) {
        let (tx, ty) = if straight {
            self.draw_segment(x1, y1, x2, y2, thickness, rgba);
            (x2 - x1, y2 - y1)
        } else {
            let mx = (x1 + x2) * 0.5;
            let my = (y1 + y2) * 0.5;
            let dx = x2 - x1;
            let dy = y2 - y1;
            let dist = dx.hypot(dy).max(1.0);
            let bend = (dist * 0.18).clamp(10.0, 48.0);
            let cx = mx - (dy / dist) * bend;
            let cy = my + (dx / dist) * bend;
            let steps = 28;
            let mut prev = (x1, y1);
            for i in 1..=steps {
                let t = i as f64 / steps as f64;
                let u = 1.0 - t;
                let px = u * u * x1 + 2.0 * u * t * cx + t * t * x2;
                let py = u * u * y1 + 2.0 * u * t * cy + t * t * y2;
                self.draw_segment(prev.0, prev.1, px, py, thickness, rgba);
                prev = (px, py);
            }
            (x2 - cx, y2 - cy)
        };
        let len = tx.hypot(ty).max(1.0);
        let ux = tx / len;
        let uy = ty / len;
        let head = (thickness * 4.2).clamp(11.0, 22.0);
        let spread = 0.52f64;
        let (s, c) = spread.sin_cos();
        let lx = x2 - head * (ux * c - uy * s);
        let ly = y2 - head * (ux * s + uy * c);
        let rx = x2 - head * (ux * c + uy * s);
        let ry = y2 - head * (-ux * s + uy * c);
        self.draw_segment(x2, y2, lx, ly, thickness, rgba);
        self.draw_segment(x2, y2, rx, ry, thickness, rgba);
        self.draw_segment(lx, ly, rx, ry, thickness * 0.9, rgba);
    }
}

fn rounded_rect_sdf(px: f64, py: f64, rx: f64, ry: f64, rw: f64, rh: f64, r: f64) -> f64 {
    let cx = rx + rw * 0.5;
    let cy = ry + rh * 0.5;
    let qx = (px - cx).abs() - (rw * 0.5 - r);
    let qy = (py - cy).abs() - (rh * 0.5 - r);
    qx.max(0.0).hypot(qy.max(0.0)) + qx.max(qy).min(0.0) - r
}

struct TextDraw {
    rect: [i32; 4], // global [x, y, w, h]
    text: String,
    color: [u8; 3],
    size_px: i32,
    bold: bool,
    multiline: bool,
}

const OBSIDIAN_CARD_FILL: [u8; 4] = [16, 16, 18, 232];
const OBSIDIAN_OUTLINE: [u8; 4] = [16, 16, 18, 200];
const MONO_WHITE_RGBA: [u8; 4] = [245, 245, 247, 235];
const MONO_WHITE_RGB: [u8; 3] = [245, 245, 247];
const OBSIDIAN_TEXT_RGB: [u8; 3] = [16, 16, 18];

fn is_light_color(rgba: [u8; 4]) -> bool {
    let luma = (rgba[0] as u32 * 299 + rgba[1] as u32 * 587 + rgba[2] as u32 * 114) / 1000;
    luma >= 165
}

/// Draw the sleek 24×24 px matte obsidian monochrome Simmy Bot cursor companion badge.
fn draw_simmy_bot_badge(canvas: &mut Canvas, cx: f64, cy: f64, size: f64, working: bool) {
    let half = size * 0.5;
    let margin = half + 4.0;
    let min_x = canvas.ox as f64 + margin;
    let max_x = (canvas.ox + canvas.w) as f64 - margin;
    let min_y = canvas.oy as f64 + margin;
    let max_y = (canvas.oy + canvas.h) as f64 - margin;
    let cx = if min_x <= max_x { cx.clamp(min_x, max_x) } else { cx };
    let cy = if min_y <= max_y { cy.clamp(min_y, max_y) } else { cy };

    let x = cx - half;
    let y = cy - half;
    let cr = (size * 0.30).clamp(4.0, 10.0);

    // Subtle soft ambient drop shadow so the badge floats cleanly on both light & dark apps
    canvas.fill_rounded_rect([x - 1.5, y - 1.0, size + 3.0, size + 3.0], cr + 1.5, [0, 0, 0, 82]);

    // Matte obsidian squircle body + crisp 1px white rim
    canvas.fill_rounded_rect([x, y, size, size], cr, [16, 16, 18, 240]);
    canvas.stroke_rounded_rect(
        [x + 0.5, y + 0.5, size - 1.0, size - 1.0],
        (cr - 0.5).max(1.0),
        1.0,
        [245, 245, 247, 200],
    );

    // Pure-white minimalist geometric eyes + subtle smile
    let eye_col = [248, 248, 250, 255];
    let eye_dx = size * 0.195;
    let eye_y = cy - size * 0.05;
    let ew = size * 0.145;
    let eh = if working { size * 0.21 } else { size * 0.26 };
    let er = ew * 0.5;

    canvas.fill_rounded_rect([cx - eye_dx - ew * 0.5, eye_y - eh * 0.5, ew, eh], er, eye_col);
    canvas.fill_rounded_rect([cx + eye_dx - ew * 0.5, eye_y - eh * 0.5, ew, eh], er, eye_col);

    if working {
        let brow_col = [248, 248, 250, 210];
        let bh = size * 0.095;
        let by_out = eye_y - size * 0.175;
        let by_in = eye_y - size * 0.135;
        canvas.draw_segment(cx - eye_dx - bh, by_out, cx - eye_dx + bh, by_in, 1.1, brow_col);
        canvas.draw_segment(cx + eye_dx - bh, by_in, cx + eye_dx + bh, by_out, 1.1, brow_col);
    }

    let my = cy + size * 0.21;
    let mw = if working { size * 0.115 } else { size * 0.13 };
    let dip = if working { 0.8 } else { 1.0 };
    let smile_col = [248, 248, 250, if working { 215 } else { 230 }];
    canvas.draw_segment(cx - mw, my - 0.6, cx, my + dip, 1.15, smile_col);
    canvas.draw_segment(cx, my + dip, cx + mw, my - 0.6, 1.15, smile_col);
}

fn draw_pill(
    canvas: &mut Canvas,
    text_draws: &mut Vec<TextDraw>,
    vrect: [i32; 4],
    x: f64,
    y: f64,
    accent: [u8; 4],
    text: &str,
) {
    let text = text.trim();
    if text.is_empty() {
        return;
    }
    let [vx, vy, vw, vh] = vrect;
    let est_w = ((text.chars().count() as f64) * 8.2 + 24.0).clamp(64.0, 380.0);
    let h = 28.0;
    let px = x.clamp(vx as f64 + 6.0, (vx + vw) as f64 - est_w - 6.0);
    let py = y.clamp(vy as f64 + 6.0, (vy + vh) as f64 - h - 6.0);
    canvas.fill_rounded_rect([px, py, est_w, h], 7.0, OBSIDIAN_CARD_FILL);
    canvas.fill_rounded_rect([px, py + 4.0, 3.5, h - 8.0], 2.0, accent);
    canvas.stroke_rounded_rect([px, py, est_w, h], 7.0, 1.2, [accent[0], accent[1], accent[2], 195]);
    text_draws.push(TextDraw {
        rect: [px as i32 + 10, py as i32 + 4, est_w as i32 - 16, h as i32 - 6],
        text: text.to_string(),
        color: MONO_WHITE_RGB,
        size_px: 16,
        bold: false,
        multiline: false,
    });
}

fn render_overlay(hwnd: HWND, state: &mut OverlayState) {
    unsafe {
        if state.items.is_empty() {
            if state.visible {
                let _ = ShowWindow(hwnd, SW_HIDE);
                state.visible = false;
            }
            return;
        }

        let [vx, vy, vw, vh] = state.vrect;
        let screen_dc = GetDC(None);
        let mem_dc = CreateCompatibleDC(Some(screen_dc));

        let mut bi = BITMAPINFO::default();
        bi.bmiHeader = BITMAPINFOHEADER {
            biSize: size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: vw,
            biHeight: -vh, // top-down
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB.0,
            ..Default::default()
        };
        let mut bits: *mut c_void = std::ptr::null_mut();
        let Ok(dib) = CreateDIBSection(Some(mem_dc), &bi, DIB_RGB_COLORS, &mut bits, None, 0) else {
            let _ = DeleteDC(mem_dc);
            let _ = ReleaseDC(None, screen_dc);
            return;
        };
        let old_bmp = SelectObject(mem_dc, dib.into());
        let len = (vw as usize) * (vh as usize) * 4;
        let pixels = std::slice::from_raw_parts_mut(bits as *mut u8, len);
        pixels.fill(0);

        let mut text_draws: Vec<TextDraw> = Vec::new();
        {
            let mut canvas = Canvas {
                w: vw,
                h: vh,
                ox: vx,
                oy: vy,
                px: pixels,
            };

            let vrect = state.vrect;
            let (prim_w, _prim_h) = primary_size();
            for live in &state.items {
                let it = &live.item;
                let col = if it.color[3] == 0 { MONO_WHITE_RGBA } else { it.color };
                let w = it.width as f64;
                match &it.shape {
                    OverlayShape::Box { rect } => {
                        let fill = if is_light_color(col) {
                            [16, 16, 18, 28]
                        } else {
                            [col[0], col[1], col[2], 32]
                        };
                        canvas.fill_rounded_rect(*rect, 8.0, fill);
                        canvas.stroke_rounded_rect(*rect, 8.0, w + 2.2, OBSIDIAN_OUTLINE);
                        canvas.stroke_rounded_rect(*rect, 8.0, w, col);
                        if let Some(lbl) = &it.label {
                            draw_pill(&mut canvas, &mut text_draws, vrect, rect[0], rect[1] - 32.0, col, lbl);
                        }
                    }
                    OverlayShape::Circle { cx, cy, r } => {
                        let fill = if is_light_color(col) {
                            [16, 16, 18, 26]
                        } else {
                            [col[0], col[1], col[2], 30]
                        };
                        canvas.fill_circle(*cx, *cy, *r, fill);
                        canvas.stroke_circle(*cx, *cy, *r, w + 2.2, OBSIDIAN_OUTLINE);
                        canvas.stroke_circle(*cx, *cy, *r, w, col);
                        if let Some(lbl) = &it.label {
                            draw_pill(&mut canvas, &mut text_draws, vrect, cx - r, cy - r - 32.0, col, lbl);
                        }
                    }
                    OverlayShape::Ellipse { rect } => {
                        canvas.stroke_ellipse(*rect, w + 2.2, OBSIDIAN_OUTLINE);
                        canvas.stroke_ellipse(*rect, w, col);
                        if let Some(lbl) = &it.label {
                            draw_pill(&mut canvas, &mut text_draws, vrect, rect[0], rect[1] - 32.0, col, lbl);
                        }
                    }
                    OverlayShape::Line { x1, y1, x2, y2 } => {
                        canvas.draw_segment(*x1, *y1, *x2, *y2, w + 2.2, OBSIDIAN_OUTLINE);
                        canvas.draw_segment(*x1, *y1, *x2, *y2, w, col);
                    }
                    OverlayShape::Arrow {
                        x1,
                        y1,
                        x2,
                        y2,
                        straight,
                    } => {
                        canvas.draw_arrow(*x1, *y1, *x2, *y2, *straight, w + 2.2, OBSIDIAN_OUTLINE);
                        canvas.draw_arrow(*x1, *y1, *x2, *y2, *straight, w, col);
                        if it.id.as_deref() == Some("_simmy_drag") {
                            draw_simmy_bot_badge(&mut canvas, *x2 + 22.0, *y2 - 22.0, 24.0, true);
                        }
                        if let Some(lbl) = &it.label {
                            draw_pill(&mut canvas, &mut text_draws, vrect, *x1, *y1 - 30.0, col, lbl);
                        }
                    }
                    OverlayShape::Stroke { points, highlighter } => {
                        let c = if *highlighter { [col[0], col[1], col[2], 110] } else { col };
                        for seg in points.windows(2) {
                            canvas.draw_segment(seg[0].0, seg[0].1, seg[1].0, seg[1].1, w, c);
                        }
                    }
                    OverlayShape::Step { number, x, y } => {
                        let light = is_light_color(col);
                        let (ring, fg) = if light {
                            ([16, 16, 18, 232], OBSIDIAN_TEXT_RGB)
                        } else {
                            (MONO_WHITE_RGBA, MONO_WHITE_RGB)
                        };
                        canvas.fill_circle(*x, *y, 16.0, col);
                        canvas.stroke_circle(*x, *y, 16.0, 2.0, ring);
                        text_draws.push(TextDraw {
                            rect: [*x as i32 - 12, *y as i32 - 10, 24, 20],
                            text: number.to_string(),
                            color: fg,
                            size_px: 17,
                            bold: true,
                            multiline: false,
                        });
                        if let Some(lbl) = &it.label {
                            draw_pill(&mut canvas, &mut text_draws, vrect, *x + 22.0, *y - 14.0, col, lbl);
                        }
                    }
                    OverlayShape::Point { x, y } => {
                        canvas.fill_circle(*x, *y, 18.0, [16, 16, 18, 60]);
                        canvas.stroke_circle(*x, *y, 16.0, 4.2, OBSIDIAN_OUTLINE);
                        canvas.stroke_circle(*x, *y, 16.0, 2.4, col);
                        canvas.fill_circle(*x, *y, 5.5, OBSIDIAN_OUTLINE);
                        canvas.fill_circle(*x, *y, 4.0, col);
                        let is_action = it.id.as_deref() == Some("_simmy_action");
                        if is_action {
                            draw_simmy_bot_badge(&mut canvas, *x + 22.0, *y - 22.0, 24.0, true);
                        }
                        if let Some(lbl) = &it.label {
                            let lbl_x = if is_action { *x + 40.0 } else { *x + 22.0 };
                            draw_pill(&mut canvas, &mut text_draws, vrect, lbl_x, *y - 14.0, col, lbl);
                        }
                    }
                    OverlayShape::Label { x, y, text } => {
                        draw_pill(&mut canvas, &mut text_draws, vrect, *x, *y, col, text);
                    }
                    OverlayShape::Card { x, y, text } => {
                        let cw = 320.0;
                        let lines = text.lines().count().max(1) + (text.len() / 36);
                        let ch = (lines as f64 * 22.0 + 24.0).clamp(52.0, 280.0);
                        let px = x.clamp(vx as f64 + 10.0, (vx + vw) as f64 - cw - 10.0);
                        let py = y.clamp(vy as f64 + 10.0, (vy + vh) as f64 - ch - 10.0);
                        canvas.fill_rounded_rect([px, py, cw, ch], 10.0, OBSIDIAN_CARD_FILL);
                        canvas.fill_rounded_rect([px, py + 8.0, 3.5, ch - 16.0], 2.0, [col[0], col[1], col[2], 235]);
                        canvas.stroke_rounded_rect([px, py, cw, ch], 10.0, 1.4, [col[0], col[1], col[2], 195]);
                        text_draws.push(TextDraw {
                            rect: [px as i32 + 14, py as i32 + 10, cw as i32 - 24, ch as i32 - 18],
                            text: text.clone(),
                            color: MONO_WHITE_RGB,
                            size_px: 16,
                            bold: false,
                            multiline: true,
                        });
                    }
                    OverlayShape::Answer { x, y, text } => {
                        let cw = 420.0;
                        let lines = text.lines().count().max(1) + (text.len() / 46);
                        let ch = (lines as f64 * 22.0 + 30.0).clamp(64.0, 420.0);
                        let default_x = (prim_w as f64 - cw - 24.0).max(20.0);
                        let px = x.unwrap_or(default_x).clamp(vx as f64 + 12.0, (vx + vw) as f64 - cw - 12.0);
                        let py = y.unwrap_or(92.0).clamp(vy as f64 + 12.0, (vy + vh) as f64 - ch - 12.0);
                        canvas.fill_rounded_rect([px, py, cw, ch], 12.0, OBSIDIAN_CARD_FILL);
                        canvas.fill_rounded_rect([px, py + 10.0, 4.0, ch - 20.0], 2.0, [col[0], col[1], col[2], 245]);
                        canvas.stroke_rounded_rect([px, py, cw, ch], 12.0, 1.5, [col[0], col[1], col[2], 210]);
                        text_draws.push(TextDraw {
                            rect: [px as i32 + 16, py as i32 + 12, cw as i32 - 28, ch as i32 - 22],
                            text: text.clone(),
                            color: MONO_WHITE_RGB,
                            size_px: 16,
                            bold: false,
                            multiline: true,
                        });
                    }
                }
            }
        }

        // Draw crisp native Segoe UI text over our dark translucent pills/cards.
        // Because GDI DrawTextW zeroes the alpha byte of touched pixels, we snapshot
        // each text rect's alpha first and restore opaque alpha on glyph pixels.
        let _ = SetBkMode(mem_dc, TRANSPARENT);
        for td in &text_draws {
            let rx = (td.rect[0] - vx).clamp(0, vw - 1);
            let ry = (td.rect[1] - vy).clamp(0, vh - 1);
            let rw = td.rect[2].min(vw - rx).max(1);
            let rh = td.rect[3].min(vh - ry).max(1);

            // Save existing alpha values inside the text bounding box
            let mut saved_a = vec![0u8; (rw * rh) as usize];
            for dy in 0..rh {
                for dx in 0..rw {
                    let i = (((ry + dy) * vw + (rx + dx)) * 4) as usize;
                    saved_a[(dy * rw + dx) as usize] = pixels[i + 3];
                }
            }

            let weight = if td.bold { FW_BOLD.0 } else { FW_SEMIBOLD.0 } as i32;
            let font = CreateFontW(
                -td.size_px,
                0,
                0,
                0,
                weight,
                0,
                0,
                0,
                FONT_CHARSET(0),
                FONT_OUTPUT_PRECISION(0),
                FONT_CLIP_PRECISION(0),
                CLEARTYPE_QUALITY,
                0,
                w!("Segoe UI"),
            );
            let old_font = SelectObject(mem_dc, font.into());
            let _ = SetTextColor(
                mem_dc,
                COLORREF((td.color[0] as u32) | ((td.color[1] as u32) << 8) | ((td.color[2] as u32) << 16)),
            );
            let mut wtext: Vec<u16> = td.text.encode_utf16().collect();
            let mut rc = RECT {
                left: rx,
                top: ry,
                right: rx + rw,
                bottom: ry + rh,
            };
            let flags = DT_LEFT | DT_NOPREFIX | if td.multiline { DT_WORDBREAK } else { DT_SINGLELINE };
            let _ = DrawTextW(mem_dc, &mut wtext, &mut rc, flags);
            SelectObject(mem_dc, old_font);
            let _ = DeleteObject(font.into());

            // Restore premultiplied alpha inside the text box so DWM composites glyphs cleanly
            for dy in 0..rh {
                for dx in 0..rw {
                    let i = (((ry + dy) * vw + (rx + dx)) * 4) as usize;
                    let orig_a = saved_a[(dy * rw + dx) as usize];
                    if pixels[i + 3] == 0 {
                        pixels[i + 3] = orig_a.max(235);
                    }
                }
            }
        }

        if !state.visible {
            let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
            let _ = SetWindowPos(hwnd, Some(HWND_TOPMOST), vx, vy, vw, vh, SWP_NOACTIVATE);
            state.visible = true;
        }
        let dst = POINT { x: vx, y: vy };
        let src = POINT { x: 0, y: 0 };
        let sz = SIZE { cx: vw, cy: vh };
        let blend = BLENDFUNCTION {
            BlendOp: AC_SRC_OVER as u8,
            BlendFlags: 0,
            SourceConstantAlpha: 255,
            AlphaFormat: AC_SRC_ALPHA as u8,
        };
        let _ = UpdateLayeredWindow(
            hwnd,
            Some(screen_dc),
            Some(&dst),
            Some(&sz),
            Some(mem_dc),
            Some(&src),
            COLORREF(0),
            Some(&blend),
            ULW_ALPHA,
        );

        SelectObject(mem_dc, old_bmp);
        let _ = DeleteObject(dib.into());
        let _ = DeleteDC(mem_dc);
        let _ = ReleaseDC(None, screen_dc);
    }
}
