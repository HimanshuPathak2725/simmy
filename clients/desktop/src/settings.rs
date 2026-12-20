//! Persistent Simmy user preferences (`%APPDATA%\Simmy\settings.json`).
//!
//! Strictly enforces permitted Google Gemini models only (no OpenAI, Claude,
//! OpenRouter, DeepSeek, Ollama, or paid fallbacks) and never stores API keys.

use std::path::PathBuf;

use openskydive_client_core::plan::ActionSpeed;
use openskydive_client_core::protocol::Mode;
use serde::{Deserialize, Serialize};

pub const PERMITTED_PLANNER_MODELS: &[&str] = &[
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.1-flash-lite",
];

pub const PERMITTED_LIVE_MODELS: &[&str] = &[
    "gemini-3.8-live",
    "gemini-4-live",
    "gemini-live-1",
    "gemini-3.1-flash-live-preview",
    "gemini-2.5-flash-native-audio-latest",
];

/// Strict monochrome appearance (Obsidian Dark or Pure Light — zero blue accents).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum ThemeMode {
    #[default]
    Dark,
    Light,
}

#[allow(dead_code)]
impl ThemeMode {
    pub fn label(self) -> &'static str {
        match self {
            ThemeMode::Dark => "Dark",
            ThemeMode::Light => "Light",
        }
    }
}

/// Controls where keyboard focus stays while Simmy operates desktop apps.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum FocusPolicy {
    /// Click Simmy to type; pressing Enter sends the instruction and returns
    /// focus to the app you were working in.
    #[default]
    Automatic,
    /// Keep focus inside Simmy's command bar so you can continuously type
    /// follow-ups and corrections while Simmy operates apps in Background mode.
    KeepInSimmy,
    /// Never steal focus from the active target application unless explicitly
    /// summoned with the global shortcut.
    KeepInTarget,
}

#[allow(dead_code)]
impl FocusPolicy {
    pub fn label(self) -> &'static str {
        match self {
            FocusPolicy::Automatic => "Automatic (return focus after Enter)",
            FocusPolicy::KeepInSimmy => "Keep focus in Simmy",
            FocusPolicy::KeepInTarget => "Keep focus in target app",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct SimmySettings {
    pub onboarding_complete: bool,
    pub theme: ThemeMode,
    pub hotkey: String,
    pub custom_instructions: String,
    pub action_speed: ActionSpeed,
    pub focus_policy: FocusPolicy,
    pub overlays_enabled: bool,
    pub overlay_ttl_s: f32,
    pub voice_enabled: bool,
    /// Suppress microphone forwarding while Simmy is speaking out of laptop
    /// speakers (plus acoustic tail) to prevent self-echo repetition loops.
    /// Turn off when wearing headphones for simultaneous voice barge-in.
    pub echo_guard: bool,
    /// Use Gemini Live (`gemini-3.8-live`) as the primary real-time audiovisual
    /// conversational & computer-use engine, keeping `gemini-3.5-flash-lite`
    /// for visual grounding fallback and offline-Live fallback.
    pub live_primary: bool,
    pub planner_model: String,
    pub live_model: String,
    pub default_mode: Mode,
    pub private_scope: bool,
    pub target_app: String,
    pub auto_resume_on_idle: bool,
    pub autostart_on_login: bool,
    pub window_pos: Option<[f32; 2]>,
}

impl Default for SimmySettings {
    fn default() -> Self {
        Self {
            onboarding_complete: false,
            theme: ThemeMode::Dark,
            hotkey: "Ctrl+Shift+Space".into(),
            custom_instructions: String::new(),
            action_speed: ActionSpeed::Balanced,
            focus_policy: FocusPolicy::Automatic,
            overlays_enabled: true,
            overlay_ttl_s: 6.0,
            voice_enabled: true,
            echo_guard: true,
            live_primary: true,
            planner_model: PERMITTED_PLANNER_MODELS[0].into(),
            live_model: PERMITTED_LIVE_MODELS[0].into(),
            default_mode: Mode::Guide,
            private_scope: false,
            target_app: String::new(),
            auto_resume_on_idle: false,
            autostart_on_login: false,
            window_pos: None,
        }
    }
}

impl SimmySettings {
    /// Enforce Gemini-only model invariants and sane bounds on load/save.
    pub fn sanitize(&mut self) {
        if !PERMITTED_PLANNER_MODELS.contains(&self.planner_model.as_str()) {
            self.planner_model = PERMITTED_PLANNER_MODELS[0].into();
        }
        if !PERMITTED_LIVE_MODELS.contains(&self.live_model.as_str()) {
            self.live_model = PERMITTED_LIVE_MODELS[0].into();
        }
        if self.hotkey.trim().is_empty() {
            self.hotkey = "Ctrl+Shift+Space".into();
        }
        self.overlay_ttl_s = self.overlay_ttl_s.clamp(1.5, 30.0);
        if self.custom_instructions.chars().count() > 1500 {
            self.custom_instructions = self.custom_instructions.chars().take(1500).collect();
        }
    }

    pub fn planner_spec(&self) -> String {
        format!("gemini:{}", self.planner_model)
    }

    pub fn live_spec(&self) -> String {
        format!("gemini-live:{}", self.live_model)
    }

    pub fn stt_spec(&self) -> String {
        format!("gemini:{}", self.planner_model)
    }
}

pub fn settings_path() -> PathBuf {
    if let Some(appdata) = std::env::var_os("APPDATA") {
        PathBuf::from(appdata).join("Simmy").join("settings.json")
    } else if let Some(home) = std::env::var_os("HOME").or_else(|| std::env::var_os("USERPROFILE")) {
        PathBuf::from(home).join(".config").join("simmy").join("settings.json")
    } else {
        PathBuf::from("simmy-settings.json")
    }
}

pub fn load() -> SimmySettings {
    let path = settings_path();
    let Ok(raw) = std::fs::read_to_string(&path) else {
        return SimmySettings::default();
    };
    let clean = raw.trim_start_matches('\u{feff}');
    let mut cfg: SimmySettings = serde_json::from_str(clean).unwrap_or_default();
    cfg.sanitize();
    cfg
}

pub fn save(settings: &SimmySettings) -> Result<(), String> {
    let mut clean = settings.clone();
    clean.sanitize();
    let path = settings_path();
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("Could not create settings folder: {e}"))?;
    }
    let json = serde_json::to_string_pretty(&clean).map_err(|e| format!("serialize settings: {e}"))?;
    let tmp = path.with_extension("json.tmp");
    std::fs::write(&tmp, json).map_err(|e| format!("write settings: {e}"))?;
    if std::fs::rename(&tmp, &path).is_err() {
        std::fs::write(&path, std::fs::read(&tmp).unwrap_or_default())
            .map_err(|e| format!("save settings: {e}"))?;
        let _ = std::fs::remove_file(&tmp);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitize_locks_to_permitted_gemini_models() {
        let mut s = SimmySettings::default();
        s.planner_model = "openai:gpt-6".into();
        s.live_model = "qwen-omni".into();
        s.overlay_ttl_s = 999.0;
        s.sanitize();
        assert_eq!(s.planner_model, "gemini-3.5-flash-lite");
        assert_eq!(s.live_model, "gemini-3.8-live");
        assert_eq!(s.overlay_ttl_s, 30.0);
        assert_eq!(s.planner_spec(), "gemini:gemini-3.5-flash-lite");
        assert_eq!(s.live_spec(), "gemini-live:gemini-3.8-live");
        assert!(s.live_primary);
        assert!(s.echo_guard);
        assert_eq!(s.theme, ThemeMode::Dark);
        assert!(!s.autostart_on_login);
        assert_eq!(s.default_mode, Mode::Guide);
    }
}
