use std::env;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};
use std::process::Command;

fn main() {
    println!("cargo:rerun-if-changed=resources/simmy.rc");
    println!("cargo:rerun-if-changed=resources/simmy.ico");

    if env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }

    let manifest_dir = match env::var("CARGO_MANIFEST_DIR") {
        Ok(dir) => PathBuf::from(dir),
        Err(e) => {
            println!("cargo:warning=CARGO_MANIFEST_DIR not set ({e}); skipping Windows PE icon embedding");
            return;
        }
    };
    let out_dir = match env::var("OUT_DIR") {
        Ok(dir) => PathBuf::from(dir),
        Err(e) => {
            println!("cargo:warning=OUT_DIR not set ({e}); skipping Windows PE icon embedding");
            return;
        }
    };

    let res_dir = manifest_dir.join("resources");
    let rc_path = res_dir.join("simmy.rc");
    let ico_path = res_dir.join("simmy.ico");
    if !rc_path.is_file() || !ico_path.is_file() {
        println!(
            "cargo:warning=Missing Windows icon resource ({} or {}); skipping PE icon embedding",
            rc_path.display(),
            ico_path.display()
        );
        return;
    }

    let target_env = env::var("CARGO_CFG_TARGET_ENV").unwrap_or_default();
    match target_env.as_str() {
        "gnu" => compile_gnu(&res_dir, &rc_path, &out_dir),
        "msvc" => compile_msvc(&res_dir, &rc_path, &out_dir),
        other => {
            println!(
                "cargo:warning=Unsupported Windows CARGO_CFG_TARGET_ENV={other:?}; skipping PE icon embedding"
            );
        }
    }
}

fn compile_gnu(res_dir: &Path, rc_path: &Path, out_dir: &Path) {
    let out_obj = out_dir.join("simmy-res.o");
    let target_arch = env::var("CARGO_CFG_TARGET_ARCH").unwrap_or_else(|_| "x86_64".into());
    let prefixed_windres = format!("{target_arch}-w64-mingw32-windres");

    let mut last_failure: Option<String> = None;

    for tool in [prefixed_windres.as_str(), "windres", "llvm-windres"] {
        let result = Command::new(tool)
            .arg("-I")
            .arg(res_dir)
            .arg("-i")
            .arg(rc_path)
            .arg("-O")
            .arg("coff")
            .arg("-o")
            .arg(&out_obj)
            .status();

        match result {
            Ok(status) if status.success() && out_obj.is_file() => {
                println!("cargo:rustc-link-arg={}", out_obj.display());
                return;
            }
            Ok(status) => {
                last_failure = Some(format!("{tool} exited with {status}"));
            }
            Err(e) if e.kind() == ErrorKind::NotFound => continue,
            Err(e) => {
                last_failure = Some(format!("{tool} failed to launch: {e}"));
            }
        }
    }

    // Optional fallback when llvm-rc + llvm-cvtres are available without windres.
    let out_res = out_dir.join("simmy-res.res");
    match Command::new("llvm-rc")
        .arg("/I")
        .arg(res_dir)
        .arg("/FO")
        .arg(&out_res)
        .arg(rc_path)
        .status()
    {
        Ok(status) if status.success() && out_res.is_file() => {
            let machine = match target_arch.as_str() {
                "x86_64" => "/MACHINE:X64",
                "x86" => "/MACHINE:X86",
                "aarch64" => "/MACHINE:ARM64",
                _ => "/MACHINE:X64",
            };
            let out_arg = format!("/OUT:{}", out_obj.display());
            match Command::new("llvm-cvtres")
                .arg(machine)
                .arg(out_arg)
                .arg(&out_res)
                .status()
            {
                Ok(cvt_status) if cvt_status.success() && out_obj.is_file() => {
                    println!("cargo:rustc-link-arg={}", out_obj.display());
                    return;
                }
                Ok(cvt_status) => {
                    last_failure = Some(format!("llvm-cvtres exited with {cvt_status}"));
                }
                Err(e) if e.kind() == ErrorKind::NotFound => {
                    last_failure = Some("llvm-rc succeeded but llvm-cvtres was not found".into());
                }
                Err(e) => {
                    last_failure = Some(format!("llvm-cvtres failed to launch: {e}"));
                }
            }
        }
        Ok(status) => {
            last_failure = Some(format!("llvm-rc exited with {status}"));
        }
        Err(e) if e.kind() == ErrorKind::NotFound => {}
        Err(e) => {
            last_failure = Some(format!("llvm-rc failed to launch: {e}"));
        }
    }

    match last_failure {
        Some(err) => println!(
            "cargo:warning=Failed to compile Windows icon resource ({err}); building without embedded EXE icon"
        ),
        None => println!(
            "cargo:warning=No GNU resource compiler ({prefixed_windres}, windres, llvm-windres, or llvm-rc+llvm-cvtres) found on PATH; building without embedded EXE icon"
        ),
    }
}

fn compile_msvc(res_dir: &Path, rc_path: &Path, out_dir: &Path) {
    let out_res = out_dir.join("simmy-res.res");
    let mut rc_tools: Vec<PathBuf> = vec![PathBuf::from("rc.exe")];
    if let Some(sdk_rc) = find_windows_sdk_rc() {
        rc_tools.push(sdk_rc);
    }

    let mut last_failure: Option<String> = None;

    for tool in &rc_tools {
        let result = Command::new(tool)
            .arg("/nologo")
            .arg("/I")
            .arg(res_dir)
            .arg("/fo")
            .arg(&out_res)
            .arg(rc_path)
            .status();

        match result {
            Ok(status) if status.success() && out_res.is_file() => {
                println!("cargo:rustc-link-arg={}", out_res.display());
                return;
            }
            Ok(status) => {
                last_failure = Some(format!("{} exited with {status}", tool.display()));
            }
            Err(e) if e.kind() == ErrorKind::NotFound => continue,
            Err(e) => {
                last_failure = Some(format!("{} failed to launch: {e}", tool.display()));
            }
        }
    }

    // Fallback: llvm-rc emits .res directly understood by MSVC link.exe and lld-link.
    match Command::new("llvm-rc")
        .arg("/I")
        .arg(res_dir)
        .arg("/FO")
        .arg(&out_res)
        .arg(rc_path)
        .status()
    {
        Ok(status) if status.success() && out_res.is_file() => {
            println!("cargo:rustc-link-arg={}", out_res.display());
            return;
        }
        Ok(status) => {
            last_failure = Some(format!("llvm-rc exited with {status}"));
        }
        Err(e) if e.kind() == ErrorKind::NotFound => {}
        Err(e) => {
            last_failure = Some(format!("llvm-rc failed to launch: {e}"));
        }
    }

    match last_failure {
        Some(err) => println!(
            "cargo:warning=Failed to compile Windows icon resource ({err}); building without embedded EXE icon"
        ),
        None => println!(
            "cargo:warning=No MSVC resource compiler (rc.exe, Windows SDK rc.exe, or llvm-rc) found; building without embedded EXE icon"
        ),
    }
}

fn find_windows_sdk_rc() -> Option<PathBuf> {
    let arch = match env::var("CARGO_CFG_TARGET_ARCH").as_deref() {
        Ok("x86_64") => "x64",
        Ok("x86") => "x86",
        Ok("aarch64") => "arm64",
        _ => "x64",
    };
    let pf86 = env::var_os("ProgramFiles(x86)")
        .or_else(|| env::var_os("PROGRAMFILES(X86)"))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(r"C:\Program Files (x86)"));
    let kits_bin = pf86.join("Windows Kits").join("10").join("bin");
    let entries = std::fs::read_dir(&kits_bin).ok()?;
    let mut candidates: Vec<(Vec<u64>, PathBuf)> = entries
        .flatten()
        .filter_map(|entry| {
            let rc = entry.path().join(arch).join("rc.exe");
            if !rc.is_file() {
                return None;
            }
            let ver = entry
                .file_name()
                .to_string_lossy()
                .split('.')
                .map(|part| part.parse::<u64>().unwrap_or(0))
                .collect::<Vec<_>>();
            Some((ver, rc))
        })
        .collect();
    candidates.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    candidates.pop().map(|(_, path)| path)
}
