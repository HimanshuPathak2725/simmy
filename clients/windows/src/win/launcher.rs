//! Start an executable or exact Start-menu app shortcut without passing a command through a shell.

use std::ffi::OsStr;
use std::os::windows::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use openskydive_client_core::backend::AppLauncher;
use windows::Win32::UI::Shell::ShellExecuteW;
use windows::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;
use windows::core::{PCWSTR, w};

pub struct WinAppLauncher;

impl AppLauncher for WinAppLauncher {
    fn open_app(&mut self, name: &str) -> Result<&'static str, String> {
        let name = name.trim();
        if name.is_empty()
            || name.len() > 128
            || name
                .chars()
                .any(|c| c.is_control() || matches!(c, '/' | '\\' | ':' | '"' | '\''))
        {
            return Err("bad_command: open expects an application name, without a path or arguments".into());
        }

        let executable = match Path::new(name).extension().and_then(|ext| ext.to_str()) {
            Some(ext) if ext.eq_ignore_ascii_case("exe") => name.to_string(),
            Some(_) => return Err("bad_command: Windows app names must be executable names".into()),
            None => format!("{name}.exe"),
        };
        if let Some(path) = find_executable(&executable) {
            Command::new(path)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .map_err(|e| format!("open_not_found: could not start {name:?}: {e}"))?;
            return Ok("process-launch");
        }
        let shortcut = find_start_menu_shortcut(name)
            .ok_or_else(|| format!("open_not_found: no app named {name:?} was found on this computer"))?;
        open_shortcut(&shortcut).map_err(|e| format!("open_not_found: could not start {name:?}: {e}"))?;
        Ok("start-menu-shortcut")
    }
}

fn find_start_menu_shortcut(name: &str) -> Option<PathBuf> {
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
                && path
                    .file_stem()
                    .and_then(OsStr::to_str)
                    .is_some_and(|stem| stem.eq_ignore_ascii_case(name))
            {
                return Some(path);
            }
        }
    }
    None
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
            return candidate.canonicalize().ok();
        }
    }
    None
}
