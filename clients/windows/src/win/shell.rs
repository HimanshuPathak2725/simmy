//! Native Windows shell integration for Simmy:
//! - Single-instance named mutex + wake-existing-instance message.
//! - System tray icon (`Shell_NotifyIconW`) with native context menu
//!   (Open/Hide, Voice, Pause/Resume, Clear Overlays, Settings, Quit).
//! - Configurable, conflict-aware global keyboard shortcut (`RegisterHotKey`,
//!   default `Ctrl+Shift+Space`).
//! - `WDA_EXCLUDEFROMCAPTURE` self-exclusion for Simmy's floating UI.
//! - Focus tracking & restoration (Automatic / Keep in Simmy / Keep in Target).
//! - Optional explicit Windows login autostart (`HKCU\...\Run\Simmy`, OFF by default).
//! - Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) to guarantee zero
//!   orphaned Python brain processes even after a crash or Task Manager kill.

use std::ffi::c_void;
use std::os::windows::io::AsRawHandle;
use std::path::Path;
use std::process::Child;
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Mutex, OnceLock};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use windows::Win32::Foundation::{
    CloseHandle, ERROR_ALREADY_EXISTS, GetLastError, HANDLE, HINSTANCE, HWND, LPARAM, LRESULT, POINT, WPARAM,
};
use windows::Win32::Graphics::Dwm::{
    DWM_SYSTEMBACKDROP_TYPE, DWM_WINDOW_CORNER_PREFERENCE, DWMSBT_TRANSIENTWINDOW, DWMWA_BORDER_COLOR,
    DWMWA_SYSTEMBACKDROP_TYPE, DWMWA_USE_IMMERSIVE_DARK_MODE, DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND,
    DwmSetWindowAttribute,
};
use windows::Win32::Graphics::Gdi::{
    BI_RGB, BITMAPINFO, BITMAPINFOHEADER, CreateCompatibleDC, CreateDIBSection, DIB_RGB_COLORS, DeleteDC, DeleteObject,
    HBITMAP,
};
use windows::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JobObjectExtendedLimitInformation, SetInformationJobObject,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Registry::{
    HKEY, HKEY_CURRENT_USER, KEY_QUERY_VALUE, KEY_SET_VALUE, REG_SZ, RegCloseKey, RegDeleteValueW, RegOpenKeyExW,
    RegQueryValueExW, RegSetValueExW,
};
use windows::Win32::System::Threading::CreateMutexW;
use windows::Win32::UI::Input::KeyboardAndMouse::{
    HOT_KEY_MODIFIERS, MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, MOD_SHIFT, MOD_WIN, RegisterHotKey, UnregisterHotKey,
};
use windows::Win32::UI::Shell::{
    NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NOTIFYICONDATAW, Shell_NotifyIconW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    AppendMenuW, CreateIconIndirect, CreatePopupMenu, CreateWindowExW, DefWindowProcW, DestroyIcon, DestroyMenu,
    DestroyWindow, DispatchMessageW, EnumWindows, FindWindowW, GWL_EXSTYLE, GetCursorPos, GetForegroundWindow,
    GetWindowLongPtrW, GetWindowRect, GetWindowTextW, HICON, HWND_TOPMOST, ICONINFO, IsWindowVisible, MF_SEPARATOR,
    MF_STRING, MSG, PostMessageW, PostQuitMessage, RegisterClassW, RegisterWindowMessageW, SW_RESTORE, SW_SHOW,
    SW_SHOWNOACTIVATE, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, SetForegroundWindow,
    SetWindowDisplayAffinity, SetWindowLongPtrW, SetWindowPos, ShowWindow, TPM_BOTTOMALIGN, TPM_LEFTALIGN,
    TrackPopupMenu, TranslateMessage, WDA_EXCLUDEFROMCAPTURE, WM_APP, WM_COMMAND, WM_DESTROY, WM_HOTKEY,
    WM_LBUTTONDBLCLK, WM_LBUTTONUP, WM_RBUTTONUP, WNDCLASSW, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_OVERLAPPED,
};
use windows::core::{BOOL, PCWSTR, w};

const TRAY_CLASS: PCWSTR = w!("SimmyTrayHostWindow");
const SINGLE_MUTEX: PCWSTR = w!("Local\\SimmyDesktopSingleInstance_v1");
const WAKE_MSG_NAME: PCWSTR = w!("SimmyDesktopWakeMessage_v1");
const HOTKEY_ID: i32 = 1;
const WM_TRAY_ICON: u32 = WM_APP + 1;
const WM_REBIND_HOTKEY: u32 = WM_APP + 2;

const MENU_TOGGLE: usize = 1001;
const MENU_VOICE: usize = 1002;
const MENU_PAUSE: usize = 1003;
const MENU_CLEAR_OVERLAYS: usize = 1004;
const MENU_SETTINGS: usize = 1005;
const MENU_QUIT: usize = 1006;

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(Some(0)).collect()
}

/// Events emitted by the native Windows tray & global hotkey host.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TrayEvent {
    Summoned { prev_foreground: isize },
    Hidden,
    ToggleVoice,
    TogglePause,
    ClearOverlays,
    OpenSettings { prev_foreground: isize },
    Quit,
    HotkeyRegistered(String),
    HotkeyConflict { spec: String, reason: String },
}

/// Holds the single-instance named mutex for the lifetime of the app.
pub struct SingleInstance {
    handle: HANDLE,
}

impl SingleInstance {
    /// Acquire the single-instance mutex. Returns `Ok(None)` if another Simmy
    /// instance is already running (after signalling it to summon its window).
    pub fn acquire() -> Result<Option<Self>, String> {
        unsafe {
            let handle = CreateMutexW(None, true, SINGLE_MUTEX)
                .map_err(|e| format!("single-instance mutex failed: {e}"))?;
            if GetLastError() == ERROR_ALREADY_EXISTS {
                let _ = CloseHandle(handle);
                // Wake the running instance's tray host so its window reappears.
                let msg = RegisterWindowMessageW(WAKE_MSG_NAME);
                if let Ok(hwnd) = FindWindowW(TRAY_CLASS, PCWSTR::null())
                    && !hwnd.0.is_null()
                    && msg != 0
                {
                    let _ = PostMessageW(Some(hwnd), msg, WPARAM(0), LPARAM(0));
                }
                return Ok(None);
            }
            Ok(Some(Self { handle }))
        }
    }
}

impl Drop for SingleInstance {
    fn drop(&mut self) {
        unsafe {
            let _ = CloseHandle(self.handle);
        }
    }
}

/// Parses a human shortcut spec like `"Ctrl+Shift+Space"`, `"Alt+Space"`,
/// `"Ctrl+Alt+S"`, or `"Ctrl+Shift+F9"` into Win32 `(modifiers, vk, normalized)`.
pub fn parse_hotkey(spec: &str) -> Result<(u32, u32, String), String> {
    let mut mods: u32 = MOD_NOREPEAT.0;
    let mut mod_names: Vec<&'static str> = Vec::new();
    let mut vk: Option<(u32, String)> = None;

    for raw in spec.split('+').map(str::trim).filter(|s| !s.is_empty()) {
        let low = raw.to_ascii_lowercase();
        match low.as_str() {
            "ctrl" | "control" => {
                if mods & MOD_CONTROL.0 == 0 {
                    mods |= MOD_CONTROL.0;
                    mod_names.push("Ctrl");
                }
            }
            "shift" => {
                if mods & MOD_SHIFT.0 == 0 {
                    mods |= MOD_SHIFT.0;
                    mod_names.push("Shift");
                }
            }
            "alt" | "option" => {
                if mods & MOD_ALT.0 == 0 {
                    mods |= MOD_ALT.0;
                    mod_names.push("Alt");
                }
            }
            "win" | "super" | "cmd" => {
                if mods & MOD_WIN.0 == 0 {
                    mods |= MOD_WIN.0;
                    mod_names.push("Win");
                }
            }
            "space" => vk = Some((0x20, "Space".into())),
            "tab" => vk = Some((0x09, "Tab".into())),
            "enter" | "return" => vk = Some((0x0D, "Enter".into())),
            "slash" | "/" => vk = Some((0xBF, "/".into())),
            "grave" | "`" => vk = Some((0xC0, "`".into())),
            other => {
                if let Some(n) = other.strip_prefix('f').and_then(|d| d.parse::<u32>().ok())
                    && (1..=12).contains(&n)
                {
                    vk = Some((0x70 + n - 1, format!("F{n}")));
                } else if other.len() == 1 && other.as_bytes()[0].is_ascii_alphanumeric() {
                    let ch = other.as_bytes()[0].to_ascii_uppercase();
                    vk = Some((ch as u32, (ch as char).to_string()));
                } else {
                    return Err(format!("Unsupported shortcut key {raw:?}"));
                }
            }
        }
    }

    if mod_names.is_empty() {
        return Err("Global shortcut must include at least one modifier (Ctrl, Alt, Shift, or Win).".into());
    }
    let (code, key_name) = vk.ok_or("Global shortcut needs a main key (e.g. Space, K, F9).")?;
    let mut parts: Vec<String> = mod_names.into_iter().map(String::from).collect();
    parts.push(key_name);
    Ok((mods, code, parts.join("+")))
}

struct TrayGlobal {
    tx: Sender<TrayEvent>,
    wake_msg: u32,
    pending_hotkey: Option<String>,
    target_hwnd: isize,
    noactivate_on_show: bool,
    wake_ui: Option<Box<dyn Fn() + Send + Sync>>,
}

static TRAY_STATE: OnceLock<Mutex<Option<TrayGlobal>>> = OnceLock::new();

fn send_tray(ev: TrayEvent) {
    if let Some(m) = TRAY_STATE.get()
        && let Ok(g) = m.lock()
        && let Some(st) = g.as_ref()
    {
        let _ = st.tx.send(ev);
        if let Some(cb) = &st.wake_ui {
            cb();
        }
    }
}

fn toggle_or_show_target(force_show: bool, open_settings: bool) {
    let (target, noactivate) = TRAY_STATE
        .get()
        .and_then(|m| m.lock().ok())
        .and_then(|g| g.as_ref().map(|s| (s.target_hwnd, s.noactivate_on_show)))
        .unwrap_or((0, false));
    if target == 0 {
        send_tray(if open_settings {
            TrayEvent::OpenSettings { prev_foreground: 0 }
        } else {
            TrayEvent::Summoned { prev_foreground: 0 }
        });
        return;
    }
    let currently_vis = is_window_visible(target);
    if !currently_vis || force_show {
        let fg = foreground_hwnd();
        let prev = if fg != target { fg } else { 0 };
        show_window(target, open_settings || !noactivate);
        if open_settings {
            send_tray(TrayEvent::OpenSettings { prev_foreground: prev });
        } else {
            send_tray(TrayEvent::Summoned { prev_foreground: prev });
        }
    } else {
        hide_window(target);
        send_tray(TrayEvent::Hidden);
    }
}

fn wake_msg_id() -> u32 {
    TRAY_STATE
        .get()
        .and_then(|m| m.lock().ok())
        .and_then(|g| g.as_ref().map(|s| s.wake_msg))
        .unwrap_or(0)
}

static TRAY_BGRA: &[u8] = include_bytes!("simmy-tray-32.bgra");

fn create_simmy_icon() -> HICON {
    // Bespoke 32x32 monochrome obsidian squircle tray icon (top-down BGRA).
    const W: i32 = 32;
    const H: i32 = 32;
    const BYTE_LEN: usize = (W * H * 4) as usize;
    unsafe {
        let mut bi = BITMAPINFO::default();
        bi.bmiHeader = BITMAPINFOHEADER {
            biSize: size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: W,
            biHeight: -H, // top-down
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB.0,
            ..Default::default()
        };
        let mut bits: *mut c_void = std::ptr::null_mut();
        let hdc = CreateCompatibleDC(None);
        let Ok(color_bmp) = CreateDIBSection(Some(hdc), &bi, DIB_RGB_COLORS, &mut bits, None, 0) else {
            let _ = DeleteDC(hdc);
            return HICON::default();
        };
        let mask_bmp: HBITMAP = CreateDIBSection(Some(hdc), &bi, DIB_RGB_COLORS, &mut std::ptr::null_mut(), None, 0)
            .unwrap_or_default();
        if !bits.is_null() && TRAY_BGRA.len() == BYTE_LEN {
            let pixels = std::slice::from_raw_parts_mut(bits as *mut u8, BYTE_LEN);
            pixels.copy_from_slice(TRAY_BGRA);
        }
        let info = ICONINFO {
            fIcon: BOOL(1),
            xHotspot: 0,
            yHotspot: 0,
            hbmMask: mask_bmp,
            hbmColor: color_bmp,
        };
        let icon = CreateIconIndirect(&info).unwrap_or_default();
        let _ = DeleteObject(color_bmp.into());
        if !mask_bmp.0.is_null() {
            let _ = DeleteObject(mask_bmp.into());
        }
        let _ = DeleteDC(hdc);
        icon
    }
}

fn bind_hotkey_on(hwnd: HWND, spec: &str) {
    unsafe {
        let _ = UnregisterHotKey(Some(hwnd), HOTKEY_ID);
    }
    match parse_hotkey(spec) {
        Ok((mods, vk, norm)) => {
            let res = unsafe { RegisterHotKey(Some(hwnd), HOTKEY_ID, HOT_KEY_MODIFIERS(mods), vk) };
            match res {
                Ok(()) => send_tray(TrayEvent::HotkeyRegistered(norm)),
                Err(e) => send_tray(TrayEvent::HotkeyConflict {
                    spec: norm,
                    reason: format!("Shortcut is already in use by another app ({e})"),
                }),
            }
        }
        Err(reason) => send_tray(TrayEvent::HotkeyConflict {
            spec: spec.to_string(),
            reason,
        }),
    }
}

fn show_context_menu(hwnd: HWND) {
    unsafe {
        let Ok(menu) = CreatePopupMenu() else { return };
        let _ = AppendMenuW(menu, MF_STRING, MENU_TOGGLE, w!("Open / Hide Simmy"));
        let _ = AppendMenuW(menu, MF_STRING, MENU_VOICE, w!("Toggle Voice (Gemini Live)"));
        let _ = AppendMenuW(menu, MF_STRING, MENU_PAUSE, w!("Pause / Resume"));
        let _ = AppendMenuW(menu, MF_STRING, MENU_CLEAR_OVERLAYS, w!("Clear Overlays"));
        let _ = AppendMenuW(menu, MF_STRING, MENU_SETTINGS, w!("Settings…"));
        let _ = AppendMenuW(menu, MF_SEPARATOR, 0, PCWSTR::null());
        let _ = AppendMenuW(menu, MF_STRING, MENU_QUIT, w!("Quit Simmy"));
        let mut pt = POINT::default();
        let _ = GetCursorPos(&mut pt);
        let _ = SetForegroundWindow(hwnd);
        let _ = TrackPopupMenu(menu, TPM_LEFTALIGN | TPM_BOTTOMALIGN, pt.x, pt.y, Some(0), hwnd, None);
        let _ = DestroyMenu(menu);
    }
}

unsafe extern "system" fn tray_wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let wake = wake_msg_id();
    if wake != 0 && msg == wake {
        toggle_or_show_target(true, false);
        return LRESULT(0);
    }
    match msg {
        WM_HOTKEY if wparam.0 as i32 == HOTKEY_ID => {
            toggle_or_show_target(false, false);
            LRESULT(0)
        }
        WM_TRAY_ICON => {
            let mouse_msg = (lparam.0 & 0xFFFF) as u32;
            match mouse_msg {
                WM_LBUTTONUP | WM_LBUTTONDBLCLK => toggle_or_show_target(false, false),
                WM_RBUTTONUP => show_context_menu(hwnd),
                _ => {}
            }
            LRESULT(0)
        }
        WM_REBIND_HOTKEY => {
            let spec = TRAY_STATE
                .get()
                .and_then(|m| m.lock().ok())
                .and_then(|mut g| g.as_mut().and_then(|s| s.pending_hotkey.take()));
            if let Some(s) = spec {
                bind_hotkey_on(hwnd, &s);
            }
            LRESULT(0)
        }
        WM_COMMAND => {
            match wparam.0 & 0xFFFF {
                MENU_TOGGLE => toggle_or_show_target(false, false),
                MENU_VOICE => send_tray(TrayEvent::ToggleVoice),
                MENU_PAUSE => send_tray(TrayEvent::TogglePause),
                MENU_CLEAR_OVERLAYS => send_tray(TrayEvent::ClearOverlays),
                MENU_SETTINGS => toggle_or_show_target(true, true),
                MENU_QUIT => {
                    // Ensure GUI window wakes up so eframe processes Close cleanly even when hidden.
                    let target = TRAY_STATE
                        .get()
                        .and_then(|m| m.lock().ok())
                        .and_then(|g| g.as_ref().map(|s| s.target_hwnd))
                        .unwrap_or(0);
                    if target != 0 {
                        show_window(target, false);
                    }
                    send_tray(TrayEvent::Quit);
                }
                _ => {}
            }
            LRESULT(0)
        }
        WM_DESTROY => {
            unsafe { PostQuitMessage(0) };
            LRESULT(0)
        }
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

/// Manages the native Windows notification-area icon and global keyboard shortcut.
pub struct TrayHost {
    hwnd: isize,
    rx: Receiver<TrayEvent>,
    thread: Option<JoinHandle<()>>,
}

impl TrayHost {
    pub fn start(initial_hotkey: &str) -> Result<Self, String> {
        let (tx, rx) = mpsc::channel();
        let wake_msg = unsafe { RegisterWindowMessageW(WAKE_MSG_NAME) };
        let lock = TRAY_STATE.get_or_init(|| Mutex::new(None));
        *lock.lock().map_err(|_| "tray mutex poisoned")? = Some(TrayGlobal {
            tx,
            wake_msg,
            pending_hotkey: None,
            target_hwnd: 0,
            noactivate_on_show: false,
            wake_ui: None,
        });

        let hk = initial_hotkey.to_string();
        let (ready_tx, ready_rx) = mpsc::channel::<Result<isize, String>>();
        let thread = thread::Builder::new()
            .name("simmy-tray-hotkey".into())
            .spawn(move || unsafe {
                let instance = GetModuleHandleW(None).unwrap_or_default();
                let wc = WNDCLASSW {
                    lpfnWndProc: Some(tray_wndproc),
                    hInstance: HINSTANCE(instance.0),
                    lpszClassName: TRAY_CLASS,
                    ..Default::default()
                };
                RegisterClassW(&wc);
                let Ok(hwnd) = CreateWindowExW(
                    Default::default(),
                    TRAY_CLASS,
                    w!("SimmyTray"),
                    WS_OVERLAPPED,
                    0,
                    0,
                    0,
                    0,
                    None,
                    None,
                    Some(HINSTANCE(instance.0)),
                    None,
                ) else {
                    let _ = ready_tx.send(Err("Failed to create tray window".into()));
                    return;
                };

                let icon = create_simmy_icon();
                let mut nid = NOTIFYICONDATAW {
                    cbSize: size_of::<NOTIFYICONDATAW>() as u32,
                    hWnd: hwnd,
                    uID: 1,
                    uFlags: NIF_MESSAGE | NIF_ICON | NIF_TIP,
                    uCallbackMessage: WM_TRAY_ICON,
                    hIcon: icon,
                    ..Default::default()
                };
                let tip = wide(&format!("Simmy — {hk} (click to open)"));
                let n = tip.len().min(nid.szTip.len());
                nid.szTip[..n].copy_from_slice(&tip[..n]);
                let _ = Shell_NotifyIconW(NIM_ADD, &nid);

                bind_hotkey_on(hwnd, &hk);
                let _ = ready_tx.send(Ok(hwnd.0 as isize));

                let mut msg = MSG::default();
                while crate::hooks::pumped(windows::Win32::UI::WindowsAndMessaging::GetMessageW(
                    &mut msg, None, 0, 0,
                )
                .0) == crate::hooks::Pumped::Message
                {
                    let _ = TranslateMessage(&msg);
                    DispatchMessageW(&msg);
                }

                let _ = UnregisterHotKey(Some(hwnd), HOTKEY_ID);
                let _ = Shell_NotifyIconW(NIM_DELETE, &nid);
                if !icon.0.is_null() {
                    let _ = DestroyIcon(icon);
                }
            })
            .map_err(|e| format!("tray thread: {e}"))?;

        let hwnd = ready_rx
            .recv_timeout(Duration::from_secs(3))
            .map_err(|_| "tray host did not start".to_string())??;

        Ok(Self {
            hwnd,
            rx,
            thread: Some(thread),
        })
    }

    /// Register Simmy's floating window HWND + UI repaint callback so hotkeys,
    /// tray clicks, and single-instance wakeups work instantaneously even when
    /// the floating window is hidden at 0% CPU.
    pub fn bind_target_window(&self, hwnd: isize, wake_ui: Box<dyn Fn() + Send + Sync>) {
        if let Some(m) = TRAY_STATE.get()
            && let Ok(mut g) = m.lock()
            && let Some(st) = g.as_mut()
        {
            st.target_hwnd = hwnd;
            st.wake_ui = Some(wake_ui);
        }
    }

    pub fn set_noactivate_on_show(&self, noactivate: bool) {
        if let Some(m) = TRAY_STATE.get()
            && let Ok(mut g) = m.lock()
            && let Some(st) = g.as_mut()
        {
            st.noactivate_on_show = noactivate;
        }
    }

    /// Re-register the global hotkey live (e.g. when changed in Settings).
    pub fn set_hotkey(&self, spec: &str) {
        if let Some(m) = TRAY_STATE.get()
            && let Ok(mut g) = m.lock()
            && let Some(st) = g.as_mut()
        {
            st.pending_hotkey = Some(spec.to_string());
        }
        unsafe {
            let _ = PostMessageW(
                Some(HWND(self.hwnd as *mut c_void)),
                WM_REBIND_HOTKEY,
                WPARAM(0),
                LPARAM(0),
            );
        }
    }

    pub fn drain(&self) -> Vec<TrayEvent> {
        self.rx.try_iter().collect()
    }
}

impl Drop for TrayHost {
    fn drop(&mut self) {
        unsafe {
            let _ = PostMessageW(
                Some(HWND(self.hwnd as *mut c_void)),
                WM_DESTROY,
                WPARAM(0),
                LPARAM(0),
            );
            let _ = DestroyWindow(HWND(self.hwnd as *mut c_void));
        }
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
        if let Some(m) = TRAY_STATE.get()
            && let Ok(mut g) = m.lock()
        {
            *g = None;
        }
    }
}

/// Exclude a window (Simmy's floating bar or overlay) from `Windows.Graphics.Capture`
/// so Simmy never recursively captures its own UI or annotations.
pub fn exclude_hwnd_from_capture(raw_hwnd: isize) -> bool {
    if raw_hwnd == 0 {
        return false;
    }
    unsafe { SetWindowDisplayAffinity(HWND(raw_hwnd as *mut c_void), WDA_EXCLUDEFROMCAPTURE).is_ok() }
}

/// Apply modern Windows 11 DWM Acrylic frosted glass backdrop, smooth rounded corners
/// (with native floating drop shadow), immersive dark/light mode, and a subtle specular
/// monochrome border to Simmy's floating window. Errors are ignored gracefully on older builds.
pub fn apply_luxury_window_chrome(hwnd: isize, dark: bool) {
    if hwnd == 0 {
        return;
    }
    unsafe {
        let h = HWND(hwnd as *mut c_void);

        let dark_mode = BOOL(if dark { 1 } else { 0 });
        let _ = DwmSetWindowAttribute(
            h,
            DWMWA_USE_IMMERSIVE_DARK_MODE,
            &dark_mode as *const BOOL as *const c_void,
            size_of::<BOOL>() as u32,
        );

        let corner: DWM_WINDOW_CORNER_PREFERENCE = DWMWCP_ROUND;
        let _ = DwmSetWindowAttribute(
            h,
            DWMWA_WINDOW_CORNER_PREFERENCE,
            &corner as *const DWM_WINDOW_CORNER_PREFERENCE as *const c_void,
            size_of::<DWM_WINDOW_CORNER_PREFERENCE>() as u32,
        );

        // True Windows 11 desktop Acrylic frosted glass blur behind floating UI.
        let backdrop: DWM_SYSTEMBACKDROP_TYPE = DWMSBT_TRANSIENTWINDOW;
        let _ = DwmSetWindowAttribute(
            h,
            DWMWA_SYSTEMBACKDROP_TYPE,
            &backdrop as *const DWM_SYSTEMBACKDROP_TYPE as *const c_void,
            size_of::<DWM_SYSTEMBACKDROP_TYPE>() as u32,
        );

        // Subtle luminous monochrome glass rim (Win32 COLORREF 0x00BBGGRR).
        let border_color: u32 = if dark { 0x00424246 } else { 0x00D4D4DA };
        let _ = DwmSetWindowAttribute(
            h,
            DWMWA_BORDER_COLOR,
            &border_color as *const u32 as *const c_void,
            size_of::<u32>() as u32,
        );
    }
}

/// Find a visible top-level window belonging to the current process whose title
/// starts with `prefix` (used to configure Simmy's own eframe HWND).
pub fn find_own_window(title_prefix: &str) -> Option<isize> {
    struct Ctx {
        pid: u32,
        prefix: String,
        found: isize,
    }
    unsafe extern "system" fn cb(hwnd: HWND, lparam: LPARAM) -> BOOL {
        let ctx = unsafe { &mut *(lparam.0 as *mut Ctx) };
        if crate::win::probe::pid_of(hwnd) == ctx.pid {
            let mut buf = [0u16; 256];
            let n = unsafe { GetWindowTextW(hwnd, &mut buf) };
            let title = String::from_utf16_lossy(&buf[..n.max(0) as usize]);
            if title.starts_with(&ctx.prefix) {
                ctx.found = hwnd.0 as isize;
                return BOOL(0);
            }
        }
        BOOL(1)
    }
    let mut ctx = Ctx {
        pid: std::process::id(),
        prefix: title_prefix.to_string(),
        found: 0,
    };
    unsafe {
        let _ = EnumWindows(Some(cb), LPARAM(&mut ctx as *mut Ctx as isize));
    }
    (ctx.found != 0).then_some(ctx.found)
}

pub fn foreground_hwnd() -> isize {
    unsafe { GetForegroundWindow().0 as isize }
}

static SAVED_POS: OnceLock<Mutex<(i32, i32)>> = OnceLock::new();

pub fn is_window_visible(raw_hwnd: isize) -> bool {
    if raw_hwnd == 0 {
        return false;
    }
    unsafe {
        let h = HWND(raw_hwnd as *mut c_void);
        if !IsWindowVisible(h).as_bool() {
            return false;
        }
        let mut r = windows::Win32::Foundation::RECT::default();
        if GetWindowRect(h, &mut r).is_ok() {
            r.left > -10_000 && r.top > -10_000
        } else {
            true
        }
    }
}

pub fn restore_foreground(raw_hwnd: isize) {
    if raw_hwnd != 0 {
        unsafe {
            let _ = SetForegroundWindow(HWND(raw_hwnd as *mut c_void));
        }
    }
}

/// Toggle `WS_EX_NOACTIVATE` on Simmy's floating window (for "Keep focus in target app").
pub fn set_window_noactivate(raw_hwnd: isize, noactivate: bool) {
    if raw_hwnd == 0 {
        return;
    }
    unsafe {
        let h = HWND(raw_hwnd as *mut c_void);
        let ex = GetWindowLongPtrW(h, GWL_EXSTYLE);
        let next = if noactivate {
            ex | WS_EX_NOACTIVATE.0 as isize
        } else {
            ex & !(WS_EX_NOACTIVATE.0 as isize)
        };
        if next != ex {
            let _ = SetWindowLongPtrW(h, GWL_EXSTYLE, next);
        }
    }
}

pub fn show_window(raw_hwnd: isize, focus: bool) {
    if raw_hwnd == 0 {
        return;
    }
    let pos = SAVED_POS
        .get()
        .and_then(|m| m.lock().ok())
        .map(|g| *g)
        .filter(|&(x, y)| x > -10_000 && y > -10_000);
    unsafe {
        let h = HWND(raw_hwnd as *mut c_void);
        let ex = GetWindowLongPtrW(h, GWL_EXSTYLE);
        let _ = SetWindowLongPtrW(h, GWL_EXSTYLE, ex & !(WS_EX_TOOLWINDOW.0 as isize));
        if let Some((x, y)) = pos {
            let flags = if focus { SWP_NOSIZE } else { SWP_NOSIZE | SWP_NOACTIVATE };
            let _ = SetWindowPos(h, Some(HWND_TOPMOST), x, y, 0, 0, flags);
        } else {
            let flags = if focus {
                SWP_NOMOVE | SWP_NOSIZE
            } else {
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            };
            let _ = SetWindowPos(h, Some(HWND_TOPMOST), 0, 0, 0, 0, flags);
        }
        if focus {
            let _ = ShowWindow(h, SW_SHOW);
            let _ = ShowWindow(h, SW_RESTORE);
            let _ = SetForegroundWindow(h);
        } else {
            let _ = ShowWindow(h, SW_SHOWNOACTIVATE);
        }
    }
}

/// Park Simmy cleanly off-screen as a tool window (invisible on all monitors,
/// hidden from Alt+Tab and taskbar) instead of `SW_HIDE`, avoiding winit/eframe's
/// 100%-CPU hidden-window redraw spin on Windows while keeping < 1 ms summon.
pub fn hide_window(raw_hwnd: isize) {
    if raw_hwnd == 0 {
        return;
    }
    unsafe {
        let h = HWND(raw_hwnd as *mut c_void);
        let mut r = windows::Win32::Foundation::RECT::default();
        if GetWindowRect(h, &mut r).is_ok() && r.left > -10_000 && r.top > -10_000 {
            let slot = SAVED_POS.get_or_init(|| Mutex::new((360, 18)));
            if let Ok(mut g) = slot.lock() {
                *g = (r.left, r.top);
            }
        }
        let ex = GetWindowLongPtrW(h, GWL_EXSTYLE);
        let _ = SetWindowLongPtrW(h, GWL_EXSTYLE, ex | WS_EX_TOOLWINDOW.0 as isize);
        let _ = SetWindowPos(
            h,
            None,
            -32_000,
            -32_000,
            0,
            0,
            SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
        );
    }
}

/// Optional explicit Windows login autostart (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`).
/// Never enabled automatically; controlled strictly by user Settings toggle.
const RUN_KEY: PCWSTR = w!("Software\\Microsoft\\Windows\\CurrentVersion\\Run");
const RUN_VALUE: PCWSTR = w!("Simmy");

pub fn is_login_autostart_enabled() -> bool {
    unsafe {
        let mut hkey = HKEY::default();
        if RegOpenKeyExW(HKEY_CURRENT_USER, RUN_KEY, Some(0), KEY_QUERY_VALUE, &mut hkey).is_err() {
            return false;
        }
        let ok = RegQueryValueExW(hkey, RUN_VALUE, None, None, None, None).is_ok();
        let _ = RegCloseKey(hkey);
        ok
    }
}

pub fn set_login_autostart(enabled: bool, exe_path: &Path) -> Result<(), String> {
    unsafe {
        let mut hkey = HKEY::default();
        RegOpenKeyExW(HKEY_CURRENT_USER, RUN_KEY, Some(0), KEY_SET_VALUE, &mut hkey)
            .ok()
            .map_err(|e| format!("Could not open Windows Run registry key: {e}"))?;
        let res = if enabled {
            let quoted = format!("\"{}\" --minimized", exe_path.display());
            let w: Vec<u16> = wide(&quoted);
            let bytes = std::slice::from_raw_parts(w.as_ptr() as *const u8, w.len() * 2);
            RegSetValueExW(hkey, RUN_VALUE, Some(0), REG_SZ, Some(bytes))
                .ok()
                .map_err(|e| format!("Could not enable login autostart: {e}"))
        } else {
            // Deleting an absent value is fine.
            let _ = RegDeleteValueW(hkey, RUN_VALUE);
            Ok(())
        };
        let _ = RegCloseKey(hkey);
        res
    }
}

/// Windows Job Object configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` so
/// assigned child processes (the local Python brain) terminate automatically
/// if Simmy exits, crashes, or is force-killed.
pub struct BrainJob {
    handle: HANDLE,
}

impl BrainJob {
    pub fn new() -> Result<Self, String> {
        unsafe {
            let handle = CreateJobObjectW(None, PCWSTR::null())
                .map_err(|e| format!("CreateJobObjectW failed: {e}"))?;
            let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const c_void,
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            )
            .map_err(|e| {
                let _ = CloseHandle(handle);
                format!("SetInformationJobObject failed: {e}")
            })?;
            Ok(Self { handle })
        }
    }

    pub fn assign(&self, child: &Child) -> Result<(), String> {
        let raw = HANDLE(child.as_raw_handle());
        unsafe {
            AssignProcessToJobObject(self.handle, raw)
                .map_err(|e| format!("AssignProcessToJobObject failed: {e}"))
        }
    }
}

impl Drop for BrainJob {
    fn drop(&mut self) {
        unsafe {
            let _ = CloseHandle(self.handle);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_valid_global_hotkeys_and_rejects_unmodified_keys() {
        let (m, vk, norm) = parse_hotkey("ctrl + shift + space").unwrap();
        assert_eq!(vk, 0x20);
        assert_eq!(norm, "Ctrl+Shift+Space");
        assert!(m & MOD_CONTROL.0 != 0 && m & MOD_SHIFT.0 != 0 && m & MOD_NOREPEAT.0 != 0);

        let (_, vk2, norm2) = parse_hotkey("Alt+F9").unwrap();
        assert_eq!(vk2, 0x78);
        assert_eq!(norm2, "Alt+F9");

        assert!(parse_hotkey("Space").is_err());
        assert!(parse_hotkey("Ctrl+").is_err());
        assert!(parse_hotkey("Ctrl+BogusKey").is_err());
    }

    #[test]
    fn embedded_tray_icon_matches_32x32_bgra() {
        assert_eq!(TRAY_BGRA.len(), 32 * 32 * 4);
    }
}
