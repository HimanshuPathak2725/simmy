//! The command lines the brain sends in `computer.commands`, the same grammar
//! as the Python and Swift parsers:
//!
//! ```text
//! move X Y            click X Y [left|right|middle] [xN]    double X Y
//! drag X1 Y1 X2 Y2    drag_path X1 Y1 X2 Y2 [X3 Y3 ...]     scroll X Y DX DY
//! type "text"         press KEY[+KEY]                       hold KEY | release KEY
//! wait MS             press #N                              type #N "text"
//! focus #N            open "App or folder"                  close "App"
//! url "https://..."   focus_win "target"                    arrange "target" <layout>
//! media <action>      inspect/say/done/note/task/point ...  (no input: acknowledged as noop)
//! ```
//!
//! The brain strips bullets, backticks and `click(...)` brackets, then sends
//! most lines as the model wrote them: `hotkey ctrl+t`, `click 10, 20` and
//! `type hello` arrive like that and must mean here what the brain checked.
//! Element lines always arrive in the form above.
//!
//! TODO(draw): drawing on screen (box, circle, arrow, step, label, card, pen,
//! marker, erase, clear, answer; `x-draw` in protocol/openskydive-protocol.v1.json
//! and docs/draw.md) is not implemented on Windows and Linux yet. These clients
//! do not send the `draw` capability, so the brain sends them only `point` and
//! the v1 ink lines; an overlay per display, the checks and `draw.event` come later.

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Button {
    Left,
    Right,
    Middle,
}

#[derive(Debug, Clone, PartialEq)]
pub enum Line {
    Move {
        x: i64,
        y: i64,
    },
    Click {
        x: i64,
        y: i64,
        button: Button,
        count: u32,
    },
    Double {
        x: i64,
        y: i64,
    },
    Drag {
        x1: i64,
        y1: i64,
        x2: i64,
        y2: i64,
    },
    /// Continuous single-brush-down polyline drag across 2..=40 frame-pixel points
    /// (real mouse input for MS Paint, Whiteboard, Excalidraw, Figma, etc.).
    Stroke {
        points: Vec<(i64, i64)>,
    },
    Scroll {
        x: i64,
        y: i64,
        dx: i64,
        dy: i64,
    },
    Type {
        text: String,
    },
    Press {
        keys: Vec<String>,
    },
    Hold {
        key: String,
    },
    Release {
        key: String,
    },
    Wait {
        ms: u64,
    },
    PressElement {
        n: u32,
    },
    TypeElement {
        n: u32,
        text: String,
    },
    FocusElement {
        n: u32,
    },
    /// Open or bring forward an app, or open a folder, by name. Posts no input
    /// events, but it acts.
    Open {
        target: String,
    },
    /// Politely close an app's window(s) by name. Posts no input events, but it
    /// acts.
    Close {
        target: String,
    },
    /// Open an `http://` or `https://` URL in the default browser.
    OpenUrl {
        url: String,
    },
    /// Focus/restore a top-level window by process name/alias or title substring.
    FocusWindow {
        target: String,
    },
    /// Tile, center, maximize, minimize, or restore a window (`_active` or target).
    ArrangeWindow {
        target: String,
        layout: String,
    },
    /// System media/volume key (`play_pause`, `next`, `prev`, `vol_up`, `vol_down`, `mute`).
    Media {
        action: String,
    },
    /// Overlay drawing command (box, arrow, circle, step, label, card, answer,
    /// point, pen, marker, erase, clear). Never posts OS input.
    Draw {
        raw: String,
    },
    /// say, done, note, task, inspect: nothing is posted.
    NoInput {
        verb: String,
    },
}

pub const MAX_TYPE_CHARS: usize = 2_000;
pub const MAX_WAIT_MS: u64 = 10_000;
pub const MAX_OPEN_CHARS: usize = 200;
pub const MAX_URL_CHARS: usize = 2_000;
pub const MAX_STROKE_POINTS: usize = 40;

pub const ARRANGE_LAYOUTS: &[&str] = &[
    "left",
    "right",
    "top",
    "bottom",
    "top-left",
    "top-right",
    "bottom-left",
    "bottom-right",
    "maximize",
    "minimize",
    "restore",
    "center",
];

pub const MEDIA_ACTIONS: &[&str] = &["play_pause", "next", "prev", "vol_up", "vol_down", "mute"];

impl Line {
    pub fn is_element(&self) -> bool {
        matches!(
            self,
            Line::PressElement { .. } | Line::TypeElement { .. } | Line::FocusElement { .. }
        )
    }
    /// The frame-pixel point a pointer line acts on (first point for drag/stroke).
    pub fn point(&self) -> Option<(i64, i64)> {
        match self {
            Line::Move { x, y }
            | Line::Click { x, y, .. }
            | Line::Double { x, y }
            | Line::Scroll { x, y, .. } => Some((*x, *y)),
            Line::Drag { x1, y1, .. } => Some((*x1, *y1)),
            Line::Stroke { points } => points.first().copied(),
            _ => None,
        }
    }
    pub fn posts_input(&self) -> bool {
        !matches!(self, Line::NoInput { .. } | Line::Wait { .. } | Line::Draw { .. })
    }
}

/// Arguments, separated by spaces or commas.
fn tokens(rest: &str) -> impl Iterator<Item = &str> {
    rest.split(|c: char| c.is_whitespace() || c == ',')
        .filter(|t| !t.is_empty())
}

/// A whole or decimal number in the i32 range, rounded half to even like the
/// Python and Swift parsers. No exponents.
fn int(tok: Option<&str>) -> Result<i64, String> {
    let t = tok.ok_or("missing number")?;
    let unsigned = t.strip_prefix('-').unwrap_or(t);
    let (whole, part) = unsigned.split_once('.').unwrap_or((unsigned, "0"));
    if [whole, part]
        .iter()
        .any(|s| s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()))
    {
        return Err("not a number".into());
    }
    let v = t.parse::<f64>().map_err(|_| "not a number")?;
    if !(i32::MIN as f64..=i32::MAX as f64).contains(&v) {
        return Err("number out of range".into());
    }
    Ok(v.round_ties_even() as i64)
}

/// `#N` and what follows it.
fn element_id(rest: &str) -> Result<(u32, &str), String> {
    let digits = rest.strip_prefix('#').ok_or("missing #N")?;
    let end = digits.find(|c: char| !c.is_ascii_digit()).unwrap_or(digits.len());
    let (n, tail) = digits.split_at(end);
    match n.parse::<u32>() {
        Ok(n) if (1..=100_000).contains(&n) && !tail.starts_with(is_word) => Ok((n, tail.trim())),
        _ => Err("bad element id".into()),
    }
}

fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn is_quoted(s: &str) -> bool {
    s.len() >= 2 && s.starts_with(['"', '\'']) && s.chars().next() == s.chars().last()
}

/// The text of a line: quoted (`"` or `'`, with `\\ \" \' \n \t` escapes) or as
/// written. An unknown escape stays as it is, so the client types exactly the
/// text the brain checked.
fn unquote(s: &str) -> Result<String, String> {
    let s = s.trim();
    let Some(quote) = s.chars().next().filter(|c| matches!(c, '"' | '\'')) else {
        return Ok(s.into());
    };
    let mut escaped = false;
    let closed = s[1..].chars().any(|c| {
        let end = !escaped && c == quote;
        escaped = !escaped && c == '\\';
        end
    });
    if !closed {
        return Err("unterminated string".into());
    }
    if !is_quoted(s) {
        return Ok(s.into());
    }
    let mut out = String::new();
    let mut chars = s[1..s.len() - 1].chars();
    while let Some(c) = chars.next() {
        if c != '\\' {
            out.push(c);
            continue;
        }
        match chars.next() {
            Some('n') => out.push('\n'),
            Some('t') => out.push('\t'),
            Some(c @ ('"' | '\'' | '\\')) => out.push(c),
            Some(c) => out.extend(['\\', c]),
            None => out.push('\\'),
        }
    }
    Ok(out)
}

fn typed(text: String) -> Result<String, String> {
    match text.chars().count() {
        0 => Err("type needs text".into()),
        n if n > MAX_TYPE_CHARS => Err("text too long".into()),
        _ => Ok(text),
    }
}

/// `cmd+shift+t`, `ctrl + t`, `cmd++` (cmd and "+").
fn combo(rest: &str) -> Result<Vec<String>, String> {
    if !rest.contains('+') {
        return Ok(vec![tokens(rest).next().ok_or("missing key")?.to_ascii_lowercase()]);
    }
    let text = rest.split_whitespace().collect::<String>().to_ascii_lowercase();
    let mut keys: Vec<String> = text.split('+').map(String::from).collect();
    if text.ends_with("++") {
        keys.truncate(keys.len() - 2);
        keys.push("+".into());
    }
    if keys.iter().any(String::is_empty) {
        return Err("empty key in combo".into());
    }
    Ok(keys)
}

/// Other names the brain accepts for a verb and sends on unchanged.
fn canonical(verb: &str) -> &str {
    match verb {
        "doubleclick" | "double_click" | "dblclick" => "double",
        "rightclick" | "right_click" => "click",
        "mouse_move" | "hover" => "move",
        "key" | "hotkey" | "keypress" => "press",
        "sleep" => "wait",
        "finish" => "done",
        "write" => "type",
        v => v,
    }
}

pub fn parse(line: &str) -> Result<Line, String> {
    let line = line.trim();
    let end = line
        .find(|c: char| !(c.is_ascii_alphabetic() || c == '_'))
        .unwrap_or(line.len());
    let (word, rest) = line.split_at(end);
    if rest.starts_with(is_word) {
        return Err(format!(
            "unknown verb {}",
            line.split_whitespace().next().unwrap_or_default()
        ));
    }
    let word = word.to_ascii_lowercase();
    let right = matches!(word.as_str(), "rightclick" | "right_click");
    let verb = canonical(&word);
    let rest = rest.trim();
    if verb == "focus" || (matches!(verb, "press" | "click" | "type") && rest.starts_with('#')) {
        return element(verb, right, rest);
    }
    let quoted = rest.strip_prefix(':').unwrap_or(rest); // `type: "text"` is accepted too
    let mut toks = tokens(rest);
    Ok(match verb {
        "move" => Line::Move {
            x: int(toks.next())?,
            y: int(toks.next())?,
        },
        "click" => {
            let (x, y) = (int(toks.next())?, int(toks.next())?);
            let mut button = if right { Button::Right } else { Button::Left };
            let mut count = 1;
            for t in toks {
                match t.to_ascii_lowercase().as_str() {
                    "left" => button = Button::Left,
                    "right" => button = Button::Right,
                    "middle" => button = Button::Middle,
                    "x1" => count = 1,
                    "x2" => count = 2,
                    "x3" => count = 3,
                    _ => return Err(format!("unknown click option {t}")),
                }
            }
            Line::Click { x, y, button, count }
        }
        "double" => Line::Double {
            x: int(toks.next())?,
            y: int(toks.next())?,
        },
        "drag" => Line::Drag {
            x1: int(toks.next())?,
            y1: int(toks.next())?,
            x2: int(toks.next())?,
            y2: int(toks.next())?,
        },
        "drag_path" => parse_stroke_path(toks)?,
        "scroll" => Line::Scroll {
            x: int(toks.next())?,
            y: int(toks.next())?,
            dx: int(toks.next())?,
            dy: int(toks.next())?,
        },
        "type" => Line::Type {
            text: typed(unquote(quoted)?)?,
        },
        "press" => Line::Press { keys: combo(rest)? },
        "hold" | "release" => {
            let mut key = toks.next().ok_or("missing key")?.to_ascii_lowercase();
            if key == "mouse" {
                // hold mouse [left|right|middle] / release mouse [...]: a button, left by default.
                let button = toks
                    .next()
                    .map(str::to_ascii_lowercase)
                    .unwrap_or_else(|| "left".into());
                if !matches!(button.as_str(), "left" | "right" | "middle") {
                    return Err(format!("unknown mouse button {button:?}"));
                }
                key = format!("mouse_{button}");
            }
            if verb == "hold" {
                Line::Hold { key }
            } else {
                Line::Release { key }
            }
        }
        "wait" => match int(toks.next())? {
            ms if (0..=MAX_WAIT_MS as i64).contains(&ms) => Line::Wait { ms: ms as u64 },
            _ => return Err("wait out of range".into()),
        },
        "open" => {
            let target = unquote(quoted)?;
            if target.trim().is_empty()
                || target.chars().count() > MAX_OPEN_CHARS
                || target.chars().any(char::is_control)
            {
                return Err("open needs an app or folder name".into());
            }
            Line::Open { target }
        }
        "close" => {
            let target = unquote(quoted)?;
            if target.trim().is_empty()
                || target.chars().count() > MAX_OPEN_CHARS
                || target.chars().any(char::is_control)
            {
                return Err("close needs an app name".into());
            }
            Line::Close { target }
        }
        "url" => parse_url(quoted)?,
        "focus_win" => {
            let target = unquote(quoted)?;
            if target.trim().is_empty()
                || target.chars().count() > MAX_OPEN_CHARS
                || target.chars().any(char::is_control)
            {
                return Err("focus_win needs a window target".into());
            }
            Line::FocusWindow { target }
        }
        "arrange" => parse_arrange(rest)?,
        "media" => {
            let action = toks.next().ok_or("media needs an action")?.to_ascii_lowercase();
            if toks.next().is_some() {
                return Err("media takes a single action".into());
            }
            if !MEDIA_ACTIONS.contains(&action.as_str()) {
                return Err(format!("unknown media action {action:?}"));
            }
            Line::Media { action }
        }
        "inspect" | "say" | "done" | "note" | "task" => Line::NoInput { verb: verb.into() },
        other if crate::draw::is_draw_verb(other) => Line::Draw { raw: line.to_string() },
        "" => return Err("empty line".into()),
        other => return Err(format!("unknown verb {other}")),
    })
}

fn parse_stroke_path<'a>(toks: impl Iterator<Item = &'a str>) -> Result<Line, String> {
    let mut nums = Vec::new();
    for t in toks {
        nums.push(int(Some(t))?);
    }
    if nums.len() % 2 != 0 {
        return Err("drag_path needs pairs of X Y coordinates".into());
    }
    let n_pts = nums.len() / 2;
    if !(2..=MAX_STROKE_POINTS).contains(&n_pts) {
        return Err(format!("drag_path needs 2-{MAX_STROKE_POINTS} points"));
    }
    let points = nums.chunks_exact(2).map(|c| (c[0], c[1])).collect();
    Ok(Line::Stroke { points })
}

fn take_quoted_prefix(s: &str) -> Result<(String, &str), String> {
    let mut chars = s.char_indices();
    let Some((_, quote)) = chars.next().filter(|(_, c)| matches!(c, '"' | '\'')) else {
        return Err("expected quoted string".into());
    };
    let mut out = String::new();
    while let Some((idx, c)) = chars.next() {
        if c == '\\' {
            match chars.next() {
                Some((_, 'n')) => out.push('\n'),
                Some((_, 't')) => out.push('\t'),
                Some((_, esc @ ('"' | '\'' | '\\'))) => out.push(esc),
                Some((_, other)) => out.extend(['\\', other]),
                None => return Err("unterminated string".into()),
            }
            continue;
        }
        if c == quote {
            let rest = &s[idx + quote.len_utf8()..];
            return Ok((out, rest));
        }
        out.push(c);
    }
    Err("unterminated string".into())
}

fn parse_url(quoted: &str) -> Result<Line, String> {
    let url = unquote(quoted)?;
    if url.is_empty()
        || url.chars().count() > MAX_URL_CHARS
        || url.chars().any(|c| c.is_control() || c.is_whitespace())
    {
        return Err("url must be a single http:// or https:// URL without whitespace or control chars".into());
    }
    let lower = url.to_ascii_lowercase();
    let after_scheme = lower
        .strip_prefix("https://")
        .or_else(|| lower.strip_prefix("http://"))
        .ok_or("url must start with http:// or https://")?;
    if after_scheme.is_empty() {
        return Err("url needs a host".into());
    }
    Ok(Line::OpenUrl { url })
}

fn parse_arrange(rest: &str) -> Result<Line, String> {
    let rest = rest.trim();
    if rest.is_empty() {
        return Err("arrange needs a window target and layout".into());
    }
    let (target, layout_raw) = if rest.starts_with(['"', '\'']) {
        let (target, tail) = take_quoted_prefix(rest)?;
        if !tail.is_empty() && !tail.starts_with(|c: char| c.is_whitespace() || c == ',') {
            return Err("arrange needs whitespace between target and layout".into());
        }
        let mut tail_toks = tokens(tail);
        let layout = tail_toks.next().ok_or("arrange needs a layout")?;
        if tail_toks.next().is_some() {
            return Err("arrange takes only target and layout".into());
        }
        (target, layout)
    } else {
        let (raw_target, layout) = rest
            .rsplit_once(|c: char| c.is_whitespace() || c == ',')
            .ok_or("arrange needs a window target and layout")?;
        let target = raw_target.trim().trim_end_matches(',').trim().to_string();
        (target, layout)
    };
    if target.trim().is_empty()
        || target.chars().count() > MAX_OPEN_CHARS
        || target.chars().any(char::is_control)
    {
        return Err("arrange needs a valid window target".into());
    }
    let layout = layout_raw.to_ascii_lowercase();
    if !ARRANGE_LAYOUTS.contains(&layout.as_str()) {
        return Err(format!("unknown arrange layout {layout_raw:?}"));
    }
    Ok(Line::ArrangeWindow { target, layout })
}

/// `press #N`, `click #N`, `type #N "text"`, `focus #N`.
fn element(verb: &str, right: bool, rest: &str) -> Result<Line, String> {
    let (n, tail) = element_id(rest)?;
    if verb == "type" {
        if !is_quoted(tail) {
            return Err("type #N needs quoted text".into());
        }
        return Ok(Line::TypeElement {
            n,
            text: typed(unquote(tail)?)?,
        });
    }
    if right || !tail.is_empty() {
        return Err(format!("{verb} #N takes no options"));
    }
    Ok(if verb == "focus" {
        Line::FocusElement { n }
    } else {
        Line::PressElement { n }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_the_demo_script_and_elements() {
        assert_eq!(parse("move 640 360").unwrap(), Line::Move { x: 640, y: 360 });
        assert_eq!(
            parse("click 640 360 right x2").unwrap(),
            Line::Click {
                x: 640,
                y: 360,
                button: Button::Right,
                count: 2
            }
        );
        assert_eq!(
            parse(r#"type "hello \"you\"\n""#).unwrap(),
            Line::Type {
                text: "hello \"you\"\n".into()
            }
        );
        assert_eq!(
            parse("press cmd+Space").unwrap(),
            Line::Press {
                keys: vec!["cmd".into(), "space".into()]
            }
        );
        assert_eq!(parse("press #3").unwrap(), Line::PressElement { n: 3 });
        assert_eq!(parse("click #3").unwrap(), Line::PressElement { n: 3 });
        assert_eq!(
            parse(r#"type #2 "Jev""#).unwrap(),
            Line::TypeElement {
                n: 2,
                text: "Jev".into()
            }
        );
        assert_eq!(parse("focus #9").unwrap(), Line::FocusElement { n: 9 });
        assert_eq!(
            parse(r#"say "This is a dry run.""#).unwrap(),
            Line::NoInput { verb: "say".into() }
        );
        assert_eq!(parse("drag 1 2 3 4").unwrap().point(), Some((1, 2)));
        assert_eq!(parse("hold Control").unwrap(), Line::Hold { key: "control".into() });
        assert_eq!(
            parse("hold mouse").unwrap(),
            Line::Hold {
                key: "mouse_left".into()
            }
        );
        assert_eq!(
            parse("hold mouse right").unwrap(),
            Line::Hold {
                key: "mouse_right".into()
            }
        );
        assert_eq!(
            parse("release mouse").unwrap(),
            Line::Release {
                key: "mouse_left".into()
            }
        );
        assert_eq!(parse("release all").unwrap(), Line::Release { key: "all".into() });
        assert!(parse("hold mouse sideways").is_err());
    }

    /// Lines the Python parser accepts and sends on unchanged.
    #[test]
    fn reads_lines_as_models_write_them() {
        let click = |x, y, button| Line::Click { x, y, button, count: 1 };
        assert_eq!(parse("CLICK 10, 20").unwrap(), click(10, 20, Button::Left));
        assert_eq!(parse("click 10.6 20.5").unwrap(), click(11, 20, Button::Left)); // half to even
        assert_eq!(parse("right_click 3 4").unwrap(), click(3, 4, Button::Right));
        assert_eq!(parse("double_click 3 4").unwrap(), Line::Double { x: 3, y: 4 });
        assert_eq!(parse("hover 3 4").unwrap(), Line::Move { x: 3, y: 4 });
        assert_eq!(parse("sleep 250 ms").unwrap(), Line::Wait { ms: 250 });
        for (line, keys) in [
            ("hotkey ctrl + t", ["ctrl", "t"]),
            ("press cmd++", ["cmd", "+"]),
            ("press cmd+,", ["cmd", ","]),
        ] {
            assert_eq!(
                parse(line).unwrap(),
                Line::Press {
                    keys: keys.map(String::from).into()
                },
                "{line}"
            );
        }
        for (line, text) in [
            ("type hello", "hello"),
            ("write 'hi'", "hi"),
            (r#"type: "a""#, "a"),
            (r#"type "it\'s""#, "it's"),
            (r#"type "C:\dir""#, r"C:\dir"),
            (r#"type "a" b"#, r#""a" b"#),
        ] {
            assert_eq!(parse(line).unwrap(), Line::Type { text: text.into() }, "{line}");
        }
    }

    #[test]
    fn parses_open() {
        let open = parse(r#"open "Notepad""#).unwrap();
        assert_eq!(
            open,
            Line::Open {
                target: "Notepad".into()
            }
        );
        assert!(open.posts_input(), "open acts, so the mode gate applies");
    }

    #[test]
    fn parses_close() {
        let close = parse(r#"close "Notepad""#).unwrap();
        assert_eq!(
            close,
            Line::Close {
                target: "Notepad".into()
            }
        );
        assert!(close.posts_input(), "close acts, so the mode gate applies");
        assert!(parse(r#"close """#).is_err());
        assert!(parse("close \"a\nb\"").is_err());
    }

    #[test]
    fn rejects_malformed_lines() {
        for bad in [
            "",
            "click",
            "click 1",
            "click 1 2 sideways",
            "click 1 2 x9",
            "click 1e3 2",
            "click1 2",
            r#"type "cut off"#,
            r#"type """#,
            "press",
            "press a++b",
            "press +",
            "focus 3",
            "press #0",
            "press #3 x2",
            "right_click #3",
            "type #2 hello",
            "hold mouse sideways",
            "wait 99999",
            "scroll 0 0 0 2147483648",
            r#"open """#,
            "open \"a\nb\"",
            "rm -rf /",
        ] {
            assert!(parse(bad).is_err(), "{bad}");
        }
        let long = format!("type \"{}\"", "a".repeat(MAX_TYPE_CHARS + 1));
        assert!(parse(&long).is_err());
    }

    #[test]
    fn parses_native_os_superpower_verbs_and_rejects_unsafe_inputs() {
        // url
        let u = parse(r#"url "https://example.com/docs?q=1&p=2#top""#).unwrap();
        assert_eq!(
            u,
            Line::OpenUrl {
                url: "https://example.com/docs?q=1&p=2#top".into()
            }
        );
        assert!(u.posts_input());
        assert_eq!(
            parse("url HTTP://localhost:8080/health").unwrap(),
            Line::OpenUrl {
                url: "HTTP://localhost:8080/health".into()
            }
        );
        for bad_url in [
            r#"url """#,
            r#"url "https://""#,
            r#"url "http://""#,
            r#"url "file:///etc/passwd""#,
            r#"url "javascript:alert(1)""#,
            r#"url "cmd:/c calc""#,
            r#"url "ms-settings:display""#,
            r#"url "https://example.com/with space""#,
            "url \"https://example.com/\nfoo\"",
            r#"url "https://example.com" extra"#,
        ] {
            assert!(parse(bad_url).is_err(), "{bad_url}");
        }
        let too_long_url = format!("url \"https://example.com/{}\"", "a".repeat(MAX_URL_CHARS));
        assert!(parse(&too_long_url).is_err());

        // focus_win
        let fw = parse(r#"focus_win "Visual Studio Code""#).unwrap();
        assert_eq!(
            fw,
            Line::FocusWindow {
                target: "Visual Studio Code".into()
            }
        );
        assert!(fw.posts_input());
        assert!(parse(r#"focus_win """#).is_err());
        assert!(parse("focus_win \"a\nb\"").is_err());
        let too_long_focus = format!("focus_win \"{}\"", "x".repeat(MAX_OPEN_CHARS + 1));
        assert!(parse(&too_long_focus).is_err());

        // arrange (all 12 layouts + _active + unquoted)
        for layout in ARRANGE_LAYOUTS {
            let line = format!(r#"arrange "Chrome" {layout}"#);
            let parsed = parse(&line).unwrap();
            assert_eq!(
                parsed,
                Line::ArrangeWindow {
                    target: "Chrome".into(),
                    layout: (*layout).into()
                }
            );
            assert!(parsed.posts_input());
        }
        assert_eq!(
            parse(r#"arrange "_active" center"#).unwrap(),
            Line::ArrangeWindow {
                target: "_active".into(),
                layout: "center".into()
            }
        );
        assert_eq!(
            parse("arrange _active maximize").unwrap(),
            Line::ArrangeWindow {
                target: "_active".into(),
                layout: "maximize".into()
            }
        );
        for bad_arrange in [
            "arrange",
            r#"arrange "Chrome""#,
            r#"arrange "" left"#,
            r#"arrange "Chrome" sideways"#,
            r#"arrange "Chrome" left right"#,
            "arrange left",
            "arrange \"a\nb\" left",
        ] {
            assert!(parse(bad_arrange).is_err(), "{bad_arrange}");
        }

        // media (all 6 actions)
        for action in MEDIA_ACTIONS {
            let line = format!("media {action}");
            let parsed = parse(&line).unwrap();
            assert_eq!(
                parsed,
                Line::Media {
                    action: (*action).into()
                }
            );
            assert!(parsed.posts_input());
        }
        for bad_media in ["media", "media stop", "media play_pause next", r#"media """#] {
            assert!(parse(bad_media).is_err(), "{bad_media}");
        }
    }

    #[test]
    fn parses_stroke_polyline() {
        let roof = parse("drag_path 200 450 500 180 800 450 200 450").unwrap();
        assert_eq!(
            roof,
            Line::Stroke {
                points: vec![(200, 450), (500, 180), (800, 450), (200, 450)]
            }
        );
        assert_eq!(roof.point(), Some((200, 450)));
        assert!(roof.posts_input());

        // Maximum 40 points accepted.
        let max_line = format!(
            "drag_path {}",
            (0..MAX_STROKE_POINTS)
                .map(|i| format!("{i} {}", i * 2))
                .collect::<Vec<_>>()
                .join(" ")
        );
        let max_parsed = parse(&max_line).unwrap();
        let Line::Stroke { points } = max_parsed else {
            panic!("expected Line::Stroke");
        };
        assert_eq!(points.len(), MAX_STROKE_POINTS);

        // Rejects empty, <2 points, odd coords, >40 points, and non-numeric tokens.
        let too_many = format!(
            "drag_path {}",
            (0..=MAX_STROKE_POINTS)
                .map(|i| format!("{i} {i}"))
                .collect::<Vec<_>>()
                .join(" ")
        );
        for bad in [
            "drag_path",
            "drag_path 10 20",
            "drag_path 10 20 30",
            "drag_path 10 20 foo 40",
            too_many.as_str(),
        ] {
            assert!(parse(bad).is_err(), "{bad}");
        }

        // Overlay `stroke` remains a non-input overlay draw command.
        let overlay = parse("stroke 10 20 30 40 color=red").unwrap();
        assert!(matches!(overlay, Line::Draw { .. }));
        assert!(!overlay.posts_input());
    }
}
