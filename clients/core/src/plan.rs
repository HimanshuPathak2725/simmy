//! Frame pixels to global points, and a parsed line to the OS-neutral events
//! an input backend posts. Dry-run reports these as `observed.planned`.

use std::fmt;

use crate::lines::{Button, Line};

/// How the pixels of one frame map to global points.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Mapping {
    /// Area the frame shows, `[x, y, w, h]` in global points.
    pub region: [f64; 4],
    /// `[width, height]` of the frame in pixels.
    pub frame: [u32; 2],
}

impl Mapping {
    pub fn to_global(&self, px: i64, py: i64) -> Result<(f64, f64), String> {
        let [w, h] = self.frame;
        if px < 0 || py < 0 || px >= w as i64 || py >= h as i64 {
            return Err("bad_command: point outside the frame".into());
        }
        let sx = self.region[2] / w as f64;
        let sy = self.region[3] / h as f64;
        Ok((
            self.region[0] + (px as f64 + 0.5) * sx,
            self.region[1] + (py as f64 + 0.5) * sy,
        ))
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum PlannedEvent {
    MouseMove {
        x: f64,
        y: f64,
    },
    MouseDown {
        button: Button,
    },
    MouseUp {
        button: Button,
    },
    Scroll {
        dx: i64,
        dy: i64,
    },
    KeyDown {
        key: String,
    },
    KeyUp {
        key: String,
    },
    /// Text typed as Unicode (no clipboard, no layout dependence).
    Unicode {
        text: String,
    },
    Sleep {
        ms: u64,
    },
}

impl fmt::Display for PlannedEvent {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let b = |b: &Button| match b {
            Button::Left => "left",
            Button::Right => "right",
            Button::Middle => "middle",
        };
        match self {
            PlannedEvent::MouseMove { x, y } => write!(f, "mouse_move {x:.1} {y:.1}"),
            PlannedEvent::MouseDown { button } => write!(f, "mouse_down {}", b(button)),
            PlannedEvent::MouseUp { button } => write!(f, "mouse_up {}", b(button)),
            PlannedEvent::Scroll { dx, dy } => write!(f, "scroll {dx} {dy}"),
            PlannedEvent::KeyDown { key } => write!(f, "key_down {key}"),
            PlannedEvent::KeyUp { key } => write!(f, "key_up {key}"),
            PlannedEvent::Unicode { text } => write!(f, "unicode {} chars", text.chars().count()),
            PlannedEvent::Sleep { ms } => write!(f, "sleep {ms}"),
        }
    }
}

/// What the agent holds down after the events it posted (drive mode): keys
/// pressed and not released (`hold control`), and mouse buttons. Input
/// backends keep one, leave these out of the "user holds a modifier" check,
/// and let go of all of them on Esc twice, takeover, a failed post and exit.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Held {
    keys: Vec<String>,
    buttons: Vec<Button>,
}

/// `hold mouse right` parses to the key `mouse_right`: that button.
pub fn mouse_button(key: &str) -> Option<Button> {
    match key {
        "mouse_left" => Some(Button::Left),
        "mouse_right" => Some(Button::Right),
        "mouse_middle" => Some(Button::Middle),
        _ => None,
    }
}

fn button_name(b: Button) -> &'static str {
    match b {
        Button::Left => "mouse_left",
        Button::Right => "mouse_right",
        Button::Middle => "mouse_middle",
    }
}

impl Held {
    /// One event that went out (all of its OS records were accepted).
    pub fn apply(&mut self, e: &PlannedEvent) {
        match e {
            PlannedEvent::KeyDown { key } if !self.keys.contains(key) => self.keys.push(key.clone()),
            PlannedEvent::KeyUp { key } => self.keys.retain(|k| k != key),
            PlannedEvent::MouseDown { button } if !self.buttons.contains(button) => self.buttons.push(*button),
            PlannedEvent::MouseUp { button } => self.buttons.retain(|b| b != button),
            _ => {}
        }
    }
    pub fn is_empty(&self) -> bool {
        self.keys.is_empty() && self.buttons.is_empty()
    }
    pub fn keys(&self) -> &[String] {
        &self.keys
    }
    /// Names for `computer.input.nack` `released` and `client.state` `held`
    /// (the macOS client's names: keys, then mouse_left and friends).
    pub fn names(&self) -> Vec<String> {
        self.keys
            .iter()
            .cloned()
            .chain(self.buttons.iter().map(|b| button_name(*b).to_string()))
            .collect()
    }
    /// Events that let go of everything: buttons up first, then keys up in
    /// the reverse order they went down.
    pub fn release_events(&self) -> Vec<PlannedEvent> {
        self.buttons
            .iter()
            .map(|b| PlannedEvent::MouseUp { button: *b })
            .chain(self.keys.iter().rev().map(|k| PlannedEvent::KeyUp { key: k.clone() }))
            .collect()
    }
    pub fn clear(&mut self) {
        self.keys.clear();
        self.buttons.clear();
    }
}

/// User-configurable action / mouse speed (Deliberate, Balanced, Fast).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ActionSpeed {
    Deliberate,
    #[default]
    Balanced,
    Fast,
}

impl ActionSpeed {
    /// Delay inserted around clicks / drags / keystrokes so users can watch and steer.
    pub fn step_delay_ms(self) -> u64 {
        match self {
            ActionSpeed::Deliberate => 65,
            ActionSpeed::Balanced => 15,
            ActionSpeed::Fast => 0,
        }
    }
    /// Number of interpolated move segments from the previous pointer position.
    pub fn glide_steps(self) -> usize {
        match self {
            ActionSpeed::Deliberate => 6,
            ActionSpeed::Balanced => 2,
            ActionSpeed::Fast => 1,
        }
    }
    /// Smooth drag interpolation steps & per-step cadence so Windows OLE
    /// drag-and-drop (`DoDragDrop`), text/cell range selection, and Win32
    /// window edge resize (`WM_NCHITTEST` + `WM_ENTERSIZEMOVE`) always engage
    /// reliably regardless of speed setting.
    pub fn drag_steps_and_ms(self) -> (usize, u64) {
        match self {
            ActionSpeed::Deliberate => (18, 18),
            ActionSpeed::Balanced => (12, 12),
            ActionSpeed::Fast => (8, 8),
        }
    }
}

/// Events for a pixel line with configurable speed and optional glide from `from`.
pub fn plan_with_speed(
    line: &Line,
    map: &Mapping,
    speed: ActionSpeed,
    from: Option<(f64, f64)>,
) -> Result<Vec<PlannedEvent>, String> {
    // Continuous drags always need multi-step interpolation + hover/press/drop
    // settle pauses so Windows File Explorer, text/cell selection, and window
    // edge resizing reliably cross SM_CXDRAG/SM_CYDRAG and highlight drop targets.
    if let Line::Drag { x1, y1, x2, y2 } = line {
        let (sx, sy) = map.to_global(*x1, *y1)?;
        let (ex, ey) = map.to_global(*x2, *y2)?;
        let (drag_steps, step_ms) = speed.drag_steps_and_ms();
        let mut out = Vec::with_capacity(drag_steps * 2 + 12);
        if let Some((px, py)) = from
            && speed.glide_steps() > 1
            && (sx - px).hypot(sy - py) > 24.0
        {
            let gs = speed.glide_steps();
            let g_ms = (speed.step_delay_ms() / gs as u64).max(6);
            for i in 1..gs {
                let t = i as f64 / gs as f64;
                out.push(PlannedEvent::MouseMove {
                    x: px + (sx - px) * t,
                    y: py + (sy - py) * t,
                });
                out.push(PlannedEvent::Sleep { ms: g_ms });
            }
        }
        // 1. Arrive & settle at grab point (lets resize cursors / hover activate).
        out.push(PlannedEvent::MouseMove { x: sx, y: sy });
        out.push(PlannedEvent::Sleep { ms: 35 });
        // 2. Press & hold left button before moving so drag gesture latches.
        out.push(PlannedEvent::MouseDown { button: Button::Left });
        out.push(PlannedEvent::Sleep { ms: 55 });
        // 3. Smoothly sweep across all intermediate points (text/cells/dropzones/edges).
        for i in 1..=drag_steps {
            let t = i as f64 / drag_steps as f64;
            out.push(PlannedEvent::MouseMove {
                x: sx + (ex - sx) * t,
                y: sy + (ey - sy) * t,
            });
            out.push(PlannedEvent::Sleep { ms: step_ms });
        }
        // 4. Pause at destination so drop targets highlight & resize frames settle, then release.
        out.push(PlannedEvent::Sleep { ms: 65 });
        out.push(PlannedEvent::MouseUp { button: Button::Left });
        return Ok(out);
    }

    if let Line::Stroke { points } = line {
        if points.len() < 2 {
            return Err("bad_command: drag_path needs at least 2 points".into());
        }
        let mut global_pts = Vec::with_capacity(points.len());
        for &(px, py) in points {
            global_pts.push(map.to_global(px, py)?);
        }
        let step_ms = match speed {
            ActionSpeed::Deliberate => 12,
            ActionSpeed::Balanced => 7,
            ActionSpeed::Fast => 4,
        };
        let mut out = Vec::with_capacity(global_pts.len() * 12 + 8);
        let (sx, sy) = global_pts[0];
        if let Some((px, py)) = from
            && speed.glide_steps() > 1
            && (sx - px).hypot(sy - py) > 24.0
        {
            let gs = speed.glide_steps();
            let g_ms = (speed.step_delay_ms() / gs as u64).max(6);
            for i in 1..gs {
                let t = i as f64 / gs as f64;
                out.push(PlannedEvent::MouseMove {
                    x: px + (sx - px) * t,
                    y: py + (sy - py) * t,
                });
                out.push(PlannedEvent::Sleep { ms: g_ms });
            }
        }
        out.push(PlannedEvent::MouseMove { x: sx, y: sy });
        out.push(PlannedEvent::Sleep { ms: 25 });
        out.push(PlannedEvent::MouseDown { button: Button::Left });
        out.push(PlannedEvent::Sleep { ms: 30 });
        for seg in global_pts.windows(2) {
            let (ax, ay) = seg[0];
            let (bx, by) = seg[1];
            let dist = (bx - ax).hypot(by - ay);
            let segs = ((dist / 32.0).ceil() as usize).clamp(2, 10);
            for i in 1..=segs {
                let t = i as f64 / segs as f64;
                out.push(PlannedEvent::MouseMove {
                    x: ax + (bx - ax) * t,
                    y: ay + (by - ay) * t,
                });
                out.push(PlannedEvent::Sleep { ms: step_ms });
            }
        }
        out.push(PlannedEvent::Sleep { ms: 35 });
        out.push(PlannedEvent::MouseUp { button: Button::Left });
        return Ok(out);
    }

    let base = plan(line, map)?;
    let delay = speed.step_delay_ms();
    let steps = speed.glide_steps();
    if delay == 0 && steps <= 1 {
        return Ok(base);
    }
    let mut out = Vec::with_capacity(base.len() + steps * 2);
    let mut prev = from;
    for ev in base {
        match ev {
            PlannedEvent::MouseMove { x, y } => {
                if let Some((px, py)) = prev
                    && steps > 1
                    && ((x - px).hypot(y - py) > 24.0)
                {
                    let seg_ms = (delay / steps as u64).max(6);
                    for i in 1..steps {
                        let t = i as f64 / steps as f64;
                        out.push(PlannedEvent::MouseMove {
                            x: px + (x - px) * t,
                            y: py + (y - py) * t,
                        });
                        out.push(PlannedEvent::Sleep { ms: seg_ms });
                    }
                }
                out.push(PlannedEvent::MouseMove { x, y });
                if delay > 0 {
                    out.push(PlannedEvent::Sleep { ms: delay / 2 });
                }
                prev = Some((x, y));
            }
            other => {
                let add_after = delay > 0
                    && matches!(
                        other,
                        PlannedEvent::MouseDown { .. } | PlannedEvent::MouseUp { .. } | PlannedEvent::Unicode { .. }
                    );
                out.push(other);
                if add_after {
                    out.push(PlannedEvent::Sleep { ms: delay });
                }
            }
        }
    }
    Ok(out)
}

/// Events for a pixel line. Element lines go through accessibility instead.
pub fn plan(line: &Line, map: &Mapping) -> Result<Vec<PlannedEvent>, String> {
    use PlannedEvent::*;
    let at = |x, y| map.to_global(x, y).map(|(x, y)| MouseMove { x, y });
    let click = |button: Button, n: u32| (0..n).flat_map(move |_| [MouseDown { button }, MouseUp { button }]);
    Ok(match line {
        Line::Move { x, y } => vec![at(*x, *y)?],
        Line::Click { x, y, button, count } => std::iter::once(at(*x, *y)?).chain(click(*button, *count)).collect(),
        Line::Double { x, y } => std::iter::once(at(*x, *y)?).chain(click(Button::Left, 2)).collect(),
        Line::Drag { x1, y1, x2, y2 } => vec![
            at(*x1, *y1)?,
            MouseDown { button: Button::Left },
            at(*x2, *y2)?,
            MouseUp { button: Button::Left },
        ],
        Line::Stroke { points } => {
            if points.len() < 2 {
                return Err("bad_command: drag_path needs at least 2 points".into());
            }
            let mut evs = Vec::with_capacity(points.len() + 2);
            let (x0, y0) = points[0];
            evs.push(at(x0, y0)?);
            evs.push(MouseDown { button: Button::Left });
            for &(x, y) in &points[1..] {
                evs.push(at(x, y)?);
            }
            evs.push(MouseUp { button: Button::Left });
            evs
        }
        Line::Scroll { x, y, dx, dy } => vec![at(*x, *y)?, Scroll { dx: *dx, dy: *dy }],
        Line::Type { text } => vec![Unicode { text: text.clone() }],
        Line::Press { keys } => keys
            .iter()
            .map(|k| KeyDown { key: k.clone() })
            .chain(keys.iter().rev().map(|k| KeyUp { key: k.clone() }))
            .collect(),
        Line::Hold { key } => vec![match mouse_button(key) {
            Some(button) => MouseDown { button },
            None => KeyDown { key: key.clone() },
        }],
        // `release all` lets go of what the input backend holds (session).
        Line::Release { key } if key == "all" => vec![],
        Line::Release { key } => vec![match mouse_button(key) {
            Some(button) => MouseUp { button },
            None => KeyUp { key: key.clone() },
        }],
        Line::Wait { ms } => vec![Sleep { ms: *ms }],
        Line::PressElement { .. }
        | Line::TypeElement { .. }
        | Line::FocusElement { .. }
        | Line::Open { .. }
        | Line::Close { .. }
        | Line::OpenUrl { .. }
        | Line::FocusWindow { .. }
        | Line::ArrangeWindow { .. }
        | Line::Media { .. }
        | Line::Draw { .. }
        | Line::NoInput { .. } => vec![],
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::lines::parse;

    const MAP: Mapping = Mapping {
        region: [100.0, 50.0, 640.0, 400.0],
        frame: [1280, 800],
    };

    #[test]
    fn maps_frame_pixels_into_the_region() {
        assert_eq!(MAP.to_global(0, 0).unwrap(), (100.25, 50.25));
        assert_eq!(MAP.to_global(1279, 799).unwrap(), (739.75, 449.75));
        assert!(MAP.to_global(1280, 0).is_err());
        assert!(MAP.to_global(-1, 0).is_err());
    }

    #[test]
    fn plans_clicks_combos_and_text() {
        let click = plan(&parse("click 640 360").unwrap(), &MAP).unwrap();
        assert_eq!(
            click.iter().map(ToString::to_string).collect::<Vec<_>>(),
            ["mouse_move 420.2 230.2", "mouse_down left", "mouse_up left"]
        );
        let combo = plan(&parse("press cmd+shift+t").unwrap(), &MAP).unwrap();
        assert_eq!(
            combo.iter().map(ToString::to_string).collect::<Vec<_>>(),
            [
                "key_down cmd",
                "key_down shift",
                "key_down t",
                "key_up t",
                "key_up shift",
                "key_up cmd"
            ]
        );
        // The plan never carries typed text into logs, only its length.
        let typed = plan(&parse(r#"type "secret words""#).unwrap(), &MAP).unwrap();
        assert_eq!(typed[0].to_string(), "unicode 12 chars");
        assert!(plan(&parse("click 5000 5").unwrap(), &MAP).is_err());
    }

    #[test]
    fn held_tracks_holds_and_releases_in_reverse() {
        let mut h = Held::default();
        for line in [
            "hold control",
            "hold shift",
            "press a",
            "hold mouse",
            "hold mouse right",
            "release mouse right",
        ] {
            for e in plan(&parse(line).unwrap(), &MAP).unwrap() {
                h.apply(&e);
            }
        }
        assert_eq!(h.names(), ["control", "shift", "mouse_left"]);
        assert!(
            plan(&parse("release all").unwrap(), &MAP).unwrap().is_empty(),
            "the session releases all"
        );
        assert_eq!(
            h.release_events(),
            vec![
                PlannedEvent::MouseUp { button: Button::Left },
                PlannedEvent::KeyUp { key: "shift".into() },
                PlannedEvent::KeyUp { key: "control".into() },
            ]
        );
        h.apply(&PlannedEvent::KeyUp { key: "control".into() });
        assert_eq!(h.keys(), ["shift"]);
        h.clear();
        assert!(h.is_empty() && h.release_events().is_empty());
    }

    #[test]
    fn plans_smooth_continuous_drag_kinematics() {
        let drag = parse("drag 100 100 500 300").unwrap();
        for (speed, min_moves) in [
            (ActionSpeed::Fast, 9),
            (ActionSpeed::Balanced, 13),
            (ActionSpeed::Deliberate, 19),
        ] {
            let evs = plan_with_speed(&drag, &MAP, speed, None).unwrap();
            let moves: Vec<_> = evs
                .iter()
                .filter(|e| matches!(e, PlannedEvent::MouseMove { .. }))
                .collect();
            assert!(moves.len() >= min_moves, "expected smooth drag moves for {speed:?}, got {}", moves.len());
            let down_idx = evs
                .iter()
                .position(|e| matches!(e, PlannedEvent::MouseDown { button: Button::Left }))
                .unwrap();
            let up_idx = evs
                .iter()
                .position(|e| matches!(e, PlannedEvent::MouseUp { button: Button::Left }))
                .unwrap();
            assert!(down_idx > 0 && up_idx > down_idx + 10);
        }
    }

    #[test]
    fn plans_continuous_stroke_polyline() {
        let stroke = parse("drag_path 100 200 300 100 500 200 100 200").unwrap();
        // Base plan emits MouseMove(p0), MouseDown(Left), remaining MouseMoves, MouseUp(Left).
        let base = plan(&stroke, &MAP).unwrap();
        assert_eq!(base.len(), 6);
        assert!(matches!(base[0], PlannedEvent::MouseMove { .. }));
        assert_eq!(base[1], PlannedEvent::MouseDown { button: Button::Left });
        assert!(matches!(base[2], PlannedEvent::MouseMove { .. }));
        assert!(matches!(base[3], PlannedEvent::MouseMove { .. }));
        assert!(matches!(base[4], PlannedEvent::MouseMove { .. }));
        assert_eq!(base[5], PlannedEvent::MouseUp { button: Button::Left });

        // plan_with_speed keeps left button held continuously across all segments with smooth steps.
        for (speed, expected_step_ms) in [
            (ActionSpeed::Fast, 4_u64),
            (ActionSpeed::Balanced, 7_u64),
            (ActionSpeed::Deliberate, 12_u64),
        ] {
            let evs = plan_with_speed(&stroke, &MAP, speed, None).unwrap();
            let downs: Vec<_> = evs
                .iter()
                .enumerate()
                .filter_map(|(i, e)| matches!(e, PlannedEvent::MouseDown { button: Button::Left }).then_some(i))
                .collect();
            let ups: Vec<_> = evs
                .iter()
                .enumerate()
                .filter_map(|(i, e)| matches!(e, PlannedEvent::MouseUp { button: Button::Left }).then_some(i))
                .collect();
            assert_eq!(downs.len(), 1, "brush must go down exactly once for {speed:?}");
            assert_eq!(ups.len(), 1, "brush must lift exactly once for {speed:?}");
            let down_idx = downs[0];
            let up_idx = ups[0];
            assert_eq!(evs[down_idx - 1], PlannedEvent::Sleep { ms: 25 });
            assert_eq!(evs[down_idx + 1], PlannedEvent::Sleep { ms: 30 });
            assert_eq!(evs[up_idx - 1], PlannedEvent::Sleep { ms: 35 });

            let move_count = evs[down_idx + 1..up_idx]
                .iter()
                .filter(|e| matches!(e, PlannedEvent::MouseMove { .. }))
                .count();
            assert!(
                move_count >= 6,
                "expected at least 2 interpolated moves per segment (3 segments), got {move_count}"
            );
            assert!(
                evs[down_idx + 2..up_idx - 1]
                    .iter()
                    .any(|e| *e == PlannedEvent::Sleep { ms: expected_step_ms }),
                "expected step cadence {expected_step_ms} ms for {speed:?}"
            );
        }

        // Out-of-frame vertex fails cleanly.
        assert!(plan(&parse("drag_path 10 10 5000 10").unwrap(), &MAP).is_err());
        assert!(plan_with_speed(&parse("drag_path 10 10 5000 10").unwrap(), &MAP, ActionSpeed::Fast, None).is_err());
    }
}
