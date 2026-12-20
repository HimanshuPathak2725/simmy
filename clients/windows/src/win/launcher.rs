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
use windows::Win32::System::Registry::{HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE, RRF_RT_REG_SZ, RegGetValueW};
use windows::Win32::UI::Shell::ShellExecuteW;
use windows::Win32::UI::WindowsAndMessaging::{
    GetClassNameW, GetWindowTextW, IsIconic, PostMessageW, SW_RESTORE, SW_SHOW, SW_SHOWNORMAL, SetForegroundWindow,
    ShowWindow, WM_CLOSE,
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
            focus_window(hwnd);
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

fn matching_windows(spec: &AppSpec, include_minimized_fallback: bool) -> Vec<isize> {
    let own_pid = std::process::id();
    let candidates: Vec<WindowCandidate> = probe::windows()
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
        .collect();
    select_matching_windows(&candidates, spec, own_pid, include_minimized_fallback)
}

fn focus_window(raw_hwnd: isize) {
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
}
