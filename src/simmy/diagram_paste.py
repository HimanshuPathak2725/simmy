"""Zero-Pillow diagram & chart layout, Excalidraw/draw.io export, and crisp PNG renderer.

Pure Python stdlib + ``simmy.win_wic.RawImage`` (zero Pillow, zero unsigned
native binaries — 100% Windows 11 Smart App Control Enforce-mode compatible).

Supports:
1. Flowchart / Architecture diagrams (``nodes``, ``edges``, ``groups``,
   ``direction`` in ``"right" | "down" | "auto"``) with cycle-safe layered
   layout, wrapped labels, non-overlapping bounding boxes, group palette tints,
   and exact box/diamond perimeter arrow anchors.
2. Data Charts (``bar``, ``line``, ``pie``) with multi-series legends, axes,
   gridlines, and proportional slices.
3. Three clipboard/paste formats:
   - ``excalidraw``: valid ``excalidraw/clipboard`` JSON with editable
     ``rectangle`` / ``diamond`` / ``ellipse``, bound ``text``, and ``arrow``
     elements.
   - ``drawio``: strictly XML-escaped ``<mxGraphModel>`` XML (``html=0``).
   - ``png``: high-contrast PNG bytes rendered via ``simmy.win_wic.RawImage``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import textwrap
import xml.etree.ElementTree as ET
from collections import deque
from typing import Any

from .win_wic import RawImage

# ===========================================================================
# Palettes & Typography Metrics (RawImage 5x7 bitmap font)
# ===========================================================================

_BG_COLOR = "#F8FAFC"
_INK_COLOR = "#0F172A"
_MUTED_INK = "#475569"
_GRID_COLOR = "#E2E8F0"
_AXIS_COLOR = "#334155"
_EDGE_COLOR = "#334155"
_SHADOW_COLOR = "#E2E8F0"
_WHITE = "#FFFFFF"

_DEFAULT_NODE_PALETTE = ("#EFF6FF", "#2563EB", "#1E3A8A")  # (fill, stroke, text)

# Group palettes: (node_fill, node_stroke, node_text, group_bg, group_border)
_GROUP_PALETTES: tuple[tuple[str, str, str, str, str], ...] = (
    ("#EFF6FF", "#2563EB", "#1E3A8A", "#F0F7FF", "#93C5FD"),  # Blue
    ("#ECFDF5", "#059669", "#065F46", "#F0FDF9", "#6EE7B7"),  # Emerald
    ("#FEF3C7", "#D97706", "#92400E", "#FFFBEB", "#FCD34D"),  # Amber
    ("#F5F3FF", "#7C3AED", "#5B21B6", "#FAF5FF", "#C4B5FD"),  # Violet
    ("#FFF1F2", "#E11D48", "#9F1239", "#FFF5F6", "#FDA4AF"),  # Rose
    ("#ECFEFF", "#0891B2", "#155E75", "#F0FDFF", "#67E8F9"),  # Cyan
)

_CHART_PALETTE: tuple[str, ...] = (
    "#2563EB",  # Blue
    "#059669",  # Emerald
    "#D97706",  # Amber
    "#7C3AED",  # Violet
    "#E11D48",  # Rose
    "#0891B2",  # Cyan
    "#EA580C",  # Orange
    "#4F46E5",  # Indigo
)

_SUPPORTED_FORMATS: frozenset[str] = frozenset({"auto", "excalidraw", "drawio", "png"})
MAX_CANVAS_DIM = 4096
_XML10_ILLEGAL_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _sanitize_xml_text(text: Any) -> str:
    """Strip XML 1.0 illegal control characters so serialized XML always parses cleanly."""
    return _XML10_ILLEGAL_CTRL_RE.sub("", str(text if text is not None else ""))


def _measure_text(lines: list[str], scale: int = 2) -> tuple[int, int]:
    """Measure pixel (width, height) for ``RawImage.draw_text`` at *scale*."""
    if not lines:
        return (0, 0)
    sc = max(1, int(scale))
    max_chars = max((len(line) for line in lines), default=0)
    w = (max_chars * 6 - 1) * sc if max_chars > 0 else 0
    h = 7 * sc + (len(lines) - 1) * 9 * sc
    return (w, h)


def _wrap_label(text: str, width: int = 18) -> list[str]:
    raw = str(text or "").strip()
    if not raw:
        return [""]
    out: list[str] = []
    for paragraph in raw.splitlines():
        p = paragraph.strip()
        if not p:
            continue
        wrapped = textwrap.wrap(p, width=width, break_long_words=True, break_on_hyphens=True)
        out.extend(wrapped or [p])
    return out or [""]


def _stable_seed(key: str) -> int:
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


def _normalize_shape(raw: Any) -> str:
    s = str(raw or "box").strip().lower()
    if s in ("box", "rect", "rectangle", "square"):
        return "box"
    if s in ("round", "rounded", "pill", "ellipse", "circle", "oval", "stadium"):
        return "round"
    if s in ("diamond", "rhombus", "decision"):
        return "diamond"
    return "box"


def _anchor_on_shape(node: dict[str, Any], target_x: float, target_y: float) -> tuple[float, float]:
    """Compute the exact intersection of ray ``center -> target`` with a node's perimeter."""
    cx = float(node["cx"])
    cy = float(node["cy"])
    hw = max(1.0, float(node["w"]) / 2.0)
    hh = max(1.0, float(node["h"]) / 2.0)
    dx = target_x - cx
    dy = target_y - cy
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return (cx + hw, cy)

    shape = node.get("shape", "box")
    if shape == "diamond":
        denom = abs(dx) / hw + abs(dy) / hh
        scale = 1.0 / denom if denom > 1e-9 else 1.0
        return (cx + dx * scale, cy + dy * scale)

    # Rectangle / rounded rectangle AABB intersection
    tx = (hw / abs(dx)) if abs(dx) > 1e-9 else float("inf")
    ty = (hh / abs(dy)) if abs(dy) > 1e-9 else float("inf")
    t = min(tx, ty)
    return (cx + dx * t, cy + dy * t)


# ===========================================================================
# 1. Diagram & Chart Layout Engine
# ===========================================================================


def _layout_flowchart(spec: dict[str, Any]) -> dict[str, Any]:
    title = str(spec.get("title", "") or "").strip()
    raw_dir = str(spec.get("direction", "auto") or "auto").strip().lower()
    if raw_dir not in ("right", "down", "auto"):
        raise ValueError(f"Unsupported flowchart direction: {raw_dir!r}")

    raw_nodes = spec.get("nodes") or []
    raw_edges = spec.get("edges") or []
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        raise ValueError("Flowchart 'nodes' and 'edges' must be lists")

    # Preserve input order and auto-register any edge endpoints missing from nodes.
    node_order: list[str] = []
    node_specs: dict[str, dict[str, Any]] = {}
    for item in raw_nodes:
        if not isinstance(item, dict):
            raise ValueError("Each node entry must be a dict")
        nid = str(item.get("id", "")).strip()
        if not nid:
            raise ValueError("Each node must have a non-empty 'id'")
        if nid not in node_specs:
            node_order.append(nid)
        node_specs[nid] = {
            "id": nid,
            "label": str(item.get("label", nid)),
            "shape": _normalize_shape(item.get("shape", "box")),
            "group": str(item.get("group", "")).strip() or None,
        }

    norm_edges: list[dict[str, str]] = []
    for edge in raw_edges:
        if not isinstance(edge, dict):
            raise ValueError("Each edge entry must be a dict")
        src = str(edge.get("from", edge.get("source", ""))).strip()
        dst = str(edge.get("to", edge.get("target", ""))).strip()
        if not src or not dst:
            raise ValueError("Each edge must specify non-empty 'from' and 'to'")
        for endpoint in (src, dst):
            if endpoint not in node_specs:
                node_order.append(endpoint)
                node_specs[endpoint] = {
                    "id": endpoint,
                    "label": endpoint,
                    "shape": "box",
                    "group": None,
                }
        norm_edges.append(
            {
                "from": src,
                "to": dst,
                "label": str(edge.get("label", "") or "").strip(),
            }
        )

    if not node_order:
        raise ValueError("Diagram spec requires at least one node or a chart")

    # Assign group palettes deterministically.
    group_names: list[str] = []
    group_palette_map: dict[str, tuple[str, str, str, str, str]] = {}
    for nid in node_order:
        grp = node_specs[nid]["group"]
        if grp and grp not in group_palette_map:
            group_palette_map[grp] = _GROUP_PALETTES[len(group_names) % len(_GROUP_PALETTES)]
            group_names.append(grp)

    # Topological layering (Kahn's longest-path with cycle fallback).
    adj: dict[str, list[str]] = {nid: [] for nid in node_order}
    indeg: dict[str, int] = {nid: 0 for nid in node_order}
    for e in norm_edges:
        u, v = e["from"], e["to"]
        if u == v:
            continue
        adj[u].append(v)
        indeg[v] += 1

    layer_of: dict[str, int] = {}
    q: deque[str] = deque(nid for nid in node_order if indeg[nid] == 0)
    for nid in q:
        layer_of[nid] = 0

    visited: set[str] = set()
    while q:
        u = q.popleft()
        if u in visited:
            continue
        visited.add(u)
        u_layer = layer_of[u]
        for v in adj[u]:
            layer_of[v] = max(layer_of.get(v, 0), u_layer + 1)
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)

    # Handle cycles deterministically by original node order.
    if len(visited) < len(node_order):
        next_layer = (max(layer_of.values()) + 1) if layer_of else 0
        for nid in node_order:
            if nid not in visited:
                layer_of[nid] = layer_of.get(nid, next_layer)
                for v in adj[nid]:
                    if v not in visited and v != nid:
                        layer_of[v] = max(layer_of.get(v, 0), layer_of[nid] + 1)

    max_layer = max(layer_of.values(), default=0)
    raw_layers: list[list[str]] = [[] for _ in range(max_layer + 1)]
    for nid in node_order:
        raw_layers[layer_of[nid]].append(nid)

    # Wrap excessively tall disconnected layers into clean grid sub-layers.
    max_per_layer = 4
    layers: list[list[str]] = []
    for col in raw_layers:
        if not col:
            continue
        # Keep nodes of the same group contiguous within a layer.
        col_sorted = sorted(
            col,
            key=lambda n: (
                group_names.index(node_specs[n]["group"])
                if node_specs[n]["group"] in group_names
                else len(group_names),
                node_order.index(n),
            ),
        )
        for chunk_start in range(0, len(col_sorted), max_per_layer):
            layers.append(col_sorted[chunk_start : chunk_start + max_per_layer])

    resolved_dir = raw_dir
    if resolved_dir == "auto":
        resolved_dir = "right" if len(layers) <= 5 and len(node_order) <= 8 else "down"

    # Measure node sizes based on wrapped labels.
    node_dims: dict[str, tuple[int, int, list[str]]] = {}
    for nid in node_order:
        ns = node_specs[nid]
        lines = _wrap_label(ns["label"], width=18)
        tw, th = _measure_text(lines, scale=2)
        if ns["shape"] == "diamond":
            w = max(168, int(tw * 1.45) + 48)
            h = max(92, int(th * 1.55) + 44)
        else:
            w = max(144, tw + 36)
            h = max(62, th + 28)
        node_dims[nid] = (w, h, lines)

    margin_x = 48
    margin_top = 44 + (44 if title else 0)
    margin_bottom = 48
    h_gap = 76
    v_gap = 56
    has_groups = bool(group_names)
    if has_groups:
        margin_x += 16
        margin_top += 20
        margin_bottom += 16

    coords: dict[str, tuple[int, int, int, int, int]] = {}
    if resolved_dir == "right":
        col_widths = [max(node_dims[nid][0] for nid in col) for col in layers]
        col_heights = [sum(node_dims[nid][1] for nid in col) + v_gap * max(0, len(col) - 1) for col in layers]
        max_col_h = max(col_heights, default=0)
        cur_x = margin_x
        for l_idx, col in enumerate(layers):
            col_w = col_widths[l_idx]
            col_h = col_heights[l_idx]
            cur_y = margin_top + (max_col_h - col_h) // 2
            for nid in col:
                nw, nh, _ = node_dims[nid]
                nx = cur_x + (col_w - nw) // 2
                coords[nid] = (nx, cur_y, nw, nh, l_idx)
                cur_y += nh + v_gap
            cur_x += col_w + h_gap
        canvas_w = max(420, cur_x - h_gap + margin_x)
        canvas_h = max(240, margin_top + max_col_h + margin_bottom)
    else:
        row_heights = [max(node_dims[nid][1] for nid in row) for row in layers]
        row_widths = [sum(node_dims[nid][0] for nid in row) + h_gap * max(0, len(row) - 1) for row in layers]
        max_row_w = max(row_widths, default=0)
        cur_y = margin_top
        for l_idx, row in enumerate(layers):
            row_h = row_heights[l_idx]
            row_w = row_widths[l_idx]
            cur_x = margin_x + (max_row_w - row_w) // 2
            for nid in row:
                nw, nh, _ = node_dims[nid]
                ny = cur_y + (row_h - nh) // 2
                coords[nid] = (cur_x, ny, nw, nh, l_idx)
                cur_x += nw + h_gap
            cur_y += row_h + v_gap
        canvas_w = max(420, margin_x + max_row_w + margin_x)
        canvas_h = max(240, cur_y - v_gap + margin_bottom)

    # Ensure title fits within canvas width.
    if title:
        title_w, _ = _measure_text([title], scale=2)
        if title_w + 64 > canvas_w:
            shift_x = (title_w + 64 - canvas_w) // 2
            canvas_w = title_w + 64
            for nid in coords:
                x, y, nw, nh, l_idx = coords[nid]
                coords[nid] = (x + shift_x, y, nw, nh, l_idx)

    nodes_out: list[dict[str, Any]] = []
    node_map: dict[str, dict[str, Any]] = {}
    for nid in node_order:
        ns = node_specs[nid]
        x, y, nw, nh, l_idx = coords[nid]
        _, _, lines = node_dims[nid]
        grp = ns["group"]
        if grp and grp in group_palette_map:
            fill_hex, stroke_hex, text_hex, _, _ = group_palette_map[grp]
        else:
            fill_hex, stroke_hex, text_hex = _DEFAULT_NODE_PALETTE
        entry = {
            "id": nid,
            "label": ns["label"],
            "wrapped_lines": lines,
            "shape": ns["shape"],
            "group": grp,
            "x": x,
            "y": y,
            "w": nw,
            "h": nh,
            "cx": round(x + nw / 2.0, 2),
            "cy": round(y + nh / 2.0, 2),
            "fill": fill_hex,
            "stroke": stroke_hex,
            "text_color": text_hex,
            "layer": l_idx,
        }
        nodes_out.append(entry)
        node_map[nid] = entry

    # Compute group bounding boxes.
    groups_out: list[dict[str, Any]] = []
    for grp in group_names:
        members = [n for n in nodes_out if n["group"] == grp]
        if not members:
            continue
        pad_x = 18
        pad_top = 30
        pad_bot = 16
        gx0 = min(n["x"] for n in members) - pad_x
        gy0 = min(n["y"] for n in members) - pad_top
        gx1 = max(n["x"] + n["w"] for n in members) + pad_x
        gy1 = max(n["y"] + n["h"] for n in members) + pad_bot
        _, _, text_hex, bg_hex, border_hex = group_palette_map[grp]
        groups_out.append(
            {
                "name": grp,
                "x": max(8, gx0),
                "y": max(8, gy0),
                "w": gx1 - max(8, gx0),
                "h": gy1 - max(8, gy0),
                "fill": bg_hex,
                "stroke": border_hex,
                "text_color": text_hex,
            }
        )

    # Compute box-edge arrow anchor points for every edge.
    edges_out: list[dict[str, Any]] = []
    for idx, edge in enumerate(norm_edges):
        src_n = node_map[edge["from"]]
        dst_n = node_map[edge["to"]]
        if edge["from"] == edge["to"]:
            # Clean self-loop outside top-right edge.
            sx = float(src_n["x"] + src_n["w"])
            sy = float(src_n["cy"])
            ex = float(src_n["cx"])
            ey = float(src_n["y"])
            pts = [
                [round(sx, 2), round(sy, 2)],
                [round(sx + 28.0, 2), round(sy, 2)],
                [round(sx + 28.0, 2), round(ey - 24.0, 2)],
                [round(ex, 2), round(ey - 24.0, 2)],
                [round(ex, 2), round(ey, 2)],
            ]
            start_pt, end_pt = pts[0], pts[-1]
        else:
            # Forward adjacent-layer edges use clean center-to-center perimeter intersections.
            sx, sy = _anchor_on_shape(src_n, float(dst_n["cx"]), float(dst_n["cy"]))
            ex, ey = _anchor_on_shape(dst_n, float(src_n["cx"]), float(src_n["cy"]))
            start_pt = [round(sx, 2), round(sy, 2)]
            end_pt = [round(ex, 2), round(ey, 2)]
            if dst_n["layer"] < src_n["layer"]:
                # Back-edge: gentle arc below or to the side so it does not collide with forward arrows.
                mx = round((sx + ex) / 2.0, 2)
                my = round(max(src_n["y"] + src_n["h"], dst_n["y"] + dst_n["h"]) + 28.0, 2)
                if my + 24 > canvas_h:
                    canvas_h = int(my + 36)
                pts = [start_pt, [mx, my], end_pt]
            else:
                pts = [start_pt, end_pt]

        edges_out.append(
            {
                "id": f"e{idx + 1}",
                "from": edge["from"],
                "to": edge["to"],
                "label": edge["label"],
                "start": start_pt,
                "end": end_pt,
                "points": pts,
            }
        )

    return {
        "kind": "flowchart",
        "title": title,
        "direction": resolved_dir,
        "width": int(canvas_w),
        "height": int(canvas_h),
        "nodes": nodes_out,
        "edges": edges_out,
        "groups": groups_out,
    }


def _layout_chart(spec: dict[str, Any]) -> dict[str, Any]:
    chart = spec.get("chart")
    if not isinstance(chart, dict):
        raise ValueError("'chart' must be a dict")
    chart_type = str(chart.get("type", "")).strip().lower()
    if chart_type not in ("bar", "line", "pie"):
        raise ValueError(f"Unsupported chart type: {chart_type!r}")

    title = str(spec.get("title") or chart.get("title") or "").strip()
    y_label = str(chart.get("y_label", "") or "").strip()
    labels = [str(lb) for lb in (chart.get("labels") or [])]
    raw_series = chart.get("series") or []
    if not isinstance(raw_series, list) or not raw_series:
        raise ValueError("Chart requires at least one series")

    series_out: list[dict[str, Any]] = []
    max_len = len(labels)
    for idx, item in enumerate(raw_series):
        if not isinstance(item, dict):
            raise ValueError("Each chart series entry must be a dict")
        sname = str(item.get("name", f"Series {idx + 1}"))
        raw_vals = item.get("values") or []
        if not isinstance(raw_vals, list) or not raw_vals:
            raise ValueError(f"Chart series {sname!r} has no values")
        vals: list[float] = []
        for raw_v in raw_vals:
            v = float(raw_v)
            if not math.isfinite(v):
                raise ValueError(f"Chart series {sname!r} contains non-finite value: {raw_v!r}")
            vals.append(v)
        max_len = max(max_len, len(vals))
        series_out.append(
            {
                "name": sname,
                "values": vals,
                "color": _CHART_PALETTE[idx % len(_CHART_PALETTE)],
            }
        )

    if not labels:
        labels = [str(i + 1) for i in range(max_len)]
    elif len(labels) < max_len:
        labels.extend(str(i + 1) for i in range(len(labels), max_len))

    canvas_w = max(720, 180 + len(labels) * 90) if chart_type in ("bar", "line") else 720
    canvas_w = min(canvas_w, 1280)
    canvas_h = 460

    plot_x0 = 96 if not y_label else 124
    plot_y0 = 76 if title else 44
    legend_h = 34 if (chart_type in ("bar", "line") and len(series_out) > 1) else 0
    plot_y0 += legend_h
    plot_x1 = canvas_w - 48
    plot_y1 = canvas_h - 74

    chart_data: dict[str, Any] = {
        "type": chart_type,
        "labels": labels,
        "series": series_out,
        "y_label": y_label,
        "plot_rect": [plot_x0, plot_y0, plot_x1, plot_y1],
    }

    if chart_type in ("bar", "line"):
        all_vals = [v for s in series_out for v in s["values"]]
        min_v = min(0.0, min(all_vals))
        max_v = max(0.0, max(all_vals))
        if max_v <= min_v:
            max_v = min_v + 1.0
        span = max_v - min_v
        y_max = max_v if max_v == 0.0 else max_v + span * 0.12
        y_min = min_v if min_v == 0.0 else min_v - span * 0.08
        tick_count = 5
        ticks = [round(y_min + (y_max - y_min) * i / (tick_count - 1), 2) for i in range(tick_count)]
        chart_data["y_min"] = y_min
        chart_data["y_max"] = y_max
        chart_data["y_ticks"] = ticks

        plot_w = max(1, plot_x1 - plot_x0)
        plot_h = max(1, plot_y1 - plot_y0)

        def _val_to_y(val: float) -> int:
            frac = (val - y_min) / (y_max - y_min)
            return int(round(plot_y1 - frac * plot_h))

        zero_y = _val_to_y(0.0) if y_min <= 0.0 <= y_max else plot_y1
        chart_data["zero_y"] = zero_y

        if chart_type == "bar":
            n_cats = max(1, len(labels))
            n_ser = len(series_out)
            cat_w = plot_w / n_cats
            group_w = cat_w * 0.72
            bar_w = max(6.0, group_w / n_ser - 4.0)
            bars: list[dict[str, Any]] = []
            for c_idx in range(n_cats):
                gx = plot_x0 + c_idx * cat_w + (cat_w - group_w) / 2.0
                for s_idx, ser in enumerate(series_out):
                    if c_idx >= len(ser["values"]):
                        continue
                    v = ser["values"][c_idx]
                    bx0 = int(round(gx + s_idx * (group_w / n_ser) + 2.0))
                    bx1 = int(round(bx0 + bar_w))
                    vy = _val_to_y(v)
                    by0, by1 = (vy, zero_y) if vy <= zero_y else (zero_y, vy)
                    bars.append(
                        {
                            "series": ser["name"],
                            "label": labels[c_idx],
                            "value": v,
                            "color": ser["color"],
                            "x0": bx0,
                            "y0": by0,
                            "x1": max(bx0 + 2, bx1),
                            "y1": max(by0 + 1, by1),
                        }
                    )
            chart_data["bars"] = bars
        else:
            n_cats = max(1, len(labels))
            lines_geo: list[dict[str, Any]] = []
            for ser in series_out:
                pts: list[list[int]] = []
                for c_idx, v in enumerate(ser["values"]):
                    if n_cats == 1:
                        px = (plot_x0 + plot_x1) // 2
                    else:
                        px = int(round(plot_x0 + (c_idx + 0.5) * (plot_w / n_cats)))
                    py = _val_to_y(v)
                    pts.append([px, py])
                lines_geo.append(
                    {
                        "series": ser["name"],
                        "color": ser["color"],
                        "points": pts,
                    }
                )
            chart_data["lines"] = lines_geo
    else:
        # Pie chart uses the first series values matched against labels.
        vals = [max(0.0, v) for v in series_out[0]["values"]]
        total = sum(vals)
        cx = 220
        cy = (plot_y0 + plot_y1) // 2 + 6
        radius = min(145, (plot_y1 - plot_y0) // 2 - 8)
        slices: list[dict[str, Any]] = []
        angle = -math.pi / 2.0
        for idx, v in enumerate(vals):
            frac = (v / total) if total > 0 else 0.0
            sweep = frac * 2.0 * math.pi
            slices.append(
                {
                    "label": labels[idx] if idx < len(labels) else f"Item {idx + 1}",
                    "value": v,
                    "pct": round(frac * 100.0, 1),
                    "color": _CHART_PALETTE[idx % len(_CHART_PALETTE)],
                    "start_rad": angle,
                    "end_rad": angle + sweep,
                }
            )
            angle += sweep
        chart_data["pie"] = {
            "cx": cx,
            "cy": cy,
            "radius": radius,
            "total": total,
            "slices": slices,
        }

    return {
        "kind": "chart",
        "chart_type": chart_type,
        "title": title,
        "width": canvas_w,
        "height": canvas_h,
        "chart": chart_data,
        "nodes": [],
        "edges": [],
        "groups": [],
    }


def layout_diagram(spec: dict[str, Any]) -> dict[str, Any]:
    """Compute non-overlapping layout coordinates for a flowchart or data chart."""
    if not isinstance(spec, dict):
        raise ValueError("Diagram spec must be a dict")
    if "chart" in spec and spec["chart"] is not None:
        return _layout_chart(spec)
    return _layout_flowchart(spec)


# ===========================================================================
# 2. Excalidraw Clipboard JSON Exporter
# ===========================================================================


def _excalidraw_base(
    elem_id: str,
    elem_type: str,
    x: float,
    y: float,
    width: float,
    height: float,
    *,
    stroke: str = _INK_COLOR,
    bg: str = "transparent",
    stroke_style: str = "solid",
    roundness: dict[str, Any] | None = None,
) -> dict[str, Any]:
    seed = _stable_seed(elem_id)
    return {
        "id": elem_id,
        "type": elem_type,
        "x": round(x, 2),
        "y": round(y, 2),
        "width": round(width, 2),
        "height": round(height, 2),
        "angle": 0,
        "strokeColor": stroke,
        "backgroundColor": bg,
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": stroke_style,
        "roughness": 1,
        "opacity": 100,
        "groupIds": [],
        "frameId": None,
        "roundness": roundness,
        "seed": seed,
        "version": 1,
        "versionNonce": (seed ^ 0x5A5A5A5A) & 0x7FFFFFFF,
        "isDeleted": False,
        "boundElements": [],
        "updated": 1,
        "link": None,
        "locked": False,
    }


def _excalidraw_text(
    elem_id: str,
    text: str,
    x: float,
    y: float,
    width: float,
    height: float,
    *,
    color: str = _INK_COLOR,
    font_size: int = 16,
    container_id: str | None = None,
    align: str = "center",
) -> dict[str, Any]:
    el = _excalidraw_base(elem_id, "text", x, y, width, height, stroke=color, bg="transparent")
    el.update(
        {
            "text": text,
            "originalText": text,
            "fontSize": font_size,
            "fontFamily": 1,
            "textAlign": align,
            "verticalAlign": "middle" if container_id else "top",
            "containerId": container_id,
            "lineHeight": 1.25,
            "autoResize": True,
        }
    )
    return el


def _excalidraw_line(
    elem_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    points: list[list[float]] | list[list[int]],
    *,
    stroke: str = _AXIS_COLOR,
) -> dict[str, Any]:
    el = _excalidraw_base(elem_id, "line", x, y, width, height, stroke=stroke)
    el.update(
        {
            "points": points,
            "lastCommittedPoint": None,
            "startBinding": None,
            "endBinding": None,
            "startArrowhead": None,
            "endArrowhead": None,
        }
    )
    return el


def to_excalidraw_json(laid_out: dict[str, Any]) -> str:
    """Serialize a laid-out diagram or chart into ``excalidraw/clipboard`` JSON."""
    elements: list[dict[str, Any]] = []
    title = str(laid_out.get("title", "") or "").strip()
    canvas_w = float(laid_out.get("width", 720))

    if title:
        tw = min(canvas_w - 40, max(180.0, len(title) * 14.0))
        elements.append(
            _excalidraw_text(
                "simmy_title",
                title,
                (canvas_w - tw) / 2.0,
                16.0,
                tw,
                30.0,
                color=_INK_COLOR,
                font_size=22,
            )
        )

    if laid_out.get("kind") == "chart":
        chart = laid_out["chart"]
        px0, py0, px1, py1 = chart["plot_rect"]
        ctype = chart["type"]
        if ctype in ("bar", "line"):
            # Axes
            y_axis = _excalidraw_line("axis_y", px0, py0, 0.0, py1 - py0, [[0, 0], [0, py1 - py0]], stroke=_AXIS_COLOR)
            x_axis = _excalidraw_line("axis_x", px0, py1, px1 - px0, 0.0, [[0, 0], [px1 - px0, 0]], stroke=_AXIS_COLOR)
            elements.extend([y_axis, x_axis])
            if ctype == "bar":
                for idx, bar in enumerate(chart.get("bars", [])):
                    elements.append(
                        _excalidraw_base(
                            f"bar_{idx}",
                            "rectangle",
                            bar["x0"],
                            bar["y0"],
                            bar["x1"] - bar["x0"],
                            bar["y1"] - bar["y0"],
                            stroke=_INK_COLOR,
                            bg=bar["color"],
                        )
                    )
            else:
                for s_idx, line in enumerate(chart.get("lines", [])):
                    pts = line["points"]
                    if len(pts) < 2:
                        continue
                    ox, oy = pts[0]
                    rel_pts = [[p[0] - ox, p[1] - oy] for p in pts]
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    elements.append(
                        _excalidraw_line(
                            f"line_{s_idx}",
                            ox,
                            oy,
                            max(xs) - min(xs),
                            max(ys) - min(ys),
                            rel_pts,
                            stroke=line["color"],
                        )
                    )
        else:
            pie = chart["pie"]
            cx, cy, r = pie["cx"], pie["cy"], pie["radius"]
            elements.append(
                _excalidraw_base(
                    "pie_circle",
                    "ellipse",
                    cx - r,
                    cy - r,
                    r * 2,
                    r * 2,
                    stroke=_AXIS_COLOR,
                    bg=_WHITE,
                )
            )
            for idx, sl in enumerate(pie.get("slices", [])):
                ly = py0 + 20 + idx * 34
                elements.append(
                    _excalidraw_base(
                        f"pie_swatch_{idx}",
                        "rectangle",
                        cx + r + 48,
                        ly,
                        18,
                        18,
                        stroke=_INK_COLOR,
                        bg=sl["color"],
                    )
                )
                elements.append(
                    _excalidraw_text(
                        f"pie_lbl_{idx}",
                        f"{sl['label']} ({sl['pct']}%)",
                        cx + r + 76,
                        ly - 2,
                        220,
                        22,
                        align="left",
                    )
                )
        payload = {"type": "excalidraw/clipboard", "elements": elements, "files": {}}
        return json.dumps(payload, indent=2)

    # Flowchart mode
    for idx, grp in enumerate(laid_out.get("groups", [])):
        gid = f"grp_{idx + 1}"
        elements.append(
            _excalidraw_base(
                gid,
                "rectangle",
                grp["x"],
                grp["y"],
                grp["w"],
                grp["h"],
                stroke=grp["stroke"],
                bg=grp["fill"],
                stroke_style="dashed",
                roundness={"type": 3},
            )
        )
        elements.append(
            _excalidraw_text(
                f"{gid}_lbl",
                grp["name"],
                grp["x"] + 12,
                grp["y"] + 6,
                max(80.0, grp["w"] - 24),
                20.0,
                color=grp["text_color"],
                font_size=14,
                align="left",
            )
        )

    shape_elem_by_node: dict[str, dict[str, Any]] = {}
    for node in laid_out.get("nodes", []):
        nid = node["id"]
        shape_id = f"node_{nid}"
        txt_id = f"text_{nid}"
        shape_kind = node["shape"]
        if shape_kind == "diamond":
            ex_type = "diamond"
            roundness = {"type": 2}
        elif shape_kind == "round":
            ex_type = "ellipse"
            roundness = None
        else:
            ex_type = "rectangle"
            roundness = {"type": 3}

        shape_el = _excalidraw_base(
            shape_id,
            ex_type,
            node["x"],
            node["y"],
            node["w"],
            node["h"],
            stroke=node["stroke"],
            bg=node["fill"],
            roundness=roundness,
        )
        label_str = "\n".join(node["wrapped_lines"])
        txt_el = _excalidraw_text(
            txt_id,
            label_str,
            node["x"] + 8,
            node["y"] + 8,
            max(20.0, node["w"] - 16),
            max(20.0, node["h"] - 16),
            color=node["text_color"],
            font_size=16,
            container_id=shape_id,
        )
        shape_el["boundElements"].append({"id": txt_id, "type": "text"})
        shape_elem_by_node[nid] = shape_el
        elements.append(shape_el)
        elements.append(txt_el)

    for edge in laid_out.get("edges", []):
        arrow_id = f"arrow_{edge['id']}"
        pts = edge["points"]
        sx, sy = pts[0]
        rel_pts = [[round(p[0] - sx, 2), round(p[1] - sy, 2)] for p in pts]
        xs = [p[0] for p in rel_pts]
        ys = [p[1] for p in rel_pts]
        aw = max(1.0, max(xs) - min(xs))
        ah = max(1.0, max(ys) - min(ys))

        src_el = shape_elem_by_node.get(edge["from"])
        dst_el = shape_elem_by_node.get(edge["to"])
        arrow_el = _excalidraw_base(arrow_id, "arrow", sx, sy, aw, ah, stroke=_EDGE_COLOR, roundness={"type": 2})
        arrow_el.update(
            {
                "points": rel_pts,
                "lastCommittedPoint": None,
                "startBinding": {"elementId": src_el["id"], "focus": 0, "gap": 4} if src_el else None,
                "endBinding": {"elementId": dst_el["id"], "focus": 0, "gap": 4} if dst_el else None,
                "startArrowhead": None,
                "endArrowhead": "arrow",
            }
        )
        if src_el is not None:
            src_el["boundElements"].append({"id": arrow_id, "type": "arrow"})
        if dst_el is not None and dst_el is not src_el:
            dst_el["boundElements"].append({"id": arrow_id, "type": "arrow"})
        elements.append(arrow_el)

        elabel = edge.get("label", "")
        if elabel:
            lbl_id = f"arrow_lbl_{edge['id']}"
            mid = (
                pts[len(pts) // 2]
                if len(pts) >= 3
                else [(pts[0][0] + pts[-1][0]) / 2.0, (pts[0][1] + pts[-1][1]) / 2.0]
            )
            lw = max(48.0, len(elabel) * 9.5)
            lbl_el = _excalidraw_text(
                lbl_id,
                elabel,
                mid[0] - lw / 2.0,
                mid[1] - 11.0,
                lw,
                22.0,
                color=_MUTED_INK,
                font_size=13,
                container_id=arrow_id,
            )
            arrow_el["boundElements"].append({"id": lbl_id, "type": "text"})
            elements.append(lbl_el)

    payload = {
        "type": "excalidraw/clipboard",
        "elements": elements,
        "files": {},
    }
    return json.dumps(payload, indent=2)


# ===========================================================================
# 3. draw.io mxGraphModel XML Exporter
# ===========================================================================


def to_drawio_xml(laid_out: dict[str, Any]) -> str:
    """Serialize a laid-out diagram or chart into strictly escaped draw.io ``mxGraphModel`` XML."""
    model = ET.Element(
        "mxGraphModel",
        {
            "dx": "1000",
            "dy": "600",
            "grid": "1",
            "gridSize": "10",
            "guides": "1",
            "tooltips": "1",
            "connect": "1",
            "arrows": "1",
            "fold": "1",
            "page": "1",
            "pageScale": "1",
            "pageWidth": str(int(laid_out.get("width", 800))),
            "pageHeight": str(int(laid_out.get("height", 600))),
        },
    )
    root = ET.SubElement(model, "root")
    ET.SubElement(root, "mxCell", {"id": "0"})
    ET.SubElement(root, "mxCell", {"id": "1", "parent": "0"})

    next_id = 2

    def _alloc_id() -> str:
        nonlocal next_id
        cid = str(next_id)
        next_id += 1
        return cid

    title = _sanitize_xml_text(laid_out.get("title", "") or "").strip()
    if title:
        tw = min(int(laid_out.get("width", 720)) - 40, max(200, len(title) * 14))
        tx = (int(laid_out.get("width", 720)) - tw) // 2
        cell = ET.SubElement(
            root,
            "mxCell",
            {
                "id": _alloc_id(),
                "value": title,
                "style": f"text;html=0;align=center;verticalAlign=middle;fontStyle=1;fontSize=16;fontColor={_INK_COLOR};",
                "vertex": "1",
                "parent": "1",
            },
        )
        ET.SubElement(
            cell,
            "mxGeometry",
            {"x": str(tx), "y": "12", "width": str(tw), "height": "30", "as": "geometry"},
        )

    if laid_out.get("kind") == "chart":
        chart = laid_out["chart"]
        ctype = chart["type"]
        if ctype == "bar":
            for bar in chart.get("bars", []):
                cell = ET.SubElement(
                    root,
                    "mxCell",
                    {
                        "id": _alloc_id(),
                        "value": _sanitize_xml_text(f"{bar['label']}: {bar['value']}"),
                        "style": f"rounded=0;whiteSpace=wrap;html=0;fillColor={bar['color']};strokeColor={_INK_COLOR};fontColor={_WHITE};",
                        "vertex": "1",
                        "parent": "1",
                    },
                )
                ET.SubElement(
                    cell,
                    "mxGeometry",
                    {
                        "x": str(bar["x0"]),
                        "y": str(bar["y0"]),
                        "width": str(bar["x1"] - bar["x0"]),
                        "height": str(bar["y1"] - bar["y0"]),
                        "as": "geometry",
                    },
                )
        elif ctype == "line":
            for line in chart.get("lines", []):
                prev_id: str | None = None
                for p_idx, pt in enumerate(line["points"]):
                    cid = _alloc_id()
                    lbl = _sanitize_xml_text(chart["labels"][p_idx] if p_idx < len(chart["labels"]) else str(p_idx + 1))
                    cell = ET.SubElement(
                        root,
                        "mxCell",
                        {
                            "id": cid,
                            "value": lbl,
                            "style": f"ellipse;whiteSpace=wrap;html=0;fillColor={line['color']};strokeColor={_INK_COLOR};fontColor={_WHITE};",
                            "vertex": "1",
                            "parent": "1",
                        },
                    )
                    ET.SubElement(
                        cell,
                        "mxGeometry",
                        {"x": str(pt[0] - 12), "y": str(pt[1] - 12), "width": "24", "height": "24", "as": "geometry"},
                    )
                    if prev_id is not None:
                        ecell = ET.SubElement(
                            root,
                            "mxCell",
                            {
                                "id": _alloc_id(),
                                "value": "",
                                "style": f"endArrow=none;html=0;strokeColor={line['color']};strokeWidth=2;",
                                "edge": "1",
                                "parent": "1",
                                "source": prev_id,
                                "target": cid,
                            },
                        )
                        ET.SubElement(ecell, "mxGeometry", {"relative": "1", "as": "geometry"})
                    prev_id = cid
        else:
            pie = chart["pie"]
            for idx, sl in enumerate(pie.get("slices", [])):
                cell = ET.SubElement(
                    root,
                    "mxCell",
                    {
                        "id": _alloc_id(),
                        "value": _sanitize_xml_text(f"{sl['label']} ({sl['pct']}%)"),
                        "style": f"rounded=1;whiteSpace=wrap;html=0;fillColor={sl['color']};strokeColor={_INK_COLOR};fontColor={_WHITE};",
                        "vertex": "1",
                        "parent": "1",
                    },
                )
                ET.SubElement(
                    cell,
                    "mxGeometry",
                    {"x": "40", "y": str(70 + idx * 44), "width": "260", "height": "34", "as": "geometry"},
                )
        return ET.tostring(model, encoding="unicode")

    # Flowchart mode
    for grp in laid_out.get("groups", []):
        cell = ET.SubElement(
            root,
            "mxCell",
            {
                "id": _alloc_id(),
                "value": _sanitize_xml_text(grp["name"]),
                "style": (
                    f"rounded=1;whiteSpace=wrap;html=0;dashed=1;verticalAlign=top;align=left;spacingLeft=8;"
                    f"fillColor={grp['fill']};strokeColor={grp['stroke']};fontColor={grp['text_color']};"
                ),
                "vertex": "1",
                "parent": "1",
            },
        )
        ET.SubElement(
            cell,
            "mxGeometry",
            {
                "x": str(grp["x"]),
                "y": str(grp["y"]),
                "width": str(grp["w"]),
                "height": str(grp["h"]),
                "as": "geometry",
            },
        )

    node_cell_ids: dict[str, str] = {}
    for node in laid_out.get("nodes", []):
        cid = _alloc_id()
        node_cell_ids[node["id"]] = cid
        shape = node["shape"]
        if shape == "diamond":
            base_style = "rhombus;whiteSpace=wrap;html=0;"
        elif shape == "round":
            base_style = "rounded=1;arcSize=50;whiteSpace=wrap;html=0;"
        else:
            base_style = "rounded=0;whiteSpace=wrap;html=0;"
        style = f"{base_style}fillColor={node['fill']};strokeColor={node['stroke']};fontColor={node['text_color']};"
        cell = ET.SubElement(
            root,
            "mxCell",
            {
                "id": cid,
                "value": _sanitize_xml_text(node["label"]),
                "style": style,
                "vertex": "1",
                "parent": "1",
            },
        )
        ET.SubElement(
            cell,
            "mxGeometry",
            {
                "x": str(node["x"]),
                "y": str(node["y"]),
                "width": str(node["w"]),
                "height": str(node["h"]),
                "as": "geometry",
            },
        )

    for edge in laid_out.get("edges", []):
        src_cid = node_cell_ids.get(edge["from"])
        dst_cid = node_cell_ids.get(edge["to"])
        if not src_cid or not dst_cid:
            continue
        ecell = ET.SubElement(
            root,
            "mxCell",
            {
                "id": _alloc_id(),
                "value": _sanitize_xml_text(edge.get("label", "")),
                "style": (
                    f"edgeStyle=orthogonalEdgeStyle;rounded=0;orthogonalLoop=1;jettySize=auto;"
                    f"html=0;endArrow=classic;strokeColor={_EDGE_COLOR};fontColor={_MUTED_INK};"
                ),
                "edge": "1",
                "parent": "1",
                "source": src_cid,
                "target": dst_cid,
            },
        )
        ET.SubElement(ecell, "mxGeometry", {"relative": "1", "as": "geometry"})

    return ET.tostring(model, encoding="unicode")


# ===========================================================================
# 4. Crisp Pure-Python PNG Renderer (via simmy.win_wic.RawImage)
# ===========================================================================


def _fill_rounded_rect(img: RawImage, x0: int, y0: int, x1: int, y1: int, radius: int, color: str) -> None:
    r = max(0, min(radius, (x1 - x0) // 2, (y1 - y0) // 2))
    if r <= 0:
        img.fill_rect(x0, y0, x1, y1, color)
        return
    # Center body & side strips
    img.fill_rect(x0 + r, y0, x1 - r, y1, color)
    img.fill_rect(x0, y0 + r, x0 + r - 1, y1 - r, color)
    img.fill_rect(x1 - r + 1, y0 + r, x1, y1 - r, color)
    # Four corner quarter-disks using horizontal scanlines
    for dy in range(r):
        span = int(math.floor(math.sqrt(max(0.0, (r + 0.5) * (r + 0.5) - (r - dy) * (r - dy)))))
        # Top-left & top-right
        img.fill_rect(x0 + r - span, y0 + dy, x0 + r - 1, y0 + dy, color)
        img.fill_rect(x1 - r + 1, y0 + dy, x1 - r + span, y0 + dy, color)
        # Bottom-left & bottom-right
        img.fill_rect(x0 + r - span, y1 - dy, x0 + r - 1, y1 - dy, color)
        img.fill_rect(x1 - r + 1, y1 - dy, x1 - r + span, y1 - dy, color)


def _fill_diamond(img: RawImage, x0: int, y0: int, x1: int, y1: int, fill_color: str, stroke_color: str) -> None:
    cx = (x0 + x1) / 2.0
    cy = (y0 + y1) / 2.0
    hw = max(1.0, (x1 - x0) / 2.0)
    hh = max(1.0, (y1 - y0) / 2.0)
    for y in range(y0, y1 + 1):
        frac = 1.0 - abs(y - cy) / hh
        if frac <= 0.0:
            continue
        dx = int(round(hw * frac))
        img.fill_rect(int(round(cx - dx)), y, int(round(cx + dx)), y, fill_color)
    top = (int(round(cx)), y0)
    right = (x1, int(round(cy)))
    bottom = (int(round(cx)), y1)
    left = (x0, int(round(cy)))
    img.draw_line(top[0], top[1], right[0], right[1], stroke_color, width=2)
    img.draw_line(right[0], right[1], bottom[0], bottom[1], stroke_color, width=2)
    img.draw_line(bottom[0], bottom[1], left[0], left[1], stroke_color, width=2)
    img.draw_line(left[0], left[1], top[0], top[1], stroke_color, width=2)


def _draw_arrowhead(img: RawImage, x0: float, y0: float, x1: float, y1: float, color: str) -> None:
    dx = x1 - x0
    dy = y1 - y0
    dist = math.hypot(dx, dy)
    if dist < 1e-6:
        return
    ux = dx / dist
    uy = dy / dist
    px = -uy
    py = ux
    head_len = 11.0
    head_half = 5.5
    base_x = x1 - ux * head_len
    base_y = y1 - uy * head_len
    p1 = (x1, y1)
    p2 = (base_x + px * head_half, base_y + py * head_half)
    p3 = (base_x - px * head_half, base_y - py * head_half)

    # Rasterize filled triangle with scanlines.
    min_y = max(0, int(math.floor(min(p1[1], p2[1], p3[1]))))
    max_y = min(img.height - 1, int(math.ceil(max(p1[1], p2[1], p3[1]))))
    verts = (p1, p2, p3)
    for y in range(min_y, max_y + 1):
        xs: list[float] = []
        for idx in range(3):
            ax, ay = verts[idx]
            bx, by = verts[(idx + 1) % 3]
            if (ay <= y < by) or (by <= y < ay):
                t = (y - ay) / (by - ay)
                xs.append(ax + t * (bx - ax))
        if len(xs) >= 2:
            xs.sort()
            img.fill_rect(int(round(xs[0])), y, int(round(xs[-1])), y, color)
    # Crisp outline
    img.draw_line(int(round(p1[0])), int(round(p1[1])), int(round(p2[0])), int(round(p2[1])), color, width=1)
    img.draw_line(int(round(p1[0])), int(round(p1[1])), int(round(p3[0])), int(round(p3[1])), color, width=1)


def _draw_centered_text(img: RawImage, cx: float, cy: float, lines: list[str], color: str, scale: int = 2) -> None:
    if not lines:
        return
    _, total_h = _measure_text(lines, scale=scale)
    cur_y = int(round(cy - total_h / 2.0))
    line_step = 9 * max(1, scale)
    for line in lines:
        lw, _ = _measure_text([line], scale=scale)
        lx = int(round(cx - lw / 2.0))
        img.draw_text(lx, cur_y, line, color, scale=scale)
        cur_y += line_step


def _render_flowchart_png(img: RawImage, laid_out: dict[str, Any]) -> None:
    title = str(laid_out.get("title", "") or "").strip()
    if title:
        tw, _ = _measure_text([title], scale=2)
        img.draw_text(max(12, (img.width - tw) // 2), 16, title, _INK_COLOR, scale=2)

    # 1. Group containers
    for grp in laid_out.get("groups", []):
        gx0, gy0 = int(grp["x"]), int(grp["y"])
        gx1, gy1 = gx0 + int(grp["w"]), gy0 + int(grp["h"])
        _fill_rounded_rect(img, gx0, gy0, gx1, gy1, 10, grp["fill"])
        img.draw_rect(gx0, gy0, gx1, gy1, grp["stroke"], width=2, radius=10)
        img.draw_text(gx0 + 10, gy0 + 8, grp["name"], grp["text_color"], scale=1)

    # 2. Edges (underneath labels, connecting perimeter anchors)
    for edge in laid_out.get("edges", []):
        pts = edge["points"]
        for i in range(len(pts) - 1):
            img.draw_line(
                int(round(pts[i][0])),
                int(round(pts[i][1])),
                int(round(pts[i + 1][0])),
                int(round(pts[i + 1][1])),
                _EDGE_COLOR,
                width=2,
            )
        if len(pts) >= 2:
            _draw_arrowhead(img, pts[-2][0], pts[-2][1], pts[-1][0], pts[-1][1], _EDGE_COLOR)

        elabel = edge.get("label", "")
        if elabel:
            mid = (
                pts[len(pts) // 2]
                if len(pts) >= 3
                else [(pts[0][0] + pts[-1][0]) / 2.0, (pts[0][1] + pts[-1][1]) / 2.0]
            )
            lw, lh = _measure_text([elabel], scale=1)
            bx0 = int(round(mid[0] - lw / 2.0)) - 5
            by0 = int(round(mid[1] - lh / 2.0)) - 4
            bx1 = bx0 + lw + 10
            by1 = by0 + lh + 8
            img.fill_rect(bx0, by0, bx1, by1, _WHITE)
            img.draw_rect(bx0, by0, bx1, by1, _GRID_COLOR, width=1)
            img.draw_text(bx0 + 5, by0 + 4, elabel, _MUTED_INK, scale=1)

    # 3. Nodes
    for node in laid_out.get("nodes", []):
        x0 = int(node["x"])
        y0 = int(node["y"])
        x1 = x0 + int(node["w"])
        y1 = y0 + int(node["h"])
        shape = node["shape"]
        if shape == "diamond":
            _fill_diamond(img, x0, y0, x1, y1, node["fill"], node["stroke"])
        elif shape == "round":
            rad = min(22, (y1 - y0) // 2)
            _fill_rounded_rect(img, x0 + 2, y0 + 2, x1 + 2, y1 + 2, rad, _SHADOW_COLOR)
            _fill_rounded_rect(img, x0, y0, x1, y1, rad, node["fill"])
            img.draw_rect(x0, y0, x1, y1, node["stroke"], width=2, radius=rad)
        else:
            img.fill_rect(x0 + 2, y0 + 2, x1 + 2, y1 + 2, _SHADOW_COLOR)
            img.fill_rect(x0, y0, x1, y1, node["fill"])
            img.draw_rect(x0, y0, x1, y1, node["stroke"], width=2)
        _draw_centered_text(
            img, float(node["cx"]), float(node["cy"]), node["wrapped_lines"], node["text_color"], scale=2
        )


def _format_tick(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.1f}"


def _render_chart_png(img: RawImage, laid_out: dict[str, Any]) -> None:
    title = str(laid_out.get("title", "") or "").strip()
    if title:
        tw, _ = _measure_text([title], scale=2)
        img.draw_text(max(12, (img.width - tw) // 2), 16, title, _INK_COLOR, scale=2)

    chart = laid_out["chart"]
    ctype = chart["type"]
    px0, py0, px1, py1 = chart["plot_rect"]
    series = chart["series"]
    labels = chart["labels"]

    if ctype in ("bar", "line"):
        # Multi-series legend above plot area
        if len(series) > 1:
            lx = px0
            ly = py0 - 26
            for ser in series:
                img.fill_rect(lx, ly + 1, lx + 12, ly + 13, ser["color"])
                img.draw_rect(lx, ly + 1, lx + 12, ly + 13, _INK_COLOR, width=1)
                tw, _ = img.draw_text(lx + 18, ly + 2, ser["name"][:18], _INK_COLOR, scale=1)
                lx += 18 + tw + 18

        # Plot background
        img.fill_rect(px0, py0, px1, py1, _WHITE)

        # Horizontal gridlines & y-axis tick labels
        ticks = chart["y_ticks"]
        y_min = chart["y_min"]
        y_max = chart["y_max"]
        plot_h = max(1, py1 - py0)
        for tv in ticks:
            frac = (tv - y_min) / (y_max - y_min)
            gy = int(round(py1 - frac * plot_h))
            img.draw_line(px0, gy, px1, gy, _GRID_COLOR, width=1)
            lbl = _format_tick(tv)
            lw, _ = _measure_text([lbl], scale=1)
            img.draw_text(max(6, px0 - lw - 10), gy - 3, lbl, _MUTED_INK, scale=1)

        if chart.get("y_label"):
            img.draw_text(12, py0 - 18, chart["y_label"][:20], _MUTED_INK, scale=1)

        # Axes
        img.draw_line(px0, py0, px0, py1, _AXIS_COLOR, width=2)
        img.draw_line(px0, py1, px1, py1, _AXIS_COLOR, width=2)
        zero_y = int(chart.get("zero_y", py1))
        if py0 <= zero_y < py1:
            img.draw_line(px0, zero_y, px1, zero_y, _AXIS_COLOR, width=2)

        # X-axis labels
        plot_w = max(1, px1 - px0)
        n_cats = max(1, len(labels))
        for idx, lb in enumerate(labels):
            cx = int(round(px0 + (idx + 0.5) * (plot_w / n_cats)))
            short_lb = lb[:14]
            lw, _ = _measure_text([short_lb], scale=1)
            img.draw_text(cx - lw // 2, py1 + 12, short_lb, _INK_COLOR, scale=1)

        if ctype == "bar":
            for bar in chart.get("bars", []):
                img.fill_rect(bar["x0"], bar["y0"], bar["x1"], bar["y1"], bar["color"])
                img.draw_rect(bar["x0"], bar["y0"], bar["x1"], bar["y1"], _INK_COLOR, width=1)
        else:
            for line in chart.get("lines", []):
                pts = line["points"]
                col = line["color"]
                for i in range(len(pts) - 1):
                    img.draw_line(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], col, width=2)
                for pt in pts:
                    img.draw_circle(pt[0], pt[1], 5, _WHITE, fill=col, width=2)
    else:
        # Pie chart rendering
        pie = chart["pie"]
        cx, cy, radius = int(pie["cx"]), int(pie["cy"]), int(pie["radius"])
        slices = pie["slices"]
        total = pie["total"]

        if total <= 0 or not slices:
            img.draw_circle(cx, cy, radius, _AXIS_COLOR, fill=_WHITE, width=2)
            _draw_centered_text(img, cx, cy, ["No Data"], _MUTED_INK, scale=2)
        else:
            r2 = (radius + 0.5) * (radius + 0.5)
            two_pi = 2.0 * math.pi
            # Rasterize wedges scanline-by-scanline for crisp edges.
            for py in range(max(0, cy - radius), min(img.height, cy + radius + 1)):
                dy = py - cy
                dy2 = dy * dy
                dx_lim = int(math.floor(math.sqrt(max(0.0, r2 - dy2))))
                run_start: int | None = None
                run_color: str | None = None
                for px in range(max(0, cx - dx_lim), min(img.width, cx + dx_lim + 1)):
                    ang = math.atan2(dy, px - cx)
                    # Shift into [-pi/2, 3*pi/2) to match slice start_rad = -pi/2
                    if ang < -math.pi / 2.0:
                        ang += two_pi
                    col = slices[-1]["color"]
                    for sl in slices:
                        if sl["start_rad"] <= ang < sl["end_rad"]:
                            col = sl["color"]
                            break
                    if col != run_color:
                        if run_color is not None and run_start is not None:
                            img.fill_rect(run_start, py, px - 1, py, run_color)
                        run_start = px
                        run_color = col
                if run_color is not None and run_start is not None:
                    img.fill_rect(run_start, py, min(img.width - 1, cx + dx_lim), py, run_color)

            # White slice separators and crisp outer circle ring
            for sl in slices:
                if sl["end_rad"] - sl["start_rad"] > 0.01:
                    sx = int(round(cx + math.cos(sl["start_rad"]) * radius))
                    sy = int(round(cy + math.sin(sl["start_rad"]) * radius))
                    img.draw_line(cx, cy, sx, sy, _WHITE, width=2)
            img.draw_circle(cx, cy, radius, _AXIS_COLOR, fill=None, width=2)

        # Right-hand legend
        leg_x = cx + radius + 54
        leg_y = max(py0 + 10, cy - len(slices) * 16)
        for sl in slices:
            img.fill_rect(leg_x, leg_y, leg_x + 16, leg_y + 16, sl["color"])
            img.draw_rect(leg_x, leg_y, leg_x + 16, leg_y + 16, _INK_COLOR, width=1)
            img.draw_text(leg_x + 24, leg_y + 2, f"{sl['label'][:18]} ({sl['pct']}%)", _INK_COLOR, scale=2)
            leg_y += 32


def to_png_bytes(laid_out: dict[str, Any]) -> bytes:
    """Render a laid-out diagram or chart onto a ``RawImage`` and return PNG bytes."""
    w = max(64, min(MAX_CANVAS_DIM, int(laid_out.get("width", 640))))
    h = max(64, min(MAX_CANVAS_DIM, int(laid_out.get("height", 360))))
    img = RawImage.new("RGB", (w, h), _BG_COLOR)
    if laid_out.get("kind") == "chart":
        _render_chart_png(img, laid_out)
    else:
        _render_flowchart_png(img, laid_out)
    return img.to_png()


# ===========================================================================
# 5. Target Detection & End-to-End Paste Preparation
# ===========================================================================


def detect_target_format(app_name: str = "", title: str = "") -> str:
    """Detect the optimal clipboard format (``'excalidraw'``, ``'drawio'``, or ``'png'``)."""
    haystack = f"{app_name or ''} {title or ''}".lower()
    if "excalidraw" in haystack:
        return "excalidraw"
    if any(marker in haystack for marker in ("draw.io", "drawio", "diagrams.net")):
        return "drawio"
    return "png"


def prepare_diagram_paste(
    spec: dict[str, Any],
    *,
    app_name: str = "",
    title: str = "",
    fmt: str = "auto",
) -> dict[str, Any]:
    """Lay out *spec* and render the optimal payload for the target app or requested *fmt*."""
    norm_fmt = str(fmt or "auto").strip().lower()
    if norm_fmt not in _SUPPORTED_FORMATS:
        raise ValueError(f"Unsupported diagram paste format: {fmt!r}")

    chosen = detect_target_format(app_name, title) if norm_fmt == "auto" else norm_fmt
    laid_out = layout_diagram(spec)

    payload_text: str | None = None
    png_bytes: bytes | None = None
    if chosen == "excalidraw":
        payload_text = to_excalidraw_json(laid_out)
    elif chosen == "drawio":
        payload_text = to_drawio_xml(laid_out)
    else:
        png_bytes = to_png_bytes(laid_out)

    return {
        "ok": True,
        "format": chosen,
        "payload_text": payload_text,
        "png_bytes": png_bytes,
        "width": int(laid_out["width"]),
        "height": int(laid_out["height"]),
        "node_count": len(laid_out.get("nodes", [])),
        "edge_count": len(laid_out.get("edges", [])),
    }
