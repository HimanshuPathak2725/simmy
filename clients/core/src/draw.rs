//! Drawing & desktop annotation parser (Protocol v1 `x-draw` + `ink.draw`).
//!
//! Converts model draw lines (`box`, `highlight`, `circle`, `ellipse`, `line`,
//! `arrow`, `stroke`, `step`, `label`, `card`, `text`, `pen`, `marker`,
//! `point`, `answer`, `erase`, `clear`) and `ink.draw` events into
//! global-coordinate [`OverlayOp`] operations for the OS transparent overlay.
//! Pure and OS-neutral so every shape, color, option and coordinate transform
//! is tested on any OS.

use crate::plan::Mapping;
use crate::protocol::{AxElement, InkDraw};

/// A resolved desktop overlay primitive in global physical screen pixels.
#[derive(Debug, Clone, PartialEq)]
pub enum OverlayShape {
    Box { rect: [f64; 4] },
    Circle { cx: f64, cy: f64, r: f64 },
    Ellipse { rect: [f64; 4] },
    Line { x1: f64, y1: f64, x2: f64, y2: f64 },
    Arrow { x1: f64, y1: f64, x2: f64, y2: f64, straight: bool },
    Stroke { points: Vec<(f64, f64)>, highlighter: bool },
    Step { number: u32, x: f64, y: f64 },
    Label { x: f64, y: f64, text: String },
    Card { x: f64, y: f64, text: String },
    Answer { x: Option<f64>, y: Option<f64>, text: String },
    Point { x: f64, y: f64 },
}

#[derive(Debug, Clone, PartialEq)]
pub struct OverlayItem {
    pub id: Option<String>,
    pub shape: OverlayShape,
    /// RGBA color (0..=255).
    pub color: [u8; 4],
    pub width: f32,
    pub label: Option<String>,
    pub keep: bool,
    pub ttl_ms: u64,
}

#[derive(Debug, Clone, PartialEq)]
pub enum OverlayOp {
    Add(OverlayItem),
    EraseId(String),
    EraseRect([f64; 4]),
    Clear,
}

pub const DEFAULT_TTL_MS: u64 = 6_000;
pub const DEFAULT_COLOR: [u8; 4] = [255, 138, 0, 235]; // vivid warm orange

/// Verbs handled as overlay drawings (never post OS input).
pub fn is_draw_verb(word: &str) -> bool {
    matches!(
        word,
        "box"
            | "highlight"
            | "rect"
            | "rectangle"
            | "circle"
            | "ellipse"
            | "oval"
            | "line"
            | "arrow"
            | "stroke"
            | "polyline"
            | "step"
            | "badge"
            | "label"
            | "card"
            | "callout"
            | "text"
            | "pen"
            | "marker"
            | "highlighter"
            | "point"
            | "answer"
            | "erase"
            | "eraser"
            | "clear"
    )
}

fn canonical_verb(word: &str) -> &str {
    match word {
        "rect" | "rectangle" | "highlight" => "box",
        "oval" => "ellipse",
        "polyline" => "stroke",
        "highlighter" => "marker",
        "badge" => "step",
        "eraser" => "erase",
        "callout" => "card",
        other => other,
    }
}

pub fn parse_color(spec: &str) -> Option<[u8; 4]> {
    let s = spec.trim().to_ascii_lowercase();
    if let Some(hex) = s.strip_prefix('#') {
        if hex.len() == 6 {
            let r = u8::from_str_radix(&hex[0..2], 16).ok()?;
            let g = u8::from_str_radix(&hex[2..4], 16).ok()?;
            let b = u8::from_str_radix(&hex[4..6], 16).ok()?;
            return Some([r, g, b, 235]);
        }
        if hex.len() == 8 {
            let r = u8::from_str_radix(&hex[0..2], 16).ok()?;
            let g = u8::from_str_radix(&hex[2..4], 16).ok()?;
            let b = u8::from_str_radix(&hex[4..6], 16).ok()?;
            let a = u8::from_str_radix(&hex[6..8], 16).ok()?.max(0x40);
            return Some([r, g, b, a]);
        }
        return None;
    }
    Some(match s.as_str() {
        "red" => [235, 68, 68, 235],
        "orange" => [255, 138, 0, 235],
        "yellow" => [250, 204, 21, 235],
        "green" => [34, 197, 94, 235],
        "mint" => [45, 212, 191, 235],
        "teal" => [20, 184, 166, 235],
        "cyan" => [6, 182, 212, 235],
        "blue" => [59, 130, 246, 235],
        "indigo" => [99, 102, 241, 235],
        "purple" => [168, 85, 247, 235],
        "pink" => [236, 72, 153, 235],
        "brown" => [161, 98, 7, 235],
        "gray" | "grey" => [148, 163, 184, 235],
        "white" => [248, 250, 252, 240],
        "black" => [15, 23, 42, 235],
        _ => return None,
    })
}

#[derive(Debug, Clone)]
enum Tok {
    Quoted(String),
    Word(String),
}

fn tokenize(rest: &str) -> Result<Vec<Tok>, String> {
    let mut out = Vec::new();
    let mut chars = rest.chars().peekable();
    while let Some(&c) = chars.peek() {
        if c.is_whitespace() || c == ',' {
            chars.next();
            continue;
        }
        if c == '"' || c == '\'' {
            let q = chars.next().unwrap();
            let mut s = String::new();
            let mut closed = false;
            while let Some(ch) = chars.next() {
                if ch == '\\' {
                    match chars.next() {
                        Some('n') => s.push('\n'),
                        Some('t') => s.push('\t'),
                        Some(esc @ ('"' | '\'' | '\\')) => s.push(esc),
                        Some(other) => {
                            s.push('\\');
                            s.push(other);
                        }
                        None => s.push('\\'),
                    }
                } else if ch == q {
                    closed = true;
                    break;
                } else {
                    s.push(ch);
                }
            }
            if !closed {
                return Err("unterminated quoted string".into());
            }
            out.push(Tok::Quoted(s));
        } else {
            let mut w = String::new();
            while let Some(&ch) = chars.peek() {
                if ch.is_whitespace() || ch == ',' {
                    break;
                }
                w.push(ch);
                chars.next();
            }
            out.push(Tok::Word(w));
        }
    }
    Ok(out)
}

fn num(tok: Option<&Tok>) -> Result<f64, String> {
    match tok {
        Some(Tok::Word(w)) => w.parse::<f64>().map_err(|_| format!("expected number, got {w:?}")),
        _ => Err("missing number".into()),
    }
}

fn elem_num(tok: Option<&Tok>) -> Option<u32> {
    match tok {
        Some(Tok::Word(w)) => w.strip_prefix('#').and_then(|d| d.parse::<u32>().ok()),
        _ => None,
    }
}

fn map_pt(map: &Mapping, x: f64, y: f64) -> (f64, f64) {
    let sx = map.region[2] / map.frame[0].max(1) as f64;
    let sy = map.region[3] / map.frame[1].max(1) as f64;
    (map.region[0] + x * sx, map.region[1] + y * sy)
}

fn map_rect(map: &Mapping, x: f64, y: f64, w: f64, h: f64) -> [f64; 4] {
    let sx = map.region[2] / map.frame[0].max(1) as f64;
    let sy = map.region[3] / map.frame[1].max(1) as f64;
    [map.region[0] + x * sx, map.region[1] + y * sy, (w * sx).max(2.0), (h * sy).max(2.0)]
}

fn scale_len(map: &Mapping, len: f64) -> f64 {
    let sx = map.region[2] / map.frame[0].max(1) as f64;
    let sy = map.region[3] / map.frame[1].max(1) as f64;
    (len * 0.5 * (sx + sy)).max(2.0)
}

struct Opts {
    id: Option<String>,
    color: [u8; 4],
    width: f32,
    keep: bool,
    straight: bool,
    label: Option<String>,
}

fn parse_opts(toks: &[Tok], default_color: [u8; 4], default_width: f32) -> Opts {
    let mut o = Opts {
        id: None,
        color: default_color,
        width: default_width,
        keep: false,
        straight: false,
        label: None,
    };
    for t in toks {
        match t {
            Tok::Quoted(s) => {
                if o.label.is_none() && !s.trim().is_empty() {
                    o.label = Some(s.clone());
                }
            }
            Tok::Word(w) => {
                if let Some(id) = w.strip_prefix('@') {
                    if !id.is_empty() {
                        o.id = Some(id.to_string());
                    }
                    continue;
                }
                let low = w.to_ascii_lowercase();
                if low == "keep" {
                    o.keep = true;
                } else if low == "straight" {
                    o.straight = true;
                } else if let Some((k, v)) = low.split_once('=') {
                    match k {
                        "id" if !v.is_empty() => o.id = Some(w.split_once('=').unwrap().1.to_string()),
                        "color" => {
                            if let Some(c) = parse_color(v) {
                                o.color = c;
                            }
                        }
                        "width" => {
                            if let Ok(px) = v.parse::<f32>() {
                                o.width = px.clamp(1.0, 24.0);
                            }
                        }
                        _ => {}
                    }
                } else if let Some(c) = parse_color(&low) {
                    o.color = c;
                }
            }
        }
    }
    o
}

/// Parse a draw command line into an [`OverlayOp`] mapped into global screen pixels.
pub fn parse_draw_line(
    line: &str,
    map: &Mapping,
    element: Option<&AxElement>,
    default_ttl_ms: u64,
) -> Result<OverlayOp, String> {
    let trimmed = line.trim();
    let end = trimmed
        .find(|c: char| !(c.is_ascii_alphabetic() || c == '_'))
        .unwrap_or(trimmed.len());
    let (raw_verb, rest) = trimmed.split_at(end);
    let raw_verb = raw_verb.to_ascii_lowercase();
    let verb = canonical_verb(&raw_verb);
    let toks = tokenize(rest.trim())?;

    if verb == "clear" {
        return Ok(OverlayOp::Clear);
    }
    if verb == "erase" {
        if let Some(Tok::Word(w)) = toks.first()
            && let Some(id) = w.strip_prefix('@')
        {
            return Ok(OverlayOp::EraseId(id.to_string()));
        }
        if toks.len() >= 4 {
            let r = map_rect(map, num(toks.first())?, num(toks.get(1))?, num(toks.get(2))?, num(toks.get(3))?);
            return Ok(OverlayOp::EraseRect(r));
        }
        return Err("erase needs @id or X Y W H".into());
    }

    let el_rect = || -> Result<[f64; 4], String> {
        let e = element.ok_or("element reference without resolved element")?;
        Ok(map_rect(map, e.x as f64, e.y as f64, e.w as f64, e.h as f64))
    };

    let (shape, opt_start, default_color, default_width) = match verb {
        "box" => {
            if elem_num(toks.first()).is_some() {
                (OverlayShape::Box { rect: el_rect()? }, 1, DEFAULT_COLOR, 3.0)
            } else {
                let r = map_rect(map, num(toks.first())?, num(toks.get(1))?, num(toks.get(2))?, num(toks.get(3))?);
                (OverlayShape::Box { rect: r }, 4, DEFAULT_COLOR, 3.0)
            }
        }
        "ellipse" => {
            if elem_num(toks.first()).is_some() {
                (OverlayShape::Ellipse { rect: el_rect()? }, 1, DEFAULT_COLOR, 3.0)
            } else {
                let r = map_rect(map, num(toks.first())?, num(toks.get(1))?, num(toks.get(2))?, num(toks.get(3))?);
                (OverlayShape::Ellipse { rect: r }, 4, DEFAULT_COLOR, 3.0)
            }
        }
        "circle" => {
            if elem_num(toks.first()).is_some() {
                let r = el_rect()?;
                let rad = (r[2].max(r[3]) * 0.6).max(16.0);
                (
                    OverlayShape::Circle {
                        cx: r[0] + r[2] * 0.5,
                        cy: r[1] + r[3] * 0.5,
                        r: rad,
                    },
                    1,
                    DEFAULT_COLOR,
                    3.0,
                )
            } else {
                let (cx, cy) = map_pt(map, num(toks.first())?, num(toks.get(1))?);
                let rad = scale_len(map, num(toks.get(2))?);
                (OverlayShape::Circle { cx, cy, r: rad }, 3, DEFAULT_COLOR, 3.0)
            }
        }
        "line" => {
            let (x1, y1) = map_pt(map, num(toks.first())?, num(toks.get(1))?);
            let (x2, y2) = map_pt(map, num(toks.get(2))?, num(toks.get(3))?);
            (OverlayShape::Line { x1, y1, x2, y2 }, 4, DEFAULT_COLOR, 3.0)
        }
        "arrow" => {
            if elem_num(toks.first()).is_some() {
                let r = el_rect()?;
                let tx = r[0] + r[2] * 0.5;
                let ty = r[1] + r[3] * 0.5;
                (
                    OverlayShape::Arrow {
                        x1: (tx - 90.0).max(map.region[0] + 12.0),
                        y1: (ty - 70.0).max(map.region[1] + 12.0),
                        x2: tx,
                        y2: ty,
                        straight: false,
                    },
                    1,
                    DEFAULT_COLOR,
                    3.5,
                )
            } else {
                let (x1, y1) = map_pt(map, num(toks.first())?, num(toks.get(1))?);
                let (x2, y2) = map_pt(map, num(toks.get(2))?, num(toks.get(3))?);
                (
                    OverlayShape::Arrow {
                        x1,
                        y1,
                        x2,
                        y2,
                        straight: false,
                    },
                    4,
                    DEFAULT_COLOR,
                    3.5,
                )
            }
        }
        "step" => {
            let k = (num(toks.first())?.round().clamp(1.0, 99.0)) as u32;
            if elem_num(toks.get(1)).is_some() {
                let r = el_rect()?;
                (OverlayShape::Step { number: k, x: r[0], y: r[1] }, 2, DEFAULT_COLOR, 3.0)
            } else {
                let (x, y) = map_pt(map, num(toks.get(1))?, num(toks.get(2))?);
                (OverlayShape::Step { number: k, x, y }, 3, DEFAULT_COLOR, 3.0)
            }
        }
        "point" => {
            if elem_num(toks.first()).is_some() {
                let r = el_rect()?;
                (
                    OverlayShape::Point {
                        x: r[0] + r[2] * 0.5,
                        y: r[1] + r[3] * 0.5,
                    },
                    1,
                    [59, 130, 246, 240],
                    3.0,
                )
            } else {
                let (x, y) = map_pt(map, num(toks.first())?, num(toks.get(1))?);
                (OverlayShape::Point { x, y }, 2, [59, 130, 246, 240], 3.0)
            }
        }
        "label" | "text" => {
            let (x, y, idx) = if elem_num(toks.first()).is_some() {
                let r = el_rect()?;
                (r[0], (r[1] - 28.0).max(map.region[1] + 8.0), 1)
            } else {
                let (x, y) = map_pt(map, num(toks.first())?, num(toks.get(1))?);
                (x, y, 2)
            };
            let text = match toks.get(idx) {
                Some(Tok::Quoted(s)) => s.clone(),
                _ => return Err(format!("{verb} needs quoted text")),
            };
            (OverlayShape::Label { x, y, text }, idx + 1, DEFAULT_COLOR, 2.5)
        }
        "card" => {
            let (x, y, idx) = if elem_num(toks.first()).is_some() {
                let r = el_rect()?;
                (r[0], r[1] + r[3] + 8.0, 1)
            } else {
                let (x, y) = map_pt(map, num(toks.first())?, num(toks.get(1))?);
                (x, y, 2)
            };
            let text = match toks.get(idx) {
                Some(Tok::Quoted(s)) => s.clone(),
                _ => return Err("card needs quoted text".into()),
            };
            (OverlayShape::Card { x, y, text }, idx + 1, [30, 41, 59, 235], 2.0)
        }
        "answer" => {
            if let Some(Tok::Quoted(text)) = toks.first() {
                (
                    OverlayShape::Answer {
                        x: None,
                        y: None,
                        text: text.clone(),
                    },
                    1,
                    [15, 23, 42, 238],
                    2.0,
                )
            } else if elem_num(toks.first()).is_some() {
                let r = el_rect()?;
                let text = match toks.get(1) {
                    Some(Tok::Quoted(s)) => s.clone(),
                    _ => return Err("answer needs quoted text".into()),
                };
                (
                    OverlayShape::Answer {
                        x: Some(r[0]),
                        y: Some(r[1] + r[3] + 10.0),
                        text,
                    },
                    2,
                    [15, 23, 42, 238],
                    2.0,
                )
            } else {
                let (x, y) = map_pt(map, num(toks.first())?, num(toks.get(1))?);
                let text = match toks.get(2) {
                    Some(Tok::Quoted(s)) => s.clone(),
                    _ => return Err("answer needs quoted text".into()),
                };
                (
                    OverlayShape::Answer {
                        x: Some(x),
                        y: Some(y),
                        text,
                    },
                    3,
                    [15, 23, 42, 238],
                    2.0,
                )
            }
        }
        "stroke" => {
            let mut nums = Vec::new();
            let mut idx = 0;
            while let Ok(v) = num(toks.get(idx)) {
                nums.push(v);
                idx += 1;
            }
            if nums.len() < 4 || nums.len() % 2 != 0 {
                return Err("stroke needs pairs of coordinates".into());
            }
            let points = nums.chunks_exact(2).map(|c| map_pt(map, c[0], c[1])).collect();
            (
                OverlayShape::Stroke {
                    points,
                    highlighter: false,
                },
                idx,
                DEFAULT_COLOR,
                3.0,
            )
        }
        "pen" | "marker" => {
            let mut nums = Vec::new();
            let mut idx = 0;
            while let Ok(v) = num(toks.get(idx)) {
                nums.push(v);
                idx += 1;
            }
            if nums.len() < 4 || nums.len() % 2 != 0 {
                return Err(format!("{verb} needs X Y and relative DX DY pairs"));
            }
            let mut cx = nums[0];
            let mut cy = nums[1];
            let mut points = vec![map_pt(map, cx, cy)];
            for c in nums[2..].chunks_exact(2) {
                cx += c[0];
                cy += c[1];
                points.push(map_pt(map, cx, cy));
            }
            let is_marker = verb == "marker";
            let col = if is_marker { [250, 204, 21, 130] } else { DEFAULT_COLOR };
            let w = if is_marker { 16.0 } else { 3.0 };
            (
                OverlayShape::Stroke {
                    points,
                    highlighter: is_marker,
                },
                idx,
                col,
                w,
            )
        }
        other => return Err(format!("unsupported draw verb {other}")),
    };

    let mut opts = parse_opts(&toks[opt_start.min(toks.len())..], default_color, default_width);
    let shape = match shape {
        OverlayShape::Arrow { x1, y1, x2, y2, .. } => OverlayShape::Arrow {
            x1,
            y1,
            x2,
            y2,
            straight: opts.straight,
        },
        other => other,
    };
    let ttl_ms = if matches!(shape, OverlayShape::Answer { .. }) {
        default_ttl_ms.max(15_000)
    } else {
        default_ttl_ms
    };
    if matches!(shape, OverlayShape::Answer { .. }) && !opts.keep {
        opts.keep = false;
    }
    Ok(OverlayOp::Add(OverlayItem {
        id: opts.id,
        shape,
        color: opts.color,
        width: opts.width,
        label: opts.label,
        keep: opts.keep,
        ttl_ms,
    }))
}

/// Convert a wire `ink.draw` event into an [`OverlayOp`].
pub fn from_ink_draw(ink: &InkDraw, map: &Mapping) -> Result<OverlayOp, String> {
    if ink.shape == "clear" {
        return Ok(OverlayOp::Clear);
    }
    let color = ink
        .color
        .as_deref()
        .and_then(parse_color)
        .unwrap_or([66, 133, 255, 235]);
    let ttl_ms = ink.ttl_ms.unwrap_or(DEFAULT_TTL_MS);
    let f = |k: &str| ink.params.get(k).and_then(|v| v.as_f64());
    let shape = match ink.shape.as_str() {
        "rect" => {
            let r = map_rect(
                map,
                f("x").ok_or("ink rect x")?,
                f("y").ok_or("ink rect y")?,
                f("w").ok_or("ink rect w")?,
                f("h").ok_or("ink rect h")?,
            );
            OverlayShape::Box { rect: r }
        }
        "circle" => {
            let x = f("x").ok_or("ink circle x")?;
            let y = f("y").ok_or("ink circle y")?;
            if let (Some(w), Some(h)) = (f("w"), f("h")) {
                let r = map_rect(map, x, y, w, h);
                OverlayShape::Circle {
                    cx: r[0] + r[2] * 0.5,
                    cy: r[1] + r[3] * 0.5,
                    r: (r[2].max(r[3]) * 0.5).max(8.0),
                }
            } else {
                let (cx, cy) = map_pt(map, x, y);
                OverlayShape::Circle {
                    cx,
                    cy,
                    r: scale_len(map, f("r").unwrap_or(20.0)),
                }
            }
        }
        "arrow" => {
            let (x1, y1) = map_pt(map, f("x1").ok_or("arrow x1")?, f("y1").ok_or("arrow y1")?);
            let (x2, y2) = map_pt(map, f("x2").ok_or("arrow x2")?, f("y2").ok_or("arrow y2")?);
            OverlayShape::Arrow {
                x1,
                y1,
                x2,
                y2,
                straight: false,
            }
        }
        "line" => {
            let (x1, y1) = map_pt(map, f("x1").ok_or("line x1")?, f("y1").ok_or("line y1")?);
            let (x2, y2) = map_pt(map, f("x2").ok_or("line x2")?, f("y2").ok_or("line y2")?);
            OverlayShape::Line { x1, y1, x2, y2 }
        }
        "text" => {
            let (x, y) = map_pt(map, f("x").unwrap_or(40.0), f("y").unwrap_or(40.0));
            let text = ink
                .params
                .get("text")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            OverlayShape::Label { x, y, text }
        }
        other => return Err(format!("unknown ink shape {other}")),
    };
    Ok(OverlayOp::Add(OverlayItem {
        id: None,
        shape,
        color,
        width: 3.0,
        label: None,
        keep: false,
        ttl_ms,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const MAP: Mapping = Mapping {
        region: [0.0, 0.0, 1920.0, 1080.0],
        frame: [1280, 720],
    };

    #[test]
    fn parses_box_arrow_step_answer_and_maps_dpi_coordinates() {
        // 1280x720 frame -> 1920x1080 physical display (1.5x scale)
        let OverlayOp::Add(b) = parse_draw_line(
            r#"box 100 200 80 40 "Save button" @save color=blue keep width=4"#,
            &MAP,
            None,
            6000,
        )
        .unwrap() else {
            panic!("expected box");
        };
        assert_eq!(b.id.as_deref(), Some("save"));
        assert_eq!(b.label.as_deref(), Some("Save button"));
        assert_eq!(b.color, [59, 130, 246, 235]);
        assert!(b.keep);
        assert_eq!(b.width, 4.0);
        assert_eq!(
            b.shape,
            OverlayShape::Box {
                rect: [150.0, 300.0, 120.0, 60.0]
            }
        );

        let OverlayOp::Add(a) =
            parse_draw_line(r#"arrow 10 20 100 200 "Click here" straight"#, &MAP, None, 6000).unwrap()
        else {
            panic!("expected arrow");
        };
        assert_eq!(
            a.shape,
            OverlayShape::Arrow {
                x1: 15.0,
                y1: 30.0,
                x2: 150.0,
                y2: 300.0,
                straight: true
            }
        );

        let OverlayOp::Add(s) = parse_draw_line(r#"step 2 40 60 "Next""#, &MAP, None, 6000).unwrap() else {
            panic!("expected step");
        };
        assert_eq!(s.shape, OverlayShape::Step { number: 2, x: 60.0, y: 90.0 });
        assert_eq!(s.label.as_deref(), Some("Next"));

        let OverlayOp::Add(ans) = parse_draw_line(r#"answer "Line 1\nLine 2""#, &MAP, None, 6000).unwrap() else {
            panic!("expected answer");
        };
        assert_eq!(
            ans.shape,
            OverlayShape::Answer {
                x: None,
                y: None,
                text: "Line 1\nLine 2".into()
            }
        );

        assert_eq!(parse_draw_line("erase @save", &MAP, None, 6000).unwrap(), OverlayOp::EraseId("save".into()));
        assert_eq!(parse_draw_line("clear", &MAP, None, 6000).unwrap(), OverlayOp::Clear);
    }

    #[test]
    fn resolves_element_and_ink_draw_events() {
        let el = AxElement {
            n: Some(3),
            role: "button".into(),
            title: Some("Submit".into()),
            x: 200,
            y: 100,
            w: 100,
            h: 40,
            ..Default::default()
        };
        let OverlayOp::Add(item) = parse_draw_line(r#"box #3 "Click""#, &MAP, Some(&el), 6000).unwrap() else {
            panic!("expected box");
        };
        assert_eq!(
            item.shape,
            OverlayShape::Box {
                rect: [300.0, 150.0, 150.0, 60.0]
            }
        );

        let ink = InkDraw {
            shape: "circle".into(),
            params: json!({"x": 100, "y": 100, "w": 28, "h": 28}),
            color: Some("#4285ff".into()),
            ttl_ms: Some(900),
        };
        let OverlayOp::Add(c) = from_ink_draw(&ink, &MAP).unwrap() else {
            panic!("expected circle");
        };
        assert_eq!(c.ttl_ms, 900);
        assert_eq!(c.color, [0x42, 0x85, 0xff, 235]);
    }
}
