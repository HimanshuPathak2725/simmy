//! Safe Windows app launcher and polite window closer without shell execution.
//!
//! Resolves common Windows app aliases, checks already-running windows, looks up
//! executables across System32/Windows/PATH/WindowsApps, standard install paths,
//! Registry `App Paths`, and Start Menu `.lnk` shortcuts (exact then fuzzy word
//! matching), and closes apps politely via `WM_CLOSE`.

use std::ffi::{OsStr, c_void};
use std::os::windows::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::Duration;

use openskydive_client_core::backend::AppLauncher;
use windows::Win32::Foundation::{LPARAM, WPARAM};
use windows::Win32::Graphics::Gdi::{GetMonitorInfoW, MONITOR_DEFAULTTONEAREST, MONITORINFO, MonitorFromWindow};
use windows::Win32::System::Registry::{HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE, RRF_RT_REG_SZ, RegGetValueW};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    INPUT, INPUT_0, INPUT_KEYBOARD, KEYBD_EVENT_FLAGS, KEYBDINPUT, KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, SendInput,
    VIRTUAL_KEY,
};
use windows::Win32::UI::Shell::ShellExecuteW;
use windows::Win32::UI::WindowsAndMessaging::{
    GetClassNameW, GetWindowTextW, IsIconic, PostMessageW, SW_MAXIMIZE, SW_MINIMIZE, SW_RESTORE, SW_SHOW,
    SW_SHOWNORMAL, SWP_NOZORDER, SWP_SHOWWINDOW, SetForegroundWindow, SetWindowPos, ShowWindow, WM_CLOSE,
};
use windows::core::{PCWSTR, w};

use super::probe;
use crate::winlist;

const LAUNCH_POLL_ATTEMPTS: usize = 10;
const LAUNCH_POLL_INTERVAL: Duration = Duration::from_millis(70);

pub struct WinAppLauncher;

impl AppLauncher for WinAppLauncher {
    fn open_app(&mut self, name: &str) -> Result<&'static str, String> {
        let name = validate_app_name(name)?;
        let spec = resolve_app(name);

        if spec.prefer_focus_existing
            && let Some(hwnd) = matching_windows(&spec, true).into_iter().next()
        {
            focus_hwnd(hwnd);
            return Ok("window-focus");
        }

        let before = matching_windows(&spec, false);

        if let Some(uri) = spec.uri {
            open_uri(uri).map_err(|e| format!("open_not_found: could not start {name:?}: {e}"))?;
            wait_for_window(&spec, &before);
            return Ok("uri-launch");
        }

        for exe in &spec.exes {
            if let Some(path) = find_exe_anywhere(exe, spec.known_subpaths) {
                Command::new(path)
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .spawn()
                    .map_err(|e| format!("open_not_found: could not start {name:?}: {e}"))?;
                wait_for_window(&spec, &before);
                return Ok("process-launch");
            }
        }

        let shortcut = find_start_menu_shortcut(&spec.shortcuts)
            .ok_or_else(|| format!("open_not_found: no app named {name:?} was found on this computer"))?;
        open_shortcut(&shortcut).map_err(|e| format!("open_not_found: could not start {name:?}: {e}"))?;
        wait_for_window(&spec, &before);
        Ok("start-menu-shortcut")
    }

    fn close_app(&mut self, name: &str) -> Result<&'static str, String> {
        let name = validate_app_name(name)?;
        let spec = resolve_app(name);
        let targets = matching_windows(&spec, true);
        if targets.is_empty() {
            return Err(format!("close_not_found: no open window for {name:?} was found"));
        }
        let mut posted = 0usize;
        for h in targets {
            // SAFETY: `h` is a visible/minimized top-level HWND returned by `probe::windows`
            // and filtered to exclude Simmy itself and Windows desktop shell windows.
            if unsafe { PostMessageW(Some(probe::hwnd(h)), WM_CLOSE, WPARAM(0), LPARAM(0)) }.is_ok() {
                posted += 1;
            }
        }
        if posted == 0 {
            return Err(format!("close_not_found: could not close {name:?}"));
        }
        Ok("wm-close")
    }

    fn open_url(&mut self, url: &str) -> Result<&'static str, String> {
        let url = validate_http_url(url)?;
        let wide: Vec<u16> = url.encode_utf16().chain(Some(0)).collect();
        // SAFETY: `url` is strictly validated as an `http://` or `https://` URL
        // with no whitespace or control chars, and `wide` is NUL-terminated.
        let result = unsafe {
            ShellExecuteW(
                None,
                w!("open"),
                PCWSTR(wide.as_ptr()),
                PCWSTR::null(),
                PCWSTR::null(),
                SW_SHOWNORMAL,
            )
        };
        if result.0 as isize <= 32 {
            Err(format!("url_open_failed: Windows ShellExecuteW returned {}", result.0 as isize))
        } else {
            Ok("shell-url")
        }
    }

    fn focus_window(&mut self, target: &str) -> Result<&'static str, String> {
        let target = validate_window_target(target)?;
        let candidates = collect_window_candidates();
        let hwnd = select_window_for_target(&candidates, target, std::process::id(), false)
            .ok_or_else(|| format!("focus_not_found: no window matching {target:?} was found"))?;
        focus_hwnd(hwnd);
        Ok("window-focus")
    }

    fn arrange_window(&mut self, target: &str, layout: &str) -> Result<&'static str, String> {
        let target = validate_window_target(target)?;
        let layout = layout.trim().to_ascii_lowercase();
        if !is_valid_arrange_layout(&layout) {
            return Err(format!("bad_command: unsupported arrange layout {layout:?}"));
        }
        let candidates = collect_window_candidates();
        let raw_hwnd = select_window_for_target(&candidates, target, std::process::id(), true)
            .ok_or_else(|| format!("arrange_not_found: no window matching {target:?} was found"))?;
        let h = probe::hwnd(raw_hwnd);

        match layout.as_str() {
            "maximize" => {
                // SAFETY: `h` is a verified non-Simmy top-level HWND.
                unsafe {
                    let _ = ShowWindow(h, SW_MAXIMIZE);
                    let _ = SetForegroundWindow(h);
                }
                return Ok("window-arrange");
            }
            "minimize" => {
                // SAFETY: `h` is a verified non-Simmy top-level HWND.
                unsafe {
                    let _ = ShowWindow(h, SW_MINIMIZE);
                }
                return Ok("window-arrange");
            }
            "restore" => {
                // SAFETY: `h` is a verified non-Simmy top-level HWND.
                unsafe {
                    let _ = ShowWindow(h, SW_RESTORE);
                    let _ = SetForegroundWindow(h);
                }
                return Ok("window-arrange");
            }
            _ => {}
        }

        let mut info = MONITORINFO {
            cbSize: size_of::<MONITORINFO>() as u32,
            ..Default::default()
        };
        // SAFETY: `h` is a valid top-level HWND; `info.cbSize` is initialized before `GetMonitorInfoW`.
        let got_monitor = unsafe {
            let monitor = MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST);
            GetMonitorInfoW(monitor, &mut info).as_bool()
        };
        if !got_monitor {
            return Err("arrange_failed: could not query monitor work area".into());
        }
        let work = [info.rcWork.left, info.rcWork.top, info.rcWork.right, info.rcWork.bottom];
        let [x, y, w, height] = arrange_rect(work, &layout)
            .ok_or_else(|| format!("arrange_failed: invalid monitor work area for {layout:?}"))?;

        // SAFETY: restore from maximized/minimized state before repositioning on the monitor work area.
        unsafe {
            let _ = ShowWindow(h, SW_RESTORE);
            SetWindowPos(h, None, x, y, w, height, SWP_NOZORDER | SWP_SHOWWINDOW)
                .map_err(|e| format!("arrange_failed: SetWindowPos failed: {e}"))?;
            let _ = SetForegroundWindow(h);
        }
        Ok("window-arrange")
    }

    fn media_action(&mut self, action: &str) -> Result<&'static str, String> {
        let vk = media_vk(action)?;
        let make = |flags: KEYBD_EVENT_FLAGS| INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VIRTUAL_KEY(vk),
                    wScan: 0,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: crate::keys::EXTRA_INFO,
                },
            },
        };
        let inputs = [
            make(KEYEVENTF_EXTENDEDKEY),
            make(KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP),
        ];
        // SAFETY: `inputs` is a fully initialized 2-element slice of Win32 INPUT records.
        let sent = unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) };
        if sent as usize != inputs.len() {
            return Err("media_failed: Windows SendInput blocked the media key".into());
        }
        Ok("media-key")
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct AppSpec {
    exes: Vec<String>,
    shortcuts: Vec<String>,
    process_stems: Vec<String>,
    title_hints: Vec<String>,
    uri: Option<&'static str>,
    known_subpaths: &'static [&'static str],
    prefer_focus_existing: bool,
}

impl AppSpec {
    fn is_explorer(&self) -> bool {
        self.process_stems.iter().any(|s| s.eq_ignore_ascii_case("explorer"))
    }
}

fn validate_http_url(raw: &str) -> Result<&str, String> {
    let url = raw.trim();
    if url.is_empty()
        || url.chars().count() > 2_000
        || url.chars().any(|c| c.is_control() || c.is_whitespace())
    {
        return Err("bad_command: invalid URL".into());
    }
    let lower = url.to_ascii_lowercase();
    let after = lower
        .strip_prefix("https://")
        .or_else(|| lower.strip_prefix("http://"))
        .ok_or_else(|| "bad_command: url must start with http:// or https://".to_string())?;
    if after.is_empty() {
        return Err("bad_command: url needs a host".into());
    }
    Ok(url)
}

fn validate_window_target(raw: &str) -> Result<&str, String> {
    let target = raw.trim();
    if target.is_empty() || target.chars().count() > 200 || target.chars().any(char::is_control) {
        return Err("bad_command: invalid window target".into());
    }
    Ok(target)
}

fn is_valid_arrange_layout(layout: &str) -> bool {
    matches!(
        layout,
        "left"
            | "right"
            | "top"
            | "bottom"
            | "top-left"
            | "top-right"
            | "bottom-left"
            | "bottom-right"
            | "maximize"
            | "minimize"
            | "restore"
            | "center"
    )
}

/// Computes `[x, y, width, height]` inside `work_area` (`[left, top, right, bottom]`)
/// for geometric window layouts. Returns `None` for non-geometric `ShowWindow` layouts
/// (`maximize`, `minimize`, `restore`), unknown layouts, or degenerate work areas.
fn arrange_rect(work_area: [i32; 4], layout: &str) -> Option<[i32; 4]> {
    let [left, top, right, bottom] = work_area;
    let total_w = right.checked_sub(left)?;
    let total_h = bottom.checked_sub(top)?;
    if total_w <= 0 || total_h <= 0 {
        return None;
    }
    let half_w = total_w / 2;
    let half_h = total_h / 2;
    let rem_w = total_w - half_w;
    let rem_h = total_h - half_h;
    Some(match layout {
        "left" => [left, top, half_w, total_h],
        "right" => [left + half_w, top, rem_w, total_h],
        "top" => [left, top, total_w, half_h],
        "bottom" => [left, top + half_h, total_w, rem_h],
        "top-left" => [left, top, half_w, half_h],
        "top-right" => [left + half_w, top, rem_w, half_h],
        "bottom-left" => [left, top + half_h, half_w, rem_h],
        "bottom-right" => [left + half_w, top + half_h, rem_w, rem_h],
        "center" => {
            let cw = ((total_w as f64) * 0.78).round().clamp(1.0, total_w as f64) as i32;
            let ch = ((total_h as f64) * 0.82).round().clamp(1.0, total_h as f64) as i32;
            let cx = left + (total_w - cw) / 2;
            let cy = top + (total_h - ch) / 2;
            [cx, cy, cw, ch]
        }
        _ => return None,
    })
}

fn media_vk(action: &str) -> Result<u16, String> {
    match action.trim().to_ascii_lowercase().as_str() {
        "play_pause" => Ok(0xB3), // VK_MEDIA_PLAY_PAUSE
        "next" => Ok(0xB0),       // VK_MEDIA_NEXT_TRACK
        "prev" => Ok(0xB1),       // VK_MEDIA_PREV_TRACK
        "vol_up" => Ok(0xAF),     // VK_VOLUME_UP
        "vol_down" => Ok(0xAE),   // VK_VOLUME_DOWN
        "mute" => Ok(0xAD),       // VK_VOLUME_MUTE
        other => Err(format!("bad_command: unknown media action {other:?}")),
    }
}

fn validate_app_name(raw: &str) -> Result<&str, String> {
    let name = raw.trim();
    if name.is_empty()
        || name.len() > 128
        || name
            .chars()
            .any(|c| c.is_control() || matches!(c, '/' | '\\' | ':' | '"' | '\''))
    {
        return Err("bad_command: open expects an application name, without a path or arguments".into());
    }
    if let Some(ext) = Path::new(name).extension().and_then(OsStr::to_str)
        && !ext.eq_ignore_ascii_case("exe")
    {
        return Err("bad_command: Windows app names must be executable names".into());
    }
    Ok(name)
}

fn normalize_key(name: &str) -> String {
    let collapsed = name.split_whitespace().collect::<Vec<_>>().join(" ").to_ascii_lowercase();
    collapsed.strip_suffix(".exe").unwrap_or(&collapsed).to_string()
}

fn vec_strings(items: &[&str]) -> Vec<String> {
    items.iter().map(|s| (*s).to_string()).collect()
}

fn resolve_app(name: &str) -> AppSpec {
    let key = normalize_key(name);
    match key.as_str() {
        "chrome" | "google chrome" => AppSpec {
            exes: vec_strings(&["chrome.exe"]),
            shortcuts: vec_strings(&["google chrome", "chrome"]),
            process_stems: vec_strings(&["chrome"]),
            title_hints: vec_strings(&["google chrome"]),
            uri: None,
            known_subpaths: &["Google\\Chrome\\Application\\chrome.exe"],
            prefer_focus_existing: true,
        },
        "edge" | "microsoft edge" | "msedge" => AppSpec {
            exes: vec_strings(&["msedge.exe"]),
            shortcuts: vec_strings(&["microsoft edge", "edge"]),
            process_stems: vec_strings(&["msedge"]),
            title_hints: vec_strings(&["microsoft edge"]),
            uri: None,
            known_subpaths: &["Microsoft\\Edge\\Application\\msedge.exe"],
            prefer_focus_existing: true,
        },
        "vs code" | "vscode" | "visual studio code" | "code" => AppSpec {
            exes: vec_strings(&["Code.exe"]),
            shortcuts: vec_strings(&["visual studio code", "vs code"]),
            process_stems: vec_strings(&["code"]),
            title_hints: vec_strings(&["visual studio code"]),
            uri: None,
            known_subpaths: &[
                "Programs\\Microsoft VS Code\\Code.exe",
                "Microsoft VS Code\\Code.exe",
            ],
            prefer_focus_existing: true,
        },
        "calculator" | "calc" => AppSpec {
            exes: vec_strings(&["calc.exe"]),
            shortcuts: vec_strings(&["calculator"]),
            process_stems: vec_strings(&["calculatorapp", "calculator", "calc"]),
            title_hints: vec_strings(&["calculator"]),
            uri: None,
            known_subpaths: &[],
            prefer_focus_existing: false,
        },
        "paint" | "ms paint" | "mspaint" => AppSpec {
            exes: vec_strings(&["mspaint.exe"]),
            shortcuts: vec_strings(&["paint"]),
            process_stems: vec_strings(&["mspaint"]),
            title_hints: vec_strings(&["paint"]),
            uri: None,
            known_subpaths: &["Microsoft\\WindowsApps\\mspaint.exe"],
            prefer_focus_existing: false,
        },
        "notepad" => AppSpec {
            exes: vec_strings(&["notepad.exe"]),
            shortcuts: vec_strings(&["notepad"]),
            process_stems: vec_strings(&["notepad"]),
            title_hints: vec_strings(&["notepad"]),
            uri: None,
            known_subpaths: &["Microsoft\\WindowsApps\\notepad.exe"],
            prefer_focus_existing: false,
        },
        "file explorer" | "explorer" | "windows explorer" => AppSpec {
            exes: vec_strings(&["explorer.exe"]),
            shortcuts: vec_strings(&["file explorer"]),
            process_stems: vec_strings(&["explorer"]),
            title_hints: Vec::new(),
            uri: None,
            known_subpaths: &[],
            prefer_focus_existing: false,
        },
        "terminal" | "windows terminal" | "wt" => AppSpec {
            exes: vec_strings(&["wt.exe"]),
            shortcuts: vec_strings(&["windows terminal", "terminal"]),
            process_stems: vec_strings(&["windowsterminal", "wt"]),
            title_hints: vec_strings(&["windows terminal"]),
            uri: None,
            known_subpaths: &["Microsoft\\WindowsApps\\wt.exe"],
            prefer_focus_existing: false,
        },
        "command prompt" | "cmd" => AppSpec {
            exes: vec_strings(&["cmd.exe"]),
            shortcuts: vec_strings(&["command prompt"]),
            process_stems: vec_strings(&["cmd"]),
            title_hints: vec_strings(&["command prompt"]),
            uri: None,
            known_subpaths: &[],
            prefer_focus_existing: false,
        },
        "powershell" | "windows powershell" | "pwsh" => AppSpec {
            exes: vec_strings(&["powershell.exe", "pwsh.exe"]),
            shortcuts: vec_strings(&["windows powershell", "powershell"]),
            process_stems: vec_strings(&["powershell", "pwsh"]),
            title_hints: vec_strings(&["windows powershell", "powershell"]),
            uri: None,
            known_subpaths: &["PowerShell\\7\\pwsh.exe"],
            prefer_focus_existing: false,
        },
        "task manager" | "taskmgr" => AppSpec {
            exes: vec_strings(&["taskmgr.exe"]),
            shortcuts: vec_strings(&["task manager"]),
            process_stems: vec_strings(&["taskmgr"]),
            title_hints: vec_strings(&["task manager"]),
            uri: None,
            known_subpaths: &[],
            prefer_focus_existing: true,
        },
        "snipping tool" | "snippingtool" => AppSpec {
            exes: vec_strings(&["SnippingTool.exe"]),
            shortcuts: vec_strings(&["snipping tool"]),
            process_stems: vec_strings(&["snippingtool", "screensketch"]),
            title_hints: vec_strings(&["snipping tool"]),
            uri: None,
            known_subpaths: &["Microsoft\\WindowsApps\\SnippingTool.exe"],
            prefer_focus_existing: false,
        },
        "settings" | "windows settings" => AppSpec {
            exes: Vec::new(),
            shortcuts: vec_strings(&["settings"]),
            process_stems: vec_strings(&["systemsettings"]),
            title_hints: vec_strings(&["settings"]),
            uri: Some("ms-settings:"),
            known_subpaths: &[],
            prefer_focus_existing: true,
        },
        "word" | "microsoft word" | "winword" => AppSpec {
            exes: vec_strings(&["WINWORD.EXE"]),
            shortcuts: vec_strings(&["word", "microsoft word"]),
            process_stems: vec_strings(&["winword"]),
            title_hints: vec_strings(&["word"]),
            uri: None,
            known_subpaths: &[
                "Microsoft Office\\root\\Office16\\WINWORD.EXE",
                "Microsoft Office\\Office16\\WINWORD.EXE",
            ],
            prefer_focus_existing: true,
        },
        "excel" | "microsoft excel" => AppSpec {
            exes: vec_strings(&["EXCEL.EXE"]),
            shortcuts: vec_strings(&["excel", "microsoft excel"]),
            process_stems: vec_strings(&["excel"]),
            title_hints: vec_strings(&["excel"]),
            uri: None,
            known_subpaths: &[
                "Microsoft Office\\root\\Office16\\EXCEL.EXE",
                "Microsoft Office\\Office16\\EXCEL.EXE",
            ],
            prefer_focus_existing: true,
        },
        "firefox" | "mozilla firefox" => AppSpec {
            exes: vec_strings(&["firefox.exe"]),
            shortcuts: vec_strings(&["firefox", "mozilla firefox"]),
            process_stems: vec_strings(&["firefox"]),
            title_hints: vec_strings(&["mozilla firefox", "firefox"]),
            uri: None,
            known_subpaths: &["Mozilla Firefox\\firefox.exe"],
            prefer_focus_existing: true,
        },
        "brave" | "brave browser" => AppSpec {
            exes: vec_strings(&["brave.exe"]),
            shortcuts: vec_strings(&["brave", "brave browser"]),
            process_stems: vec_strings(&["brave"]),
            title_hints: vec_strings(&["brave"]),
            uri: None,
            known_subpaths: &["BraveSoftware\\Brave-Browser\\Application\\brave.exe"],
            prefer_focus_existing: true,
        },
        "spotify" => AppSpec {
            exes: vec_strings(&["Spotify.exe"]),
            shortcuts: vec_strings(&["spotify"]),
            process_stems: vec_strings(&["spotify"]),
            title_hints: vec_strings(&["spotify"]),
            uri: None,
            known_subpaths: &["Spotify\\Spotify.exe", "Microsoft\\WindowsApps\\Spotify.exe"],
            prefer_focus_existing: true,
        },
        "whatsapp" => AppSpec {
            exes: vec_strings(&["WhatsApp.exe"]),
            shortcuts: vec_strings(&["whatsapp"]),
            process_stems: vec_strings(&["whatsapp"]),
            title_hints: vec_strings(&["whatsapp"]),
            uri: None,
            known_subpaths: &["WhatsApp\\WhatsApp.exe", "Microsoft\\WindowsApps\\WhatsApp.exe"],
            prefer_focus_existing: true,
        },
        "discord" => AppSpec {
            exes: vec_strings(&["Discord.exe"]),
            shortcuts: vec_strings(&["discord"]),
            process_stems: vec_strings(&["discord"]),
            title_hints: vec_strings(&["discord"]),
            uri: None,
            known_subpaths: &["Discord\\Discord.exe"],
            prefer_focus_existing: true,
        },
        _ => {
            let trimmed = name.trim();
            let exe = if trimmed.to_ascii_lowercase().ends_with(".exe") {
                trimmed.to_string()
            } else {
                format!("{trimmed}.exe")
            };
            AppSpec {
                exes: vec![exe],
                shortcuts: vec![key.clone()],
                process_stems: vec![key.clone()],
                title_hints: vec![key],
                uri: None,
                known_subpaths: &[],
                prefer_focus_existing: false,
            }
        }
    }
}

struct WindowCandidate {
    hwnd: isize,
    pid: u32,
    on_screen: bool,
    iconic: bool,
    exe_stem: Option<String>,
    class: String,
    title: String,
}

fn is_explorer_folder_class(class: &str) -> bool {
    class.eq_ignore_ascii_case("CabinetWClass") || class.eq_ignore_ascii_case("ExploreWClass")
}

fn is_browser_stem(stem: &str) -> bool {
    matches!(
        stem.to_ascii_lowercase().as_str(),
        "chrome" | "msedge" | "firefox" | "brave" | "opera" | "vivaldi" | "arc"
    )
}

fn is_ignored_shell_class(class: &str) -> bool {
    winlist::IGNORED_SHELL_CLASSES
        .iter()
        .any(|c| class.eq_ignore_ascii_case(c))
}

fn exe_stem_from_path(image_path: &str) -> Option<String> {
    let file = image_path.rsplit(['\\', '/']).next()?;
    let lower = file.to_ascii_lowercase();
    let stem = lower.strip_suffix(".exe").unwrap_or(&lower);
    (!stem.is_empty()).then(|| stem.to_string())
}

fn matches_by_exe(c: &WindowCandidate, spec: &AppSpec) -> bool {
    let Some(stem) = c.exe_stem.as_deref() else {
        return false;
    };
    if stem.eq_ignore_ascii_case("explorer") {
        return spec.is_explorer() && is_explorer_folder_class(&c.class);
    }
    spec.process_stems.iter().any(|s| stem.eq_ignore_ascii_case(s))
}

fn matches_by_title(c: &WindowCandidate, spec: &AppSpec) -> bool {
    if spec.title_hints.is_empty() {
        return false;
    }
    if let Some(stem) = c.exe_stem.as_deref()
        && (stem.eq_ignore_ascii_case("explorer") || is_browser_stem(stem))
    {
        return false;
    }
    let title = c.title.trim().to_ascii_lowercase();
    if title.is_empty() {
        return false;
    }
    spec.title_hints.iter().any(|hint| {
        title == *hint
            || title == format!("administrator: {hint}")
            || title.ends_with(&format!(" - {hint}"))
            || title.ends_with(&format!(" \u{2014} {hint}"))
            || title.ends_with(&format!(" \u{2013} {hint}"))
    })
}

fn select_matching_windows(
    candidates: &[WindowCandidate],
    spec: &AppSpec,
    own_pid: u32,
    include_minimized_fallback: bool,
) -> Vec<isize> {
    let eligible: Vec<&WindowCandidate> = candidates
        .iter()
        .filter(|c| c.pid != own_pid && !is_ignored_shell_class(&c.class))
        .collect();

    let on_screen_exe: Vec<isize> = eligible
        .iter()
        .filter(|c| c.on_screen && matches_by_exe(c, spec))
        .map(|c| c.hwnd)
        .collect();
    if !on_screen_exe.is_empty() {
        return on_screen_exe;
    }

    let on_screen_title: Vec<isize> = eligible
        .iter()
        .filter(|c| c.on_screen && matches_by_title(c, spec))
        .map(|c| c.hwnd)
        .collect();
    if !on_screen_title.is_empty() {
        return on_screen_title;
    }

    if !include_minimized_fallback {
        return Vec::new();
    }

    let iconic_exe: Vec<isize> = eligible
        .iter()
        .filter(|c| c.iconic && matches_by_exe(c, spec))
        .map(|c| c.hwnd)
        .collect();
    if !iconic_exe.is_empty() {
        return iconic_exe;
    }

    eligible
        .iter()
        .filter(|c| c.iconic && matches_by_title(c, spec))
        .map(|c| c.hwnd)
        .collect()
}

fn window_class(raw_hwnd: isize) -> String {
    let mut buf = [0u16; 256];
    // SAFETY: read-only query on a top-level HWND into a stack buffer.
    let n = unsafe { GetClassNameW(probe::hwnd(raw_hwnd), &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

fn window_title(raw_hwnd: isize) -> String {
    let mut buf = [0u16; 512];
    // SAFETY: read-only query on a top-level HWND into a stack buffer.
    let n = unsafe { GetWindowTextW(probe::hwnd(raw_hwnd), &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

fn collect_window_candidates() -> Vec<WindowCandidate> {
    probe::windows()
        .into_iter()
        .map(|(hwnd, info)| {
            // SAFETY: read-only check on a top-level HWND from EnumWindows.
            let iconic = unsafe { IsIconic(probe::hwnd(hwnd)) }.as_bool();
            let exe_stem = probe::image_path(info.owner.pid).and_then(|p| exe_stem_from_path(&p));
            WindowCandidate {
                hwnd,
                pid: info.owner.pid,
                on_screen: info.on_screen,
                iconic,
                exe_stem,
                class: window_class(hwnd),
                title: window_title(hwnd),
            }
        })
        .collect()
}

fn is_eligible_app_window(c: &WindowCandidate, own_pid: u32) -> bool {
    if c.pid == own_pid || is_ignored_shell_class(&c.class) {
        return false;
    }
    if c.exe_stem
        .as_deref()
        .is_some_and(|s| s.eq_ignore_ascii_case("explorer"))
        && !is_explorer_folder_class(&c.class)
    {
        return false;
    }
    true
}

fn select_window_for_target(
    candidates: &[WindowCandidate],
    target: &str,
    own_pid: u32,
    allow_active: bool,
) -> Option<isize> {
    if allow_active && target.eq_ignore_ascii_case("_active") {
        let titled = candidates
            .iter()
            .find(|c| is_eligible_app_window(c, own_pid) && c.on_screen && !c.title.trim().is_empty());
        if let Some(c) = titled {
            return Some(c.hwnd);
        }
        return candidates
            .iter()
            .find(|c| is_eligible_app_window(c, own_pid) && c.on_screen)
            .map(|c| c.hwnd);
    }

    let spec = resolve_app(target);
    if let Some(hwnd) = select_matching_windows(candidates, &spec, own_pid, true)
        .into_iter()
        .next()
    {
        return Some(hwnd);
    }

    let needle = target.trim().to_ascii_lowercase();
    if needle.is_empty() {
        return None;
    }
    let eligible: Vec<&WindowCandidate> = candidates
        .iter()
        .filter(|c| is_eligible_app_window(c, own_pid))
        .collect();
    if let Some(c) = eligible
        .iter()
        .find(|c| c.on_screen && c.title.to_ascii_lowercase().contains(&needle))
    {
        return Some(c.hwnd);
    }
    eligible
        .iter()
        .find(|c| c.iconic && c.title.to_ascii_lowercase().contains(&needle))
        .map(|c| c.hwnd)
}

fn matching_windows(spec: &AppSpec, include_minimized_fallback: bool) -> Vec<isize> {
    let own_pid = std::process::id();
    let candidates = collect_window_candidates();
    select_matching_windows(&candidates, spec, own_pid, include_minimized_fallback)
}

fn focus_hwnd(raw_hwnd: isize) {
    let h = probe::hwnd(raw_hwnd);
    // SAFETY: `h` is a visible or minimized top-level HWND from `probe::windows`.
    unsafe {
        if IsIconic(h).as_bool() {
            let _ = ShowWindow(h, SW_RESTORE);
        } else {
            let _ = ShowWindow(h, SW_SHOW);
        }
        let _ = SetForegroundWindow(h);
    }
}

fn wait_for_window(spec: &AppSpec, before_hwnds: &[isize]) {
    for _ in 0..LAUNCH_POLL_ATTEMPTS {
        thread::sleep(LAUNCH_POLL_INTERVAL);
        let now = matching_windows(spec, false);
        let appeared = if before_hwnds.is_empty() {
            !now.is_empty()
        } else {
            now.iter().any(|h| !before_hwnds.contains(h))
        };
        if appeared {
            break;
        }
    }
}

fn find_exe_anywhere(exe: &str, known_subpaths: &[&str]) -> Option<PathBuf> {
    find_executable(exe)
        .or_else(|| find_known_install(known_subpaths))
        .or_else(|| find_in_app_paths(exe))
}

fn find_executable(name: &str) -> Option<PathBuf> {
    let current = std::env::current_dir().ok().and_then(|p| p.canonicalize().ok());
    let mut dirs = Vec::new();
    if let Some(root) = std::env::var_os("SystemRoot").or_else(|| std::env::var_os("WINDIR")) {
        let root = PathBuf::from(root);
        dirs.push(root.join("System32"));
        dirs.push(root);
    }
    if let Some(path) = std::env::var_os("PATH") {
        dirs.extend(std::env::split_paths(&path));
    }
    if let Some(local) = std::env::var_os("LOCALAPPDATA") {
        dirs.push(PathBuf::from(local).join("Microsoft").join("WindowsApps"));
    }

    for dir in dirs {
        if !dir.is_absolute()
            || current
                .as_ref()
                .is_some_and(|cwd| dir.canonicalize().ok().as_ref() == Some(cwd))
        {
            continue;
        }
        let candidate = dir.join(name);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

fn find_known_install(subpaths: &[&str]) -> Option<PathBuf> {
    if subpaths.is_empty() {
        return None;
    }
    let roots: Vec<PathBuf> = ["ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "APPDATA"]
        .into_iter()
        .filter_map(std::env::var_os)
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .collect();
    for subpath in subpaths {
        for root in &roots {
            let candidate = root.join(subpath);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

fn find_in_app_paths(exe: &str) -> Option<PathBuf> {
    let subkey: Vec<u16> = format!("SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\{exe}")
        .encode_utf16()
        .chain(Some(0))
        .collect();
    for root in [HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE] {
        let mut size_bytes: u32 = 0;
        // RRF_RT_REG_SZ (without RRF_NOEXPAND) accepts both REG_SZ and auto-expanded REG_EXPAND_SZ.
        // SAFETY: read-only registry query with NUL-terminated subkey string.
        let err = unsafe {
            RegGetValueW(
                root,
                PCWSTR(subkey.as_ptr()),
                PCWSTR::null(),
                RRF_RT_REG_SZ,
                None,
                None,
                Some(&mut size_bytes),
            )
        };
        if err.is_err() || !(2..=8192).contains(&size_bytes) {
            continue;
        }
        let mut buf = vec![0u16; (size_bytes as usize).div_ceil(2)];
        let mut read_bytes = (buf.len() * 2) as u32;
        // SAFETY: `buf` is sized for `read_bytes` bytes.
        let err = unsafe {
            RegGetValueW(
                root,
                PCWSTR(subkey.as_ptr()),
                PCWSTR::null(),
                RRF_RT_REG_SZ,
                None,
                Some(buf.as_mut_ptr() as *mut c_void),
                Some(&mut read_bytes),
            )
        };
        if err.is_err() {
            continue;
        }
        let nul = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
        let raw = String::from_utf16_lossy(&buf[..nul]);
        let trimmed = raw.trim().trim_matches('"');
        if trimmed.is_empty() {
            continue;
        }
        let path = PathBuf::from(trimmed);
        if path.is_file() {
            return Some(path);
        }
    }
    None
}

fn shortcut_words(s: &str) -> Vec<&str> {
    s.split(|c: char| c.is_whitespace() || matches!(c, '-' | '_' | '(' | ')' | '[' | ']'))
        .filter(|w| !w.is_empty())
        .collect()
}

/// Score a Start Menu shortcut `stem` against a normalized `query`.
/// Lower `(tier, stem_len)` is a better match; `None` means no match.
fn score_shortcut_match(stem: &str, query: &str) -> Option<(u8, usize)> {
    let s = stem.trim().to_ascii_lowercase();
    let q = query.trim().to_ascii_lowercase();
    if s.is_empty() || q.is_empty() {
        return None;
    }
    if (s.starts_with("uninstall ") || s.contains(" uninstall")) && !q.contains("uninstall") {
        return None;
    }
    if s == q {
        return Some((0, s.len()));
    }
    let s_words = shortcut_words(&s);
    let q_words = shortcut_words(&q);
    if !q_words.is_empty() && s_words.len() >= q_words.len() {
        if s_words.ends_with(&q_words) || s_words.starts_with(&q_words) {
            return Some((1, s.len()));
        }
        if s_words.windows(q_words.len()).any(|w| w == q_words.as_slice()) {
            return Some((2, s.len()));
        }
        if q_words.iter().all(|qw| s_words.contains(qw)) {
            return Some((3, s.len()));
        }
    }
    if q.len() >= 5 && s.contains(&q) {
        return Some((4, s.len()));
    }
    None
}

fn select_best_shortcut<'a>(candidates: &'a [(String, PathBuf)], queries: &[String]) -> Option<&'a PathBuf> {
    let mut best: Option<((u8, usize, usize), &'a PathBuf)> = None;
    for (stem, path) in candidates {
        for (q_idx, q) in queries.iter().enumerate() {
            if let Some((tier, stem_len)) = score_shortcut_match(stem, q) {
                let key = (tier, q_idx, stem_len);
                if best.is_none_or(|(best_key, _)| key < best_key) {
                    best = Some((key, path));
                }
            }
        }
    }
    best.map(|(_, path)| path)
}

fn find_start_menu_shortcut(queries: &[String]) -> Option<PathBuf> {
    let roots = ["APPDATA", "ProgramData"]
        .into_iter()
        .filter_map(std::env::var_os)
        .map(PathBuf::from)
        .map(|root| {
            root.join("Microsoft")
                .join("Windows")
                .join("Start Menu")
                .join("Programs")
        });
    let mut pending: Vec<PathBuf> = roots.filter(|root| root.is_dir()).collect();
    let mut candidates: Vec<(String, PathBuf)> = Vec::new();
    while let Some(dir) = pending.pop() {
        let Ok(entries) = std::fs::read_dir(dir) else { continue };
        for entry in entries.flatten() {
            let path = entry.path();
            let Ok(kind) = entry.file_type() else { continue };
            if kind.is_dir() {
                pending.push(path);
            } else if path
                .extension()
                .and_then(OsStr::to_str)
                .is_some_and(|ext| ext.eq_ignore_ascii_case("lnk"))
                && let Some(stem) = path.file_stem().and_then(OsStr::to_str)
            {
                candidates.push((stem.to_string(), path));
            }
        }
    }
    select_best_shortcut(&candidates, queries).cloned()
}

fn open_shortcut(path: &Path) -> Result<(), String> {
    let path: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
    // ShellExecute opens only the exact Start-menu shortcut selected by name;
    // no command text or arguments are passed through a shell.
    let result = unsafe {
        ShellExecuteW(
            None,
            w!("open"),
            PCWSTR(path.as_ptr()),
            PCWSTR::null(),
            PCWSTR::null(),
            SW_SHOWNORMAL,
        )
    };
    if result.0 as isize <= 32 {
        Err(format!("Windows ShellExecuteW returned {}", result.0 as isize))
    } else {
        Ok(())
    }
}

fn open_uri(uri: &str) -> Result<(), String> {
    let wide: Vec<u16> = uri.encode_utf16().chain(Some(0)).collect();
    // SAFETY: `uri` is strictly a hardcoded scheme from `resolve_app` (e.g. `ms-settings:`).
    let result = unsafe {
        ShellExecuteW(
            None,
            w!("open"),
            PCWSTR(wide.as_ptr()),
            PCWSTR::null(),
            PCWSTR::null(),
            SW_SHOWNORMAL,
        )
    };
    if result.0 as isize <= 32 {
        Err(format!("Windows ShellExecuteW returned {}", result.0 as isize))
    } else {
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_common_windows_app_aliases() {
        let chrome = resolve_app("Chrome");
        assert_eq!(chrome.exes, vec!["chrome.exe"]);
        assert!(chrome.shortcuts.contains(&"google chrome".to_string()));
        assert!(chrome.prefer_focus_existing);
        assert_eq!(resolve_app("Google Chrome"), chrome);

        let edge = resolve_app("Microsoft Edge");
        assert_eq!(edge.exes, vec!["msedge.exe"]);
        assert_eq!(resolve_app("edge"), edge);

        let vscode = resolve_app("VS Code");
        assert_eq!(vscode.exes, vec!["Code.exe"]);
        assert!(vscode.shortcuts.contains(&"visual studio code".to_string()));
        assert_eq!(resolve_app("vscode"), vscode);
        assert_eq!(resolve_app("Visual Studio Code"), vscode);
        assert_eq!(resolve_app("Code.exe"), vscode);

        assert_eq!(resolve_app("Calculator").exes, vec!["calc.exe"]);
        assert!(resolve_app("calc").process_stems.contains(&"calculatorapp".to_string()));
        assert_eq!(resolve_app("MS Paint").exes, vec!["mspaint.exe"]);
        assert_eq!(resolve_app("Notepad").exes, vec!["notepad.exe"]);
        assert_eq!(resolve_app("File Explorer").exes, vec!["explorer.exe"]);
        assert_eq!(resolve_app("Windows Terminal").exes, vec!["wt.exe"]);
        assert_eq!(resolve_app("Command Prompt").exes, vec!["cmd.exe"]);
        assert_eq!(resolve_app("PowerShell").exes, vec!["powershell.exe", "pwsh.exe"]);
        assert_eq!(resolve_app("Task Manager").exes, vec!["taskmgr.exe"]);
        assert_eq!(resolve_app("Snipping Tool").exes, vec!["SnippingTool.exe"]);
        assert_eq!(resolve_app("Settings").uri, Some("ms-settings:"));
        assert_eq!(resolve_app("Windows Settings").uri, Some("ms-settings:"));
        assert_eq!(resolve_app("Microsoft Word").exes, vec!["WINWORD.EXE"]);
        assert_eq!(resolve_app("Excel").exes, vec!["EXCEL.EXE"]);
        assert_eq!(resolve_app("Firefox").exes, vec!["firefox.exe"]);
        assert_eq!(resolve_app("Brave").exes, vec!["brave.exe"]);
        assert!(resolve_app("Spotify").shortcuts.contains(&"spotify".to_string()));
        assert!(resolve_app("WhatsApp").shortcuts.contains(&"whatsapp".to_string()));
        assert!(resolve_app("Discord").shortcuts.contains(&"discord".to_string()));
    }

    #[test]
    fn validates_app_names_and_rejects_paths_and_scripts() {
        assert!(validate_app_name("Google Chrome").is_ok());
        assert!(validate_app_name("notepad.exe").is_ok());
        assert!(validate_app_name("").is_err());
        assert!(validate_app_name(r"C:\Windows\notepad.exe").is_err());
        assert!(validate_app_name("evil.bat").is_err());
        assert!(validate_app_name("ms-settings:").is_err());
    }

    #[test]
    fn fuzzy_start_menu_matching_prefers_exact_then_clean_word_matches() {
        let items = vec![
            ("Uninstall Visual Studio Code".into(), PathBuf::from("uninstall.lnk")),
            ("Visual Studio 2022".into(), PathBuf::from("vs2022.lnk")),
            ("Visual Studio Code".into(), PathBuf::from("vscode.lnk")),
            ("Google Chrome Beta".into(), PathBuf::from("chrome_beta.lnk")),
            ("Google Chrome".into(), PathBuf::from("chrome.lnk")),
            ("WordPad".into(), PathBuf::from("wordpad.lnk")),
            ("Word".into(), PathBuf::from("word.lnk")),
            ("Windows PowerShell ISE".into(), PathBuf::from("ps_ise.lnk")),
            ("Windows PowerShell".into(), PathBuf::from("ps.lnk")),
        ];

        let chrome = resolve_app("Chrome");
        assert_eq!(
            select_best_shortcut(&items, &chrome.shortcuts),
            Some(&PathBuf::from("chrome.lnk"))
        );

        let vscode = resolve_app("VS Code");
        assert_eq!(
            select_best_shortcut(&items, &vscode.shortcuts),
            Some(&PathBuf::from("vscode.lnk"))
        );

        let word = resolve_app("Word");
        assert_eq!(
            select_best_shortcut(&items, &word.shortcuts),
            Some(&PathBuf::from("word.lnk"))
        );

        let ps = resolve_app("PowerShell");
        assert_eq!(
            select_best_shortcut(&items, &ps.shortcuts),
            Some(&PathBuf::from("ps.lnk"))
        );

        // Word must never falsely match WordPad when Word itself is absent.
        let only_wordpad = vec![("WordPad".into(), PathBuf::from("wordpad.lnk"))];
        assert_eq!(select_best_shortcut(&only_wordpad, &word.shortcuts), None);
    }

    #[test]
    fn window_matching_skips_simmy_explorer_desktop_and_browser_tab_titles() {
        let candidates = vec![
            WindowCandidate {
                hwnd: 1,
                pid: 999, // Simmy's own pid
                on_screen: true,
                iconic: false,
                exe_stem: Some("simmy".into()),
                class: "eframe".into(),
                title: "Notepad".into(),
            },
            WindowCandidate {
                hwnd: 2,
                pid: 100,
                on_screen: true,
                iconic: false,
                exe_stem: Some("chrome".into()),
                class: "Chrome_WidgetWin_1".into(),
                title: "Untitled - Notepad".into(),
            },
            WindowCandidate {
                hwnd: 3,
                pid: 200,
                on_screen: true,
                iconic: false,
                exe_stem: Some("explorer".into()),
                class: "Progman".into(),
                title: "Program Manager".into(),
            },
            WindowCandidate {
                hwnd: 4,
                pid: 200,
                on_screen: true,
                iconic: false,
                exe_stem: Some("explorer".into()),
                class: "CabinetWClass".into(),
                title: "Downloads".into(),
            },
            WindowCandidate {
                hwnd: 5,
                pid: 300,
                on_screen: true,
                iconic: false,
                exe_stem: Some("notepad".into()),
                class: "Notepad".into(),
                title: "notes.txt - Notepad".into(),
            },
        ];

        assert_eq!(
            select_matching_windows(&candidates, &resolve_app("Notepad"), 999, true),
            vec![5]
        );
        assert_eq!(
            select_matching_windows(&candidates, &resolve_app("File Explorer"), 999, true),
            vec![4]
        );
        assert_eq!(
            select_matching_windows(&candidates, &resolve_app("Chrome"), 999, true),
            vec![2]
        );
        // Never match Chrome just because a tab title says "Notepad" when Notepad is not open.
        let without_notepad = &candidates[..4];
        assert!(select_matching_windows(without_notepad, &resolve_app("Notepad"), 999, true).is_empty());
    }

    #[test]
    fn arrange_rect_computes_exact_geometry_for_all_12_layouts() {
        // 1920x1080 display with a 40px bottom taskbar -> work area [0, 0, 1920, 1040].
        let work = [0, 0, 1920, 1040];
        assert_eq!(arrange_rect(work, "left"), Some([0, 0, 960, 1040]));
        assert_eq!(arrange_rect(work, "right"), Some([960, 0, 960, 1040]));
        assert_eq!(arrange_rect(work, "top"), Some([0, 0, 1920, 520]));
        assert_eq!(arrange_rect(work, "bottom"), Some([0, 520, 1920, 520]));
        assert_eq!(arrange_rect(work, "top-left"), Some([0, 0, 960, 520]));
        assert_eq!(arrange_rect(work, "top-right"), Some([960, 0, 960, 520]));
        assert_eq!(arrange_rect(work, "bottom-left"), Some([0, 520, 960, 520]));
        assert_eq!(arrange_rect(work, "bottom-right"), Some([960, 520, 960, 520]));
        // center: 78% width (1498) x 82% height (853), centered.
        assert_eq!(arrange_rect(work, "center"), Some([211, 93, 1498, 853]));

        // Non-geometric ShowWindow layouts are valid layouts and return None from arrange_rect.
        for show_only in ["maximize", "minimize", "restore"] {
            assert!(is_valid_arrange_layout(show_only));
            assert_eq!(arrange_rect(work, show_only), None);
        }
        assert!(!is_valid_arrange_layout("sideways"));
        assert_eq!(arrange_rect(work, "sideways"), None);

        // Secondary monitor with negative origin and odd width/height leaves zero gap.
        let secondary = [-1921, 100, 0, 1181];
        let left = arrange_rect(secondary, "left").unwrap();
        let right = arrange_rect(secondary, "right").unwrap();
        assert_eq!(left[0], -1921);
        assert_eq!(left[0] + left[2], right[0]);
        assert_eq!(left[2] + right[2], 1921);
        assert_eq!(arrange_rect([100, 100, 100, 200], "left"), None);
    }

    #[test]
    fn validates_http_urls_and_rejects_dangerous_schemes() {
        assert_eq!(
            validate_http_url("https://example.com/path?a=1&b=2").unwrap(),
            "https://example.com/path?a=1&b=2"
        );
        assert_eq!(
            validate_http_url("HTTP://localhost:3000/").unwrap(),
            "HTTP://localhost:3000/"
        );
        for bad in [
            "",
            "https://",
            "http://",
            "file:///C:/Windows/System32/cmd.exe",
            "javascript:alert(1)",
            "cmd:/c calc",
            "ms-settings:display",
            "https://example.com/has space",
            "https://example.com/\nfoo",
        ] {
            assert!(validate_http_url(bad).is_err(), "{bad}");
        }
        let too_long = format!("https://example.com/{}", "a".repeat(2_000));
        assert!(validate_http_url(&too_long).is_err());
    }

    #[test]
    fn selects_active_alias_and_title_substring_windows_safely() {
        let candidates = vec![
            WindowCandidate {
                hwnd: 1,
                pid: 999, // Simmy's own pid
                on_screen: true,
                iconic: false,
                exe_stem: Some("simmy".into()),
                class: "eframe".into(),
                title: "Simmy".into(),
            },
            WindowCandidate {
                hwnd: 2,
                pid: 50,
                on_screen: true,
                iconic: false,
                exe_stem: Some("explorer".into()),
                class: "Shell_TrayWnd".into(),
                title: "".into(),
            },
            WindowCandidate {
                hwnd: 3,
                pid: 100,
                on_screen: true,
                iconic: false,
                exe_stem: Some("chrome".into()),
                class: "Chrome_WidgetWin_1".into(),
                title: "YouTube - Google Chrome".into(),
            },
            WindowCandidate {
                hwnd: 4,
                pid: 200,
                on_screen: false,
                iconic: true,
                exe_stem: Some("code".into()),
                class: "Chrome_WidgetWin_1".into(),
                title: "launcher.rs - simmy - Visual Studio Code".into(),
            },
        ];

        // `_active` picks topmost visible non-Simmy app window (Chrome, hwnd 3).
        assert_eq!(select_window_for_target(&candidates, "_active", 999, true), Some(3));
        // Title substring finds Chrome tab ("YouTube") and minimized VS Code file ("launcher.rs").
        assert_eq!(select_window_for_target(&candidates, "youtube", 999, false), Some(3));
        assert_eq!(select_window_for_target(&candidates, "launcher.rs", 999, false), Some(4));
        // Alias resolves minimized VS Code too.
        assert_eq!(select_window_for_target(&candidates, "VS Code", 999, true), Some(4));

        // Media VKs match Windows virtual key codes.
        assert_eq!(media_vk("play_pause").unwrap(), 0xB3);
        assert_eq!(media_vk("next").unwrap(), 0xB0);
        assert_eq!(media_vk("prev").unwrap(), 0xB1);
        assert_eq!(media_vk("vol_up").unwrap(), 0xAF);
        assert_eq!(media_vk("vol_down").unwrap(), 0xAE);
        assert_eq!(media_vk("mute").unwrap(), 0xAD);
        assert!(media_vk("eject").is_err());
    }
}
