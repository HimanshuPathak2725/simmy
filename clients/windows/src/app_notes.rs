//! Local notes for a selected Private-mode target app.

use std::fs;
use std::path::PathBuf;

use serde::{Deserialize, Serialize};

const MAX_NOTE_CHARS: usize = 500;

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Note {
    app: String,
    text: String,
}

#[derive(Debug, Serialize, Deserialize)]
struct Store {
    #[serde(default = "version")]
    version: u32,
    #[serde(default)]
    notes: Vec<Note>,
}

fn version() -> u32 {
    1
}

impl Default for Store {
    fn default() -> Self {
        Store {
            version: 1,
            notes: Vec::new(),
        }
    }
}

fn path() -> Result<PathBuf, String> {
    let root = std::env::var_os("APPDATA")
        .map(PathBuf::from)
        .or_else(|| std::env::var_os("USERPROFILE").map(|p| PathBuf::from(p).join("AppData/Roaming")))
        .ok_or("cannot locate your Windows app-data folder")?;
    Ok(root.join("OpenSkydive").join("app-notes.json"))
}

fn load() -> Result<Store, String> {
    let file = path()?;
    match fs::read(&file) {
        Ok(bytes) => {
            let store: Store =
                serde_json::from_slice(&bytes).map_err(|e| format!("cannot read {}: {e}", file.display()))?;
            if store.version != 1 {
                return Err("unsupported app-notes file version".into());
            }
            Ok(store)
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Store::default()),
        Err(e) => Err(format!("cannot read {}: {e}", file.display())),
    }
}

fn save(store: &Store) -> Result<(), String> {
    let file = path()?;
    let dir = file.parent().ok_or("invalid app-data path")?;
    fs::create_dir_all(dir).map_err(|e| format!("cannot create {}: {e}", dir.display()))?;
    let temp = dir.join("app-notes.json.tmp");
    let data = serde_json::to_vec_pretty(store).map_err(|e| format!("cannot encode app notes: {e}"))?;
    fs::write(&temp, data).map_err(|e| format!("cannot write {}: {e}", temp.display()))?;
    fs::rename(&temp, &file).map_err(|e| {
        let _ = fs::remove_file(&temp);
        format!("cannot save {}: {e}", file.display())
    })
}

fn clean_name(app: &str) -> Option<String> {
    let name = app.split_whitespace().collect::<Vec<_>>().join(" ");
    (!name.is_empty() && name.chars().count() <= 120).then_some(name)
}

fn clean_note(text: &str) -> Option<String> {
    let note = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if note.is_empty() || note.chars().count() > MAX_NOTE_CHARS {
        return None;
    }
    let lower = note.to_lowercase();
    if ["password", "passcode", "api key", "secret", "token"]
        .iter()
        .any(|s| lower.contains(s))
    {
        return None;
    }
    if note.split_whitespace().any(|word| {
        let core = word.trim_matches(|c: char| c.is_ascii_punctuation());
        core.len() >= 20
            && core.chars().any(|c| c.is_ascii_alphabetic())
            && core.chars().any(|c| c.is_ascii_digit())
            && core.chars().all(|c| c.is_ascii_alphanumeric() || "-_./+=".contains(c))
    }) {
        return None;
    }
    Some(note)
}

/// Resolve the note only for a Private-mode target. `--private` uses the app's
/// executable stem, matching the Windows client's target picker.
pub fn for_app(app: &str) -> Result<Option<String>, String> {
    let Some(name) = clean_name(app) else { return Ok(None) };
    Ok(load()?
        .notes
        .into_iter()
        .find(|n| n.app.eq_ignore_ascii_case(&name))
        .map(|n| n.text))
}

/// `openskydive-windows notes list|set <app> <text>|remove <app>`.
pub fn command(args: &[String]) -> Result<(), String> {
    match args {
        [action] if action == "list" => {
            let mut notes = load()?.notes;
            notes.sort_by_key(|n| n.app.to_lowercase());
            if notes.is_empty() {
                println!("No app-only notes saved.");
            }
            for note in notes {
                println!("{}: {}", note.app, note.text);
            }
            Ok(())
        }
        [action, app, text] if action == "set" => {
            let name = clean_name(app).ok_or("app name is empty or too long")?;
            let text = clean_note(text)
                .ok_or("note must be 1–500 characters and cannot contain passwords, secrets or API keys")?;
            let mut store = load()?;
            store.notes.retain(|n| !n.app.eq_ignore_ascii_case(&name));
            store.notes.push(Note {
                app: name.clone(),
                text,
            });
            store.notes.sort_by_key(|n| n.app.to_lowercase());
            save(&store)?;
            println!("Saved a note for {name}. It is sent only with --private {name}.");
            Ok(())
        }
        [action, app] if action == "remove" => {
            let name = clean_name(app).ok_or("app name is empty or too long")?;
            let mut store = load()?;
            store.notes.retain(|n| !n.app.eq_ignore_ascii_case(&name));
            save(&store)?;
            println!("Removed the note for {name}, if one was saved.");
            Ok(())
        }
        _ => Err("usage: openskydive-windows notes list | notes set <app> <text> | notes remove <app>".into()),
    }
}
