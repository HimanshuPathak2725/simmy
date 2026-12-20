//! Luxury monochrome macOS / Skydive-inspired UI kit for Simmy.
//!
//! Pure obsidian & alabaster palette (zero blue/cyan/teal AI-slop accents),
//! native Segoe UI Variable typography, custom anti-aliased vector icons,
//! macOS capsule toggles, segmented controls, and inset grouped cards.

#![cfg(windows)]

use std::f32::consts::PI;

use eframe::egui::{self, Color32, CornerRadius, FontData, FontDefinitions, FontFamily, FontId, Pos2, Rect, Response, Sense, Stroke, StrokeKind, TextStyle, Ui, vec2};

use crate::settings::ThemeMode;

/// 2026 Frosted Liquid-Glass Monochrome design tokens (Smoked Obsidian Dark & Frosted Porcelain Light).
#[derive(Clone, Copy)]
pub struct Palette {
    pub dark: bool,
    pub bg: Color32,
    pub elevated: Color32,
    pub surface: Color32,
    pub surface_hover: Color32,
    pub hairline: Color32,
    pub hairline_strong: Color32,
    pub specular_top: Color32,
    pub fg: Color32,
    pub fg_secondary: Color32,
    pub fg_muted: Color32,
    pub pill_bg: Color32,
    pub pill_fg: Color32,
    pub danger_bg: Color32,
    pub danger_fg: Color32,
}

impl Palette {
    pub fn for_theme(theme: ThemeMode) -> Self {
        match theme {
            ThemeMode::Dark => Self {
                dark: true,
                // Smoked translucent obsidian letting Windows 11 DWM Acrylic blur softly shine through
                bg: Color32::from_rgba_unmultiplied(14, 14, 17, 192),
                elevated: Color32::from_rgba_unmultiplied(255, 255, 255, 13),
                surface: Color32::from_rgba_unmultiplied(255, 255, 255, 21),
                surface_hover: Color32::from_rgba_unmultiplied(255, 255, 255, 36),
                hairline: Color32::from_rgba_unmultiplied(255, 255, 255, 26),
                hairline_strong: Color32::from_rgba_unmultiplied(255, 255, 255, 58),
                specular_top: Color32::from_rgba_unmultiplied(255, 255, 255, 48),
                fg: Color32::from_rgb(246, 246, 249),
                fg_secondary: Color32::from_rgb(174, 174, 182),
                fg_muted: Color32::from_rgb(120, 120, 130),
                pill_bg: Color32::from_rgb(248, 248, 250),
                pill_fg: Color32::from_rgb(11, 11, 13),
                danger_bg: Color32::from_rgb(206, 58, 58),
                danger_fg: Color32::WHITE,
            },
            ThemeMode::Light => Self {
                dark: false,
                // Frosted alabaster porcelain over Windows 11 DWM Acrylic blur
                bg: Color32::from_rgba_unmultiplied(248, 248, 251, 206),
                elevated: Color32::from_rgba_unmultiplied(16, 16, 22, 10),
                surface: Color32::from_rgba_unmultiplied(16, 16, 22, 17),
                surface_hover: Color32::from_rgba_unmultiplied(16, 16, 22, 30),
                hairline: Color32::from_rgba_unmultiplied(16, 16, 22, 22),
                hairline_strong: Color32::from_rgba_unmultiplied(16, 16, 22, 48),
                specular_top: Color32::from_rgba_unmultiplied(255, 255, 255, 215),
                fg: Color32::from_rgb(14, 14, 17),
                fg_secondary: Color32::from_rgb(76, 76, 86),
                fg_muted: Color32::from_rgb(126, 126, 138),
                pill_bg: Color32::from_rgb(16, 16, 19),
                pill_fg: Color32::WHITE,
                danger_bg: Color32::from_rgb(196, 48, 48),
                danger_fg: Color32::WHITE,
            },
        }
    }
}

pub fn semibold_family() -> FontFamily {
    FontFamily::Name("semibold".into())
}

pub fn semibold(size: f32) -> FontId {
    FontId::new(size, semibold_family())
}

/// Load Windows' native Segoe UI Variable / Segoe UI Semibold so typography
/// looks genuinely native macOS / Fluent luxury instead of generic egui fonts.
pub fn install_luxury_fonts(ctx: &egui::Context) {
    let mut fonts = FontDefinitions::default();
    let regular_paths = [
        r"C:\Windows\Fonts\SegUIVar.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
    ];
    let semibold_paths = [
        r"C:\Windows\Fonts\seguisb.ttf",
        r"C:\Windows\Fonts\SegUIVar.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
    ];

    if let Some(bytes) = regular_paths.iter().find_map(|p| std::fs::read(p).ok()) {
        fonts
            .font_data
            .insert("simmy_ui".into(), FontData::from_owned(bytes).into());
        fonts
            .families
            .entry(FontFamily::Proportional)
            .or_default()
            .insert(0, "simmy_ui".into());
    }
    if let Some(bytes) = semibold_paths.iter().find_map(|p| std::fs::read(p).ok()) {
        fonts
            .font_data
            .insert("simmy_sb".into(), FontData::from_owned(bytes).into());
        fonts
            .families
            .insert(semibold_family(), vec!["simmy_sb".into(), "simmy_ui".into()]);
    } else {
        let fallback = fonts
            .families
            .get(&FontFamily::Proportional)
            .cloned()
            .unwrap_or_default();
        fonts.families.insert(semibold_family(), fallback);
    }

    ctx.set_fonts(fonts);
}

/// Apply strict monochrome luxury visuals & Apple-like spacing rhythm.
pub fn apply_luxury_theme(ctx: &egui::Context, theme: ThemeMode) {
    let p = Palette::for_theme(theme);
    let mut v = if p.dark {
        egui::Visuals::dark()
    } else {
        egui::Visuals::light()
    };

    v.window_fill = p.bg;
    v.panel_fill = p.bg;
    v.extreme_bg_color = p.elevated;
    v.faint_bg_color = p.elevated;
    v.override_text_color = Some(p.fg);

    v.widgets.noninteractive.bg_fill = p.bg;
    v.widgets.noninteractive.weak_bg_fill = p.elevated;
    v.widgets.noninteractive.bg_stroke = Stroke::new(1.0_f32, p.hairline);
    v.widgets.noninteractive.fg_stroke = Stroke::new(1.0_f32, p.fg);
    v.widgets.noninteractive.corner_radius = CornerRadius::same(10);

    v.widgets.inactive.bg_fill = p.surface;
    v.widgets.inactive.weak_bg_fill = p.surface;
    v.widgets.inactive.bg_stroke = Stroke::new(1.0_f32, p.hairline);
    v.widgets.inactive.fg_stroke = Stroke::new(1.0_f32, p.fg);
    v.widgets.inactive.corner_radius = CornerRadius::same(10);

    v.widgets.hovered.bg_fill = p.surface_hover;
    v.widgets.hovered.weak_bg_fill = p.surface_hover;
    v.widgets.hovered.bg_stroke = Stroke::new(1.0_f32, p.hairline_strong);
    v.widgets.hovered.fg_stroke = Stroke::new(1.0_f32, p.fg);
    v.widgets.hovered.corner_radius = CornerRadius::same(10);

    v.widgets.active.bg_fill = p.pill_bg;
    v.widgets.active.weak_bg_fill = p.pill_bg;
    v.widgets.active.bg_stroke = Stroke::new(1.0_f32, p.pill_bg);
    v.widgets.active.fg_stroke = Stroke::new(1.0_f32, p.pill_fg);
    v.widgets.active.corner_radius = CornerRadius::same(10);

    v.selection.bg_fill = if p.dark {
        Color32::from_rgba_unmultiplied(245, 245, 247, 46)
    } else {
        Color32::from_rgba_unmultiplied(14, 14, 16, 36)
    };
    v.selection.stroke = Stroke::new(1.0_f32, p.fg);
    v.text_cursor.stroke = Stroke::new(1.5_f32, p.fg);
    v.window_corner_radius = CornerRadius::same(14);
    v.window_stroke = Stroke::new(1.0_f32, p.hairline);
    v.popup_shadow = egui::Shadow::NONE;
    v.window_shadow = egui::Shadow::NONE;
    ctx.set_visuals(v);

    let mut style = (*ctx.style()).clone();
    style.spacing.item_spacing = vec2(8.0, 8.0);
    style.spacing.button_padding = vec2(12.0, 6.0);
    style.spacing.combo_height = 220.0;
    style.text_styles.insert(TextStyle::Body, FontId::proportional(13.5));
    style.text_styles.insert(TextStyle::Button, FontId::proportional(13.0));
    style.text_styles.insert(TextStyle::Small, FontId::proportional(11.5));
    style.text_styles.insert(TextStyle::Heading, semibold(19.0));
    style.text_styles.insert(TextStyle::Monospace, FontId::monospace(12.0));
    ctx.set_style(style);
}

/// Embedded bespoke 64x64 monochrome squircle app icon for the Win32 window & Alt+Tab.
pub fn simmy_viewport_icon() -> egui::IconData {
    static RGBA: &[u8] = include_bytes!("../assets/simmy-icon-64.rgba");
    egui::IconData {
        rgba: RGBA.to_vec(),
        width: 64,
        height: 64,
    }
}

/// Expressive live emotional/operational states for Simmy Bot's minimalist face.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum BotMood {
    Idle,
    Listening,
    Thinking,
    Working,
    Happy,
    Approval,
    Paused,
    Error,
}

/// Paint the living monochrome Simmy Bot face (sleek matte obsidian squircle,
/// razor-thin top-lit silver inner rim, and luminous pure-white geometric eyes & mouth).
pub fn paint_simmy_bot(
    painter: &egui::Painter,
    rect: Rect,
    p: Palette,
    mood: BotMood,
    mic_level: f32,
    time: f64,
) {
    let r = rect.width().min(rect.height());
    let cr = (r * 0.30_f32).round().clamp(5.0_f32, 17.0_f32) as u8;

    // Subtle breathing monochrome outer halo when actively engaged
    if matches!(mood, BotMood::Listening | BotMood::Thinking | BotMood::Working) {
        let pulse = 0.5_f32 + 0.5_f32 * (time as f32 * 3.4_f32).sin();
        let voice_boost = if mood == BotMood::Listening {
            (mic_level * 3.5_f32).clamp(0.0_f32, 0.45_f32)
        } else {
            0.0_f32
        };
        let halo_alpha = (20.0_f32 + 38.0_f32 * (pulse + voice_boost).min(1.0_f32)) as u8;
        let halo = Color32::from_rgba_unmultiplied(p.fg.r(), p.fg.g(), p.fg.b(), halo_alpha);
        painter.rect_stroke(
            rect.expand(2.2_f32),
            CornerRadius::same(cr.saturating_add(2)),
            Stroke::new(1.25_f32, halo),
            StrokeKind::Outside,
        );
    }

    // Pure matte obsidian squircle body (#16161A Dark, #121215 Light)
    let badge_fill = if p.dark {
        Color32::from_rgb(22, 22, 26)
    } else {
        Color32::from_rgb(18, 18, 21)
    };
    let rim = Color32::from_rgba_unmultiplied(255, 255, 255, 51);
    painter.rect_filled(rect, CornerRadius::same(cr), badge_fill);
    painter.rect_stroke(
        rect,
        CornerRadius::same(cr),
        Stroke::new(1.0_f32, rim),
        StrokeKind::Inside,
    );

    // Subtle top-lit anodized specular glint along the upper rim
    let top_inset = (cr as f32).max(4.0_f32);
    if rect.width() > top_inset * 2.0_f32 + 2.0_f32 {
        painter.line_segment(
            [
                Pos2::new(rect.left() + top_inset, rect.top() + 1.0_f32),
                Pos2::new(rect.right() - top_inset, rect.top() + 1.0_f32),
            ],
            Stroke::new(0.8_f32, Color32::from_rgba_unmultiplied(255, 255, 255, 74)),
        );
    }

    // Minimalist luminous pure-white geometric eyes & micro-mouth
    let c = rect.center();
    let white = Color32::from_rgb(248, 248, 250);
    let soft_white = Color32::from_rgba_unmultiplied(248, 248, 250, 212);
    let eye_dx = r * 0.195_f32;
    let eye_y = c.y - r * 0.045_f32;
    let mouth_y = c.y + r * 0.215_f32;
    let line_w = (r * 0.052_f32).max(1.35_f32);
    let brow_w = (r * 0.044_f32).max(1.2_f32);
    let mouth_w = (r * 0.045_f32).max(1.25_f32);

    let draw_pill = |center: Pos2, w: f32, h: f32, col: Color32| {
        let er = Rect::from_center_size(center, vec2(w, h));
        let rad = (w.min(h) * 0.5_f32).ceil().clamp(1.0_f32, 16.0_f32) as u8;
        painter.rect_filled(er, CornerRadius::same(rad), col);
    };

    let draw_quad = |p0: Pos2, p1: Pos2, p2: Pos2, sw: f32, col: Color32| {
        let steps = 12usize;
        let pts: Vec<Pos2> = (0..=steps)
            .map(|i| {
                let t = i as f32 / steps as f32;
                let u = 1.0_f32 - t;
                Pos2::new(
                    u * u * p0.x + 2.0_f32 * u * t * p1.x + t * t * p2.x,
                    u * u * p0.y + 2.0_f32 * u * t * p1.y + t * t * p2.y,
                )
            })
            .collect();
        painter.add(egui::Shape::line(pts, Stroke::new(sw, col)));
    };

    match mood {
        BotMood::Idle => {
            // Natural smooth blink every ~4.2 seconds (closing cleanly for ~140 ms)
            let cycle = time.rem_euclid(4.2);
            let open = if cycle > 4.01 && cycle < 4.16 {
                let phase = ((cycle - 4.01) / 0.15) as f32;
                (1.0_f32 - (phase * PI).sin()).max(0.14_f32)
            } else {
                1.0_f32
            };
            let ew = r * 0.135_f32;
            let eh = (r * 0.255_f32 * open).max(1.4_f32);
            draw_pill(Pos2::new(c.x - eye_dx, eye_y), ew, eh, white);
            draw_pill(Pos2::new(c.x + eye_dx, eye_y), ew, eh, white);

            // Whisper-subtle gentle curved smile
            let mw = r * 0.12_f32;
            draw_quad(
                Pos2::new(c.x - mw, mouth_y - r * 0.012_f32),
                Pos2::new(c.x, mouth_y + r * 0.058_f32),
                Pos2::new(c.x + mw, mouth_y - r * 0.012_f32),
                mouth_w,
                soft_white,
            );
        }
        BotMood::Listening => {
            // Bright wide attentive pill eyes
            let amp = (mic_level * 5.2_f32).clamp(0.0_f32, 1.0_f32);
            let ew = r * 0.155_f32;
            let eh = r * (0.28_f32 + 0.04_f32 * amp);
            let ey = eye_y - r * 0.015_f32;
            draw_pill(Pos2::new(c.x - eye_dx, ey), ew, eh, white);
            draw_pill(Pos2::new(c.x + eye_dx, ey), ew, eh, white);

            // Live voice-reactive monochrome micro-mouth capsule responding to mic_level
            let mod_wave = 0.84_f32 + 0.16_f32 * (time as f32 * 10.5_f32).sin().abs();
            let lvl = (amp * mod_wave).clamp(0.0_f32, 1.0_f32);
            let mw = r * (0.14_f32 + 0.12_f32 * lvl);
            let mh = (r * (0.055_f32 + 0.13_f32 * lvl)).max(1.8_f32);
            draw_pill(Pos2::new(c.x, mouth_y + r * 0.01_f32), mw, mh, white);
        }
        BotMood::Thinking => {
            // Eyes gently glancing left/right and slightly upward
            let t = time as f32;
            let gx = (t * 2.2_f32).sin() * r * 0.075_f32;
            let gy = -r * 0.045_f32 - (t * 1.1_f32).cos().abs() * r * 0.025_f32;
            let ew = r * 0.135_f32;
            let eh = r * 0.225_f32;
            draw_pill(Pos2::new(c.x - eye_dx + gx, eye_y + gy), ew, eh, white);
            draw_pill(Pos2::new(c.x + eye_dx + gx, eye_y + gy), ew, eh, white);

            // Subtle 3-dot thoughtful micro-mouth
            let dot_r = (r * 0.028_f32).max(1.0_f32);
            let dot_gap = r * 0.095_f32;
            for idx in 0..3 {
                let x = c.x + (idx as f32 - 1.0_f32) * dot_gap;
                let wave = 0.45_f32 + 0.55_f32 * ((t * 4.5_f32 - idx as f32 * 0.9_f32).sin() * 0.5_f32 + 0.5_f32);
                let col = Color32::from_rgba_unmultiplied(248, 248, 250, (240.0_f32 * wave) as u8);
                painter.circle_filled(Pos2::new(x, mouth_y + r * 0.01_f32), dot_r, col);
            }
        }
        BotMood::Working => {
            // Focused slightly narrowed eyes with subtle confident inward-angled brows
            let ew = r * 0.145_f32;
            let eh = r * 0.195_f32;
            let ey = eye_y + r * 0.018_f32;
            draw_pill(Pos2::new(c.x - eye_dx, ey), ew, eh, white);
            draw_pill(Pos2::new(c.x + eye_dx, ey), ew, eh, white);

            let brow_y_out = ey - r * 0.185_f32;
            let brow_y_in = ey - r * 0.14_f32;
            let brow_half = r * 0.095_f32;
            let brow_stroke = Stroke::new(brow_w, soft_white);
            painter.line_segment(
                [
                    Pos2::new(c.x - eye_dx - brow_half, brow_y_out),
                    Pos2::new(c.x - eye_dx + brow_half, brow_y_in),
                ],
                brow_stroke,
            );
            painter.line_segment(
                [
                    Pos2::new(c.x + eye_dx - brow_half, brow_y_in),
                    Pos2::new(c.x + eye_dx + brow_half, brow_y_out),
                ],
                brow_stroke,
            );

            // Composed focused micro-mouth
            let mw = r * 0.10_f32;
            painter.line_segment(
                [
                    Pos2::new(c.x - mw, mouth_y + r * 0.015_f32),
                    Pos2::new(c.x + mw, mouth_y + r * 0.015_f32),
                ],
                Stroke::new(mouth_w, soft_white),
            );
        }
        BotMood::Happy => {
            // Minimalist upward-curved ^ ^ smiling eye arcs
            let arc_w = r * 0.105_f32;
            let arc_h = r * 0.135_f32;
            let ey = eye_y + r * 0.035_f32;
            for sign in [-1.0_f32, 1.0_f32] {
                let ex = c.x + sign * eye_dx;
                draw_quad(
                    Pos2::new(ex - arc_w, ey + r * 0.02_f32),
                    Pos2::new(ex, ey - arc_h),
                    Pos2::new(ex + arc_w, ey + r * 0.02_f32),
                    line_w,
                    white,
                );
            }

            // Happy curved grin
            let mw = r * 0.155_f32;
            draw_quad(
                Pos2::new(c.x - mw, mouth_y - r * 0.025_f32),
                Pos2::new(c.x, mouth_y + r * 0.095_f32),
                Pos2::new(c.x + mw, mouth_y - r * 0.025_f32),
                mouth_w,
                white,
            );
        }
        BotMood::Approval => {
            // Attentive round eyes with one subtly raised inquisitive brow
            let er = (r * 0.085_f32).max(2.3_f32);
            let ey = eye_y + r * 0.02_f32;
            painter.circle_filled(Pos2::new(c.x - eye_dx, ey), er, white);
            painter.circle_filled(Pos2::new(c.x + eye_dx, ey), er, white);

            let bx = c.x + eye_dx;
            let bw = r * 0.095_f32;
            draw_quad(
                Pos2::new(bx - bw, ey - r * 0.145_f32),
                Pos2::new(bx, ey - r * 0.215_f32),
                Pos2::new(bx + bw, ey - r * 0.155_f32),
                brow_w,
                soft_white,
            );

            let mw = r * 0.085_f32;
            painter.line_segment(
                [
                    Pos2::new(c.x - mw, mouth_y + r * 0.015_f32),
                    Pos2::new(c.x + mw, mouth_y + r * 0.005_f32),
                ],
                Stroke::new(mouth_w, soft_white),
            );
        }
        BotMood::Paused => {
            // Relaxed closed - - resting horizontal eye lines
            let hw = r * 0.105_f32;
            let eye_stroke = Stroke::new(line_w, soft_white);
            for sign in [-1.0_f32, 1.0_f32] {
                let ex = c.x + sign * eye_dx;
                painter.line_segment(
                    [
                        Pos2::new(ex - hw, eye_y + r * 0.02_f32),
                        Pos2::new(ex + hw, eye_y + r * 0.02_f32),
                    ],
                    eye_stroke,
                );
            }
            let mw = r * 0.075_f32;
            painter.line_segment(
                [
                    Pos2::new(c.x - mw, mouth_y + r * 0.015_f32),
                    Pos2::new(c.x + mw, mouth_y + r * 0.015_f32),
                ],
                Stroke::new(mouth_w, Color32::from_rgba_unmultiplied(248, 248, 250, 145)),
            );
        }
        BotMood::Error => {
            // Soft sympathetic slightly slanted brows + small neutral 'o' mouth
            let ew = r * 0.125_f32;
            let eh = r * 0.19_f32;
            let ey = eye_y + r * 0.03_f32;
            draw_pill(Pos2::new(c.x - eye_dx, ey), ew, eh, soft_white);
            draw_pill(Pos2::new(c.x + eye_dx, ey), ew, eh, soft_white);

            let brow_y_in = ey - r * 0.195_f32;
            let brow_y_out = ey - r * 0.14_f32;
            let brow_half = r * 0.095_f32;
            let brow_stroke = Stroke::new(brow_w, soft_white);
            painter.line_segment(
                [
                    Pos2::new(c.x - eye_dx - brow_half, brow_y_out),
                    Pos2::new(c.x - eye_dx + brow_half, brow_y_in),
                ],
                brow_stroke,
            );
            painter.line_segment(
                [
                    Pos2::new(c.x + eye_dx - brow_half, brow_y_in),
                    Pos2::new(c.x + eye_dx + brow_half, brow_y_out),
                ],
                brow_stroke,
            );

            let mr = (r * 0.055_f32).max(1.8_f32);
            painter.circle_stroke(
                Pos2::new(c.x, mouth_y + r * 0.02_f32),
                mr,
                Stroke::new(mouth_w, soft_white),
            );
        }
    }
}

/// Crisp SF-Symbols-style capsule microphone vector icon.
pub fn paint_mic_icon(painter: &egui::Painter, center: Pos2, size: f32, color: Color32) {
    let s = size * 0.5;
    let stroke = Stroke::new(1.5_f32, color);

    // Capsule body
    let cap_w = s * 0.62;
    let cap_h = s * 1.05;
    let cap = Rect::from_center_size(Pos2::new(center.x, center.y - s * 0.22), vec2(cap_w, cap_h));
    painter.rect_stroke(cap, CornerRadius::same((cap_w * 0.5).round() as u8), stroke, StrokeKind::Middle);

    // Lower U-cradle arc
    let cradle_r = s * 0.58;
    let cradle_c = Pos2::new(center.x, center.y - s * 0.14);
    let pts: Vec<Pos2> = (0..=14)
        .map(|i| {
            let a = 0.08 * PI + 0.84 * PI * (i as f32 / 14.0);
            Pos2::new(cradle_c.x + cradle_r * a.cos(), cradle_c.y + cradle_r * a.sin())
        })
        .collect();
    painter.add(egui::Shape::line(pts, stroke));

    // Stem + base
    let stem_top = cradle_c.y + cradle_r;
    let stem_bot = center.y + s * 0.78;
    painter.line_segment([Pos2::new(center.x, stem_top), Pos2::new(center.x, stem_bot)], stroke);
    painter.line_segment(
        [
            Pos2::new(center.x - s * 0.36, stem_bot),
            Pos2::new(center.x + s * 0.36, stem_bot),
        ],
        stroke,
    );
}

/// Smooth 5-bar fluid sinusoidal monochrome voice equalizer (2026 Skydive / Apple style).
pub fn paint_waveform(painter: &egui::Painter, rect: Rect, color: Color32, level: f32, time: f64) {
    let bars = 5usize;
    let bar_w = 2.2_f32;
    let gap = 2.2_f32;
    let total_w = bars as f32 * bar_w + (bars - 1) as f32 * gap;
    let x0 = rect.center().x - total_w * 0.5;
    let cy = rect.center().y;
    let max_h = rect.height() * 0.90;
    let amp = (level * 5.2).clamp(0.22, 1.0);
    let t = time as f32;

    for i in 0..bars {
        // Center bars rise taller for an organic voice-capsule silhouette
        let center_bias = 1.0 - ((i as f32 - 2.0).abs() * 0.16);
        let phase = t * 7.0 + i as f32 * 0.95;
        let wave = 0.32 + 0.68 * phase.sin().abs();
        let h = (max_h * center_bias * (0.22 + 0.78 * amp * wave)).clamp(3.0, max_h);
        let x = x0 + i as f32 * (bar_w + gap);
        let r = Rect::from_center_size(Pos2::new(x + bar_w * 0.5, cy), vec2(bar_w, h));
        painter.rect_filled(r, CornerRadius::same(2), color);
    }
}

/// Paint subtle 2026 Liquid-Glass top-edge specular sheen & active monochrome shimmer sweep.
pub fn paint_glass_sheen(painter: &egui::Painter, rect: Rect, p: Palette, active: bool, time: f64) {
    let y = rect.top() + 0.75;
    let x0 = rect.left() + 14.0;
    let x1 = rect.right() - 14.0;
    if x1 <= x0 {
        return;
    }
    painter.line_segment([Pos2::new(x0, y), Pos2::new(x1, y)], Stroke::new(1.0_f32, p.specular_top));

    if active {
        // Smooth monochrome silver highlight gliding across the glass top rim while working/listening
        let span = x1 - x0;
        let t = (time as f32 * 0.55).fract();
        let cx = x0 + span * t;
        let half = (span * 0.16).clamp(32.0, 96.0);
        let seg_a = (cx - half).max(x0);
        let seg_b = (cx + half).min(x1);
        if seg_b > seg_a {
            let glow = Color32::from_rgba_unmultiplied(p.fg.r(), p.fg.g(), p.fg.b(), if p.dark { 155 } else { 110 });
            painter.line_segment([Pos2::new(seg_a, y), Pos2::new(seg_b, y)], Stroke::new(1.6_f32, glow));
        }
    }
}

/// Sleek modern monochrome keyboard shortcut cap badge (e.g. `/`, `↵`, `Esc`).
pub fn paint_keycap(painter: &egui::Painter, right_x: f32, center_y: f32, label: &str, p: Palette) -> f32 {
    let char_count = label.chars().count().max(1) as f32;
    let w = (char_count * 7.0 + 10.0).max(20.0);
    let h = 18.0_f32;
    let rect = Rect::from_min_size(Pos2::new(right_x - w, center_y - h * 0.5), vec2(w, h));
    painter.rect_filled(rect, CornerRadius::same(5), p.surface);
    painter.rect_stroke(rect, CornerRadius::same(5), Stroke::new(1.0_f32, p.hairline), StrokeKind::Inside);
    painter.text(
        rect.center(),
        egui::Align2::CENTER_CENTER,
        label,
        semibold(10.5),
        p.fg_muted,
    );
    w
}

/// Clean rounded Stop square icon.
pub fn paint_stop_icon(painter: &egui::Painter, center: Pos2, size: f32, color: Color32) {
    let r = Rect::from_center_size(center, vec2(size * 0.62, size * 0.62));
    painter.rect_filled(r, CornerRadius::same(2), color);
}

/// Minimal rounded speech bubble outline icon (Conversation drawer).
pub fn paint_chat_icon(painter: &egui::Painter, center: Pos2, size: f32, color: Color32) {
    let stroke = Stroke::new(1.4_f32, color);
    let r = Rect::from_center_size(Pos2::new(center.x, center.y - 0.5), vec2(size * 0.86, size * 0.66));
    painter.rect_stroke(r, CornerRadius::same(3), stroke, StrokeKind::Middle);
    // Subtle inner two text lines
    let l1_y = r.center().y - 1.6;
    let l2_y = r.center().y + 1.6;
    painter.line_segment(
        [Pos2::new(r.left() + 3.0, l1_y), Pos2::new(r.right() - 3.0, l1_y)],
        Stroke::new(1.1_f32, color),
    );
    painter.line_segment(
        [Pos2::new(r.left() + 3.0, l2_y), Pos2::new(r.right() - 5.2, l2_y)],
        Stroke::new(1.1_f32, color),
    );
}

/// Sleek macOS sliders icon (Settings — cleaner than Unicode gear!).
pub fn paint_sliders_icon(painter: &egui::Painter, center: Pos2, size: f32, color: Color32) {
    let half = size * 0.44;
    let stroke = Stroke::new(1.35_f32, color);
    let y1 = center.y - size * 0.22;
    let y2 = center.y + size * 0.22;
    let k1 = center.x - half * 0.25;
    let k2 = center.x + half * 0.30;
    let kr = 2.1_f32;

    painter.line_segment([Pos2::new(center.x - half, y1), Pos2::new(k1 - kr, y1)], stroke);
    painter.line_segment([Pos2::new(k1 + kr, y1), Pos2::new(center.x + half, y1)], stroke);
    painter.circle_stroke(Pos2::new(k1, y1), kr, stroke);

    painter.line_segment([Pos2::new(center.x - half, y2), Pos2::new(k2 - kr, y2)], stroke);
    painter.line_segment([Pos2::new(k2 + kr, y2), Pos2::new(center.x + half, y2)], stroke);
    painter.circle_stroke(Pos2::new(k2, y2), kr, stroke);
}

/// Razor-thin horizontal dash (Hide to tray).
pub fn paint_minus_icon(painter: &egui::Painter, center: Pos2, size: f32, color: Color32) {
    let half = size * 0.36;
    painter.line_segment(
        [Pos2::new(center.x - half, center.y), Pos2::new(center.x + half, center.y)],
        Stroke::new(1.4_f32, color),
    );
}

/// Razor-thin diagonal close cross (Quit cleanly).
pub fn paint_close_icon(painter: &egui::Painter, center: Pos2, size: f32, color: Color32) {
    let half = size * 0.30;
    let s = Stroke::new(1.4_f32, color);
    painter.line_segment(
        [Pos2::new(center.x - half, center.y - half), Pos2::new(center.x + half, center.y + half)],
        s,
    );
    painter.line_segment(
        [Pos2::new(center.x + half, center.y - half), Pos2::new(center.x - half, center.y + half)],
        s,
    );
}

/// Quiet circular hover-glow vector icon button (2026 Liquid-Glass toolbar feel).
pub fn icon_button(
    ui: &mut Ui,
    size: f32,
    p: Palette,
    active: bool,
    tooltip: &str,
    paint: impl FnOnce(&egui::Painter, Pos2, f32, Color32),
) -> Response {
    let (rect, resp) = ui.allocate_exact_size(vec2(size, size), Sense::click());
    if ui.is_rect_visible(rect) {
        let hover_t = ui.ctx().animate_bool_responsive(resp.id, resp.hovered() || active);
        if hover_t > 0.01 {
            let base = if active { p.surface_hover } else { p.surface };
            let alpha = (base.a() as f32 * hover_t).round() as u8;
            let fill = Color32::from_rgba_unmultiplied(base.r(), base.g(), base.b(), alpha);
            let cr = (size * 0.5).round() as u8;
            ui.painter().rect_filled(rect, CornerRadius::same(cr), fill);
        }
        let fg = if active || resp.hovered() { p.fg } else { p.fg_muted };
        paint(ui.painter(), rect.center(), size * 0.50, fg);
    }
    resp.on_hover_text(tooltip)
}

/// Authentic macOS / iOS capsule pill toggle switch (zero clunky square checkboxes!).
pub fn mac_toggle(ui: &mut Ui, on: &mut bool, p: Palette) -> Response {
    let desired = vec2(36.0, 20.0);
    let (rect, mut resp) = ui.allocate_exact_size(desired, Sense::click());
    if resp.clicked() {
        *on = !*on;
        resp.mark_changed();
    }
    if ui.is_rect_visible(rect) {
        let how_on = ui.ctx().animate_bool_responsive(resp.id, *on);
        let track_fill = if *on {
            p.pill_bg
        } else if resp.hovered() {
            p.surface_hover
        } else {
            p.surface
        };
        let track_stroke = if *on {
            Stroke::NONE
        } else {
            Stroke::new(1.0_f32, p.hairline_strong)
        };
        ui.painter().rect_filled(rect, CornerRadius::same(10), track_fill);
        if track_stroke != Stroke::NONE {
            ui.painter()
                .rect_stroke(rect, CornerRadius::same(10), track_stroke, StrokeKind::Inside);
        }
        let r = rect.height() * 0.38;
        let cx = egui::lerp((rect.left() + r + 2.5)..=(rect.right() - r - 2.5), how_on);
        let thumb_color = if *on { p.pill_fg } else { p.fg };
        ui.painter().circle_filled(Pos2::new(cx, rect.center().y), r, thumb_color);
    }
    resp
}

/// Authentic macOS segmented pill control (for Settings tabs & Dark/Light selector).
pub fn mac_segmented<T: Copy + PartialEq>(ui: &mut Ui, current: &mut T, items: &[(T, &str)], p: Palette) -> bool {
    let mut changed = false;
    egui::Frame::new()
        .fill(p.elevated)
        .stroke(Stroke::new(1.0_f32, p.hairline))
        .corner_radius(CornerRadius::same(9))
        .inner_margin(egui::Margin::same(3))
        .show(ui, |ui| {
            ui.spacing_mut().item_spacing.x = 2.0;
            ui.horizontal(|ui| {
                for &(val, label) in items {
                    let selected = *current == val;
                    let text_color = if selected { p.pill_fg } else { p.fg_secondary };
                    let fill = if selected { p.pill_bg } else { Color32::TRANSPARENT };
                    let btn = egui::Button::new(
                        egui::RichText::new(label)
                            .font(if selected {
                                semibold(12.5)
                            } else {
                                FontId::proportional(12.5)
                            })
                            .color(text_color),
                    )
                    .fill(fill)
                    .stroke(Stroke::NONE)
                    .corner_radius(CornerRadius::same(7));
                    if ui.add(btn).clicked() && !selected {
                        *current = val;
                        changed = true;
                    }
                }
            });
        });
    changed
}

/// Primary pure-monochrome capsule button (pure white in Dark mode, pure obsidian in Light mode).
pub fn primary_pill_button(ui: &mut Ui, label: &str, p: Palette, enabled: bool) -> Response {
    let btn = egui::Button::new(
        egui::RichText::new(label)
            .font(semibold(13.0))
            .color(if enabled { p.pill_fg } else { p.fg_muted }),
    )
    .fill(if enabled { p.pill_bg } else { p.surface })
    .stroke(Stroke::NONE)
    .corner_radius(CornerRadius::same(16));
    ui.add_enabled(enabled, btn)
}

/// Secondary subtle monochrome capsule button.
pub fn ghost_pill_button(ui: &mut Ui, label: &str, p: Palette) -> Response {
    let btn = egui::Button::new(egui::RichText::new(label).font(FontId::proportional(13.0)).color(p.fg))
        .fill(p.surface)
        .stroke(Stroke::new(1.0_f32, p.hairline))
        .corner_radius(CornerRadius::same(16));
    ui.add(btn)
}

/// macOS System Settings style inset grouped card container.
pub fn inset_card(ui: &mut Ui, p: Palette, add_contents: impl FnOnce(&mut Ui)) {
    egui::Frame::new()
        .fill(p.elevated)
        .stroke(Stroke::new(1.0_f32, p.hairline))
        .corner_radius(CornerRadius::same(12))
        .inner_margin(egui::Margin::symmetric(14, 10))
        .show(ui, |ui| {
            ui.set_width(ui.available_width());
            add_contents(ui);
        });
}

/// Subtle 1px horizontal hairline divider inside inset cards.
pub fn hairline(ui: &mut Ui, p: Palette) {
    let (rect, _) = ui.allocate_exact_size(vec2(ui.available_width(), 9.0), Sense::hover());
    if ui.is_rect_visible(rect) {
        let y = rect.center().y;
        ui.painter()
            .line_segment([Pos2::new(rect.left(), y), Pos2::new(rect.right(), y)], Stroke::new(1.0_f32, p.hairline));
    }
}

/// macOS System Settings row: title + optional muted subtitle on left, right-aligned control on right.
pub fn setting_row(ui: &mut Ui, title: &str, subtitle: Option<&str>, p: Palette, right: impl FnOnce(&mut Ui)) {
    ui.horizontal(|ui| {
        ui.vertical(|ui| {
            ui.spacing_mut().item_spacing.y = 1.5;
            ui.label(egui::RichText::new(title).font(semibold(13.0)).color(p.fg));
            if let Some(sub) = subtitle {
                ui.label(egui::RichText::new(sub).font(FontId::proportional(11.5)).color(p.fg_muted));
            }
        });
        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), right);
    });
}

/// Crisp pulsing pure-monochrome activity dot for live action status.
pub fn paint_pulsing_dot(painter: &egui::Painter, center: Pos2, p: Palette, time: f64) {
    let pulse = 0.5 + 0.5 * (time as f32 * 4.5).sin();
    let halo_r = 4.2_f32 + 1.8_f32 * pulse;
    let halo_alpha = (24.0 + 48.0 * pulse) as u8;
    let halo = Color32::from_rgba_unmultiplied(p.fg.r(), p.fg.g(), p.fg.b(), halo_alpha);
    painter.circle_filled(center, halo_r, halo);
    painter.circle_filled(center, 2.8_f32, p.fg);
}

/// Live monochrome 1-line action status indicator (pulsing dot + concise status text).
pub fn action_status_pill(ui: &mut Ui, status: &str, p: Palette, time: f64) {
    ui.horizontal(|ui| {
        ui.spacing_mut().item_spacing.x = 7.0;
        let (dot_rect, _) = ui.allocate_exact_size(vec2(12.0, 16.0), Sense::hover());
        if ui.is_rect_visible(dot_rect) {
            paint_pulsing_dot(ui.painter(), dot_rect.center(), p, time);
        }
        let snippet: String = status.chars().take(74).collect();
        ui.label(
            egui::RichText::new(snippet)
                .font(FontId::proportional(12.0))
                .color(p.fg_secondary),
        );
    });
}

/// Monochrome capsule countdown pill shown when Google Gemini Free Tier hits HTTP 429.
pub fn cooldown_pill(ui: &mut Ui, remaining_s: u64, reason: &str, p: Palette) {
    let frame_resp = egui::Frame::new()
        .fill(p.surface)
        .stroke(Stroke::new(1.0_f32, p.hairline_strong))
        .corner_radius(CornerRadius::same(10))
        .inner_margin(egui::Margin::symmetric(9, 2))
        .show(ui, |ui| {
            ui.horizontal(|ui| {
                ui.spacing_mut().item_spacing.x = 5.0;
                let (dot_rect, _) = ui.allocate_exact_size(vec2(8.0, 14.0), Sense::hover());
                if ui.is_rect_visible(dot_rect) {
                    ui.painter()
                        .circle_stroke(dot_rect.center(), 3.0_f32, Stroke::new(1.2_f32, p.fg_secondary));
                }
                ui.label(
                    egui::RichText::new(format!("Free Tier cooldown · {remaining_s}s"))
                        .font(semibold(11.5))
                        .color(p.fg),
                );
                ui.label(
                    egui::RichText::new("— retrying shortly")
                        .font(FontId::proportional(11.5))
                        .color(p.fg_muted),
                );
            });
        });
    if !reason.is_empty() {
        let _ = frame_resp.response.on_hover_text(reason);
    }
}

/// Modern 2026 chat bubble: user right-aligned crisp monochrome pill, Simmy left-aligned with avatar + glass card.
pub fn chat_bubble(ui: &mut Ui, is_user: bool, text: &str, p: Palette, time: f64) {
    let max_w = (ui.available_width() * 0.78).max(160.0);
    if is_user {
        ui.with_layout(egui::Layout::right_to_left(egui::Align::TOP), |ui| {
            egui::Frame::new()
                .fill(p.pill_bg)
                .corner_radius(CornerRadius::same(14))
                .inner_margin(egui::Margin::symmetric(13, 8))
                .show(ui, |ui| {
                    ui.set_max_width(max_w);
                    ui.label(
                        egui::RichText::new(text)
                            .font(FontId::proportional(13.0))
                            .color(p.pill_fg),
                    );
                });
        });
    } else {
        ui.horizontal_top(|ui| {
            ui.spacing_mut().item_spacing.x = 8.0;
            let (av_rect, _) = ui.allocate_exact_size(vec2(22.0, 22.0), Sense::hover());
            paint_simmy_bot(ui.painter(), av_rect, p, BotMood::Idle, 0.0, time);
            egui::Frame::new()
                .fill(p.elevated)
                .stroke(Stroke::new(1.0_f32, p.hairline))
                .corner_radius(CornerRadius::same(14))
                .inner_margin(egui::Margin::symmetric(12, 8))
                .show(ui, |ui| {
                    ui.set_max_width(max_w);
                    ui.label(
                        egui::RichText::new(text)
                            .font(FontId::proportional(13.0))
                            .color(p.fg),
                    );
                });
        });
    }
}

/// Raycast / Spotlight-style frosted glass command row for the `/` Command Palette.
pub fn palette_command_row(
    ui: &mut Ui,
    command: &str,
    description: &str,
    selected: bool,
    p: Palette,
) -> Response {
    let width = ui.available_width();
    let (rect, resp) = ui.allocate_exact_size(vec2(width, 26.0), Sense::click());
    if ui.is_rect_visible(rect) {
        if selected {
            ui.painter().rect_filled(rect, CornerRadius::same(9), p.surface_hover);
            ui.painter().rect_stroke(
                rect,
                CornerRadius::same(9),
                Stroke::new(1.0_f32, p.hairline_strong),
                StrokeKind::Inside,
            );
            let bar = Rect::from_center_size(Pos2::new(rect.left() + 5.0, rect.center().y), vec2(2.4, 12.0));
            ui.painter().rect_filled(bar, CornerRadius::same(1), p.fg);
        } else if resp.hovered() {
            ui.painter().rect_filled(rect, CornerRadius::same(9), p.elevated);
        }

        let cmd_color = if selected || resp.hovered() {
            p.fg
        } else {
            p.fg_secondary
        };
        let desc_color = if selected { p.fg_secondary } else { p.fg_muted };

        ui.painter().text(
            Pos2::new(rect.left() + 14.0, rect.center().y),
            egui::Align2::LEFT_CENTER,
            command,
            semibold(12.5),
            cmd_color,
        );

        let desc_right = if selected {
            let cap_w = paint_keycap(ui.painter(), rect.right() - 8.0, rect.center().y, "Enter", p);
            rect.right() - cap_w - 16.0
        } else {
            rect.right() - 10.0
        };
        ui.painter().text(
            Pos2::new(desc_right, rect.center().y),
            egui::Align2::RIGHT_CENTER,
            description,
            FontId::proportional(11.8),
            desc_color,
        );
    }
    resp
}
