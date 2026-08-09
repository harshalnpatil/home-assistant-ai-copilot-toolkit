#!/usr/bin/env python3
"""Tidy Node-RED flow geometry: align nodes, remove overlaps, fit and re-stack groups.

Usage (from home-assistant-node-red):
    python tidy_flows.py                       # dry-run, all tabs, conservative
    python tidy_flows.py --write --backup      # apply + write a dated backup
    python tidy_flows.py --full                # reflow every group (not just dirty)
    python tidy_flows.py --tab "Living Room"   # limit to tabs whose label matches
    python tidy_flows.py --group "Scenes"      # limit reflow to matching groups
    python tidy_flows.py --report path.json    # write a metrics report

What it does:
  1. For each group on each processed tab, optionally run an ELK layered layout
     (via elk_layout.js) to give the group's nodes clean, non-overlapping,
     aligned positions that respect the wire graph's left-to-right flow.
  2. Resize every group box to fit its nodes (plus padding).
  3. Re-stack all groups on a tab top-to-bottom so no two groups overlap.
  4. De-overlap ungrouped nodes in place (minimal downward pushes) against all
     other nodes on the tab, without assigning them to any group.

Modes:
  - Conservative (default): only reflow groups that are "dirty" (contain an
    overlapping node pair or a node outside the group box). Clean groups keep
    their internal layout; only their box is resized and they get re-stacked.
  - --full: reflow every group.

Ungrouped nodes are never moved into a group; they are only pushed apart to
remove overlaps.

Requires Node.js and the `elkjs` npm package (see package.json). Install once:
    npm install
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
ELK_BRIDGE = SCRIPT_DIR / "elk_layout.js"
DEFAULT_CONFIG = SCRIPT_DIR / "config.example.tidy.yaml"

SKIP_TYPES = {"tab", "group"}


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load_flows(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_config(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


# ---------------------------------------------------------------------------
# Indexing
# ---------------------------------------------------------------------------

def build_indexes(records: list[dict]):
    by_id: dict[str, dict] = {r["id"]: r for r in records if "id" in r}
    tabs: dict[str, str] = {r["id"]: r.get("label", "") for r in records if r.get("type") == "tab"}
    return by_id, tabs


def tab_nodes(records: list[dict], tab_id: str) -> list[dict]:
    return [
        r for r in records
        if r.get("z") == tab_id and r.get("type") not in SKIP_TYPES and "x" in r and "y" in r
    ]


def group_members_of(tab_node_list: list[dict], group_id: str) -> list[dict]:
    return [n for n in tab_node_list if n.get("g") == group_id]


def groups_on_tab(records: list[dict], tab_id: str) -> list[dict]:
    return [r for r in records if r.get("type") == "group" and r.get("z") == tab_id]


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def node_size(node: dict, sizes: dict) -> tuple[int, int]:
    w = node.get("w")
    h = node.get("h")
    if isinstance(w, (int, float)) and isinstance(h, (int, float)) and w > 0 and h > 0:
        return int(w), int(h)
    s = sizes.get(node.get("type", ""), sizes.get("default", {"w": 110, "h": 32}))
    return int(s["w"]), int(s["h"])


def node_box(node: dict, sizes: dict) -> tuple[float, float, float, float]:
    """Return (x1, y1, x2, y2) for a node, treating x/y as the center."""
    w, h = node_size(node, sizes)
    return node["x"] - w / 2, node["y"] - h / 2, node["x"] + w / 2, node["y"] + h / 2


def boxes_overlap(a: tuple, b: tuple) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def group_bbox(group: dict, members: list[dict], sizes: dict) -> tuple[float, float, float, float]:
    """Content bbox (x1,y1,x2,y2) of a group's member nodes."""
    if not members:
        g = group
        return float(g.get("x", 0)), float(g.get("y", 0)), float(g.get("x", 0)) + float(g.get("w", 0)), float(g.get("y", 0)) + float(g.get("h", 0))
    x1 = min(b[0] for b in (node_box(n, sizes) for n in members))
    y1 = min(b[1] for b in (node_box(n, sizes) for n in members))
    x2 = max(b[2] for b in (node_box(n, sizes) for n in members))
    y2 = max(b[3] for b in (node_box(n, sizes) for n in members))
    return x1, y1, x2, y2


def count_overlaps(nodes: list[dict], sizes: dict) -> int:
    boxes = [node_box(n, sizes) for n in nodes]
    overlaps = 0
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            if boxes_overlap(boxes[i], boxes[j]):
                overlaps += 1
    return overlaps


def group_is_dirty(group: dict, members: list[dict], sizes: dict) -> bool:
    if not members:
        return False
    if count_overlaps(members, sizes) > 0:
        return True
    # Any node outside the group box?
    gx, gy = float(group.get("x", 0)), float(group.get("y", 0))
    gw, gh = float(group.get("w", 0)), float(group.get("h", 0))
    for n in members:
        if not (gx <= n["x"] <= gx + gw and gy <= n["y"] <= gy + gh):
            return True
    return False


# ---------------------------------------------------------------------------
# ELK bridge
# ---------------------------------------------------------------------------

def run_elk(nodes: list[dict], edges: list[dict], elk_options: dict, sizes: dict) -> dict | None:
    """Call elk_layout.js with a layout request; return positions dict or None."""
    if not nodes:
        return {}
    node_json = []
    for n in nodes:
        w, h = node_size(n, sizes)
        node_json.append({"id": n["id"], "w": w, "h": h})
    req = {"options": elk_options, "nodes": node_json, "edges": edges}
    proc = subprocess.run(
        ["node", str(ELK_BRIDGE)],
        input=json.dumps(req),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        print(f"ELK bridge failed (exit {proc.returncode}): {proc.stderr.strip()}", file=sys.stderr)
        return None
    try:
        resp = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        print(f"ELK bridge returned invalid JSON: {e}", file=sys.stderr)
        return None
    if not resp.get("ok"):
        print(f"ELK bridge error: {resp.get('error')}", file=sys.stderr)
        return None
    return {p["id"]: (p["x"], p["y"]) for p in resp.get("positions", [])}


def intra_group_edges(members: list[dict]) -> list[dict]:
    """Wires where both endpoints are in the group."""
    ids = {m["id"] for m in members}
    edges: list[dict] = []
    for m in members:
        for port in m.get("wires") or []:
            for t in port:
                if t in ids:
                    edges.append({"src": m["id"], "dst": t})
    return edges


# ---------------------------------------------------------------------------
# Layout core
# ---------------------------------------------------------------------------

def layout_group(
    group: dict,
    members: list[dict],
    sizes: dict,
    elk_options: dict,
    full: bool,
    stats: dict,
) -> bool:
    """Reflow a group with ELK if needed. Returns True if reflowed."""
    if not members:
        return False
    dirty = group_is_dirty(group, members, sizes)
    if not full and not dirty:
        return False

    edges = intra_group_edges(members)
    positions = run_elk(members, edges, elk_options, sizes)
    if positions is None:
        stats["elk_errors"] += 1
        return False

    for m in members:
        if m["id"] in positions:
            m["x"], m["y"] = positions[m["id"]]
    stats["groups_reflowed"] += 1
    return True


def conservative_group_tidy(
    group: dict,
    members: list[dict],
    sizes: dict,
    min_gap: int,
    snap: int,
    max_move: int,
    stats: dict,
) -> bool:
    """Gently tidy a group: only move overlapping/out-of-bbox nodes.

    This preserves curated layouts by expanding the underlying row/column grid
    rather than reflowing the whole group. Each node's movement is capped at
    `max_move` pixels from its original position, so dense clusters are not
    blown apart. For each column of nodes (similar x), it sorts by y and pushes
    nodes down just enough to clear vertical overlaps. Then it does the same
    for rows (similar y) to clear horizontal overlaps. Finally it snaps moved
    nodes to a small grid and does a safety pass.

    Returns True if any member was moved.
    """
    if not members:
        return False

    def snap_coord(v: float, step: int) -> float:
        return round(v / step) * step

    tolerance = 30  # px within which two nodes are considered to share a column/row
    moved_any = False
    originals = {m["id"]: (m["x"], m["y"]) for m in members}

    def cluster(items: list[dict], axis: str) -> list[list[dict]]:
        """Cluster nodes by x or y coordinate within tolerance."""
        sorted_items = sorted(items, key=lambda n: n[axis])
        clusters: list[list[dict]] = []
        for n in sorted_items:
            placed = False
            for c in clusters:
                if abs(n[axis] - c[0][axis]) <= tolerance:
                    c.append(n)
                    placed = True
                    break
            if not placed:
                clusters.append([n])
        return clusters

    def clamp_move(node: dict, axis: str, target: float) -> float:
        orig = originals[node["id"]][0 if axis == "x" else 1]
        return min(target, orig + max_move)

    # Pass 1: expand columns vertically. Only move the current node, not all
    # subsequent nodes, to avoid pushing the whole column down.
    for col in cluster(members, "x"):
        col.sort(key=lambda n: n["y"])
        for i in range(1, len(col)):
            prev, curr = col[i - 1], col[i]
            _, prev_h = node_size(prev, sizes)
            _, curr_h = node_size(curr, sizes)
            min_y = prev["y"] + prev_h / 2 + min_gap + curr_h / 2
            target_y = clamp_move(curr, "y", min_y)
            if curr["y"] < target_y:
                curr["y"] = target_y
                moved_any = True
                stats["nodes_nudged"] += 1

    # Pass 2: expand rows horizontally.
    for row in cluster(members, "y"):
        row.sort(key=lambda n: n["x"])
        for i in range(1, len(row)):
            prev, curr = row[i - 1], row[i]
            prev_w, _ = node_size(prev, sizes)
            curr_w, _ = node_size(curr, sizes)
            min_x = prev["x"] + prev_w / 2 + min_gap + curr_w / 2
            target_x = clamp_move(curr, "x", min_x)
            if curr["x"] < target_x:
                curr["x"] = target_x
                moved_any = True
                stats["nodes_nudged"] += 1

    # Snap any moved node to the grid so it aligns cleanly.
    if moved_any and snap > 0:
        for m in members:
            m["x"] = snap_coord(m["x"], snap)
            m["y"] = snap_coord(m["y"], snap)

    # Safety pass: resolve any remaining overlaps with minimum-distance nudges,
    # still capped by max_move.
    for _ in range(200):
        boxes = [node_box(members[i], sizes) for i in range(len(members))]
        resolved = True
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                bi, bj = boxes[i], boxes[j]
                if not boxes_overlap(bi, bj):
                    continue
                resolved = False
                a, b = members[i], members[j]
                # Keep the top-left node anchored, move the bottom-right one.
                move = b if (b["y"], b["x"]) >= (a["y"], a["x"]) else a
                dx_overlap = min(bi[2], bj[2]) - max(bi[0], bj[0])
                dy_overlap = min(bi[3], bj[3]) - max(bi[1], bj[1])
                if dx_overlap <= dy_overlap:
                    target_x = move["x"] + dx_overlap + min_gap
                    move["x"] = clamp_move(move, "x", target_x)
                else:
                    target_y = move["y"] + dy_overlap + min_gap
                    move["y"] = clamp_move(move, "y", target_y)
                moved_any = True
                stats["nodes_nudged"] += 1
                break
            if not resolved:
                break
        if resolved:
            break

    return moved_any


def normalize_group_local(group: dict, members: list[dict], sizes: dict, pad: int, min_w: int, min_h: int):
    """Compute local (x,y) per node relative to content top-left, and set group w/h.

    Returns dict node_id -> (local_x, local_y).
    """
    if not members:
        # Keep existing box, no nodes to place.
        group["w"] = max(min_w, int(group.get("w", min_w)))
        group["h"] = max(min_h, int(group.get("h", min_h)))
        return {}
    x1, y1, x2, y2 = group_bbox(group, members, sizes)
    content_w = x2 - x1
    content_h = y2 - y1
    local: dict[str, tuple[float, float]] = {}
    for m in members:
        local[m["id"]] = (m["x"] - x1, m["y"] - y1)
    group["w"] = max(min_w, int(round(content_w)) + 2 * pad)
    group["h"] = max(min_h, int(round(content_h)) + 2 * pad)
    return local


def restack_tab(
    tab_id: str,
    groups: list[dict],
    group_locals: dict[str, dict],
    group_members_map: dict[str, list[dict]],
    layout_cfg: dict,
    stats: dict,
) -> None:
    """Assign each group a stacked (x,y) origin and place its nodes from locals."""
    x = layout_cfg["group_x"]
    y = layout_cfg["group_y_start"]
    gap = layout_cfg["group_gap"]
    pad = layout_cfg["group_pad"]

    for group in groups:
        gid = group["id"]
        members = group_members_map.get(gid, [])
        local = group_locals.get(gid, {})
        group["x"] = x
        group["y"] = y
        for m in members:
            lx, ly = local.get(m["id"], (0, 0))
            m["x"] = x + pad + lx
            m["y"] = y + pad + ly
        # Keep group.nodes list in sync with actual membership.
        group["nodes"] = [m["id"] for m in members]
        y += group["h"] + gap
        stats["groups_restacked"] += 1


def deoverlap_ungrouped(
    tab_id: str,
    all_tab_nodes: list[dict],
    sizes: dict,
    push_step: int,
    stats: dict,
) -> None:
    """Push ungrouped nodes down minimally so they overlap nothing on the tab."""
    grouped = [n for n in all_tab_nodes if n.get("g")]
    ungrouped = [n for n in all_tab_nodes if not n.get("g")]
    if not ungrouped:
        return

    fixed_boxes = [node_box(n, sizes) for n in grouped]
    placed: list[tuple] = []
    max_push = 4000

    for n in sorted(ungrouped, key=lambda m: (m["y"], m["x"])):
        moved = 0
        while True:
            box = node_box(n, sizes)
            clash = any(boxes_overlap(box, b) for b in fixed_boxes) or any(boxes_overlap(box, b) for b in placed)
            if not clash or moved >= max_push:
                break
            n["y"] += push_step
            moved += push_step
        if moved:
            stats["ungrouped_moved"] += 1
        placed.append(node_box(n, sizes))


# ---------------------------------------------------------------------------
# Wire validation
# ---------------------------------------------------------------------------

def validate_wires(records: list[dict]) -> list[str]:
    by_id = {r["id"]: r for r in records if "id" in r}
    errors: list[str] = []
    for r in records:
        for port in r.get("wires") or []:
            for t in port:
                if t and t not in by_id:
                    errors.append(f"Missing wire target {t} from {r.get('id')} ({r.get('name', r.get('type'))})")
    return errors


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(
    flows_path: Path,
    config_path: Path,
    report_path: Path,
    write: bool,
    backup: bool,
    full: bool,
    tab_filter: str | None,
    group_filter: str | None,
) -> int:
    config = load_config(config_path)
    records = load_flows(flows_path)
    sizes = config.get("node_sizes", {})
    elk_options = config.get("elk_options", {})
    layout_cfg = config["layout"]
    push_step = config.get("conservative", {}).get("ungrouped_push_step", 60)
    conservative_only = set(config.get("conservative_only_tabs", []))

    by_id, tabs = build_indexes(records)

    stats = {
        "groups_reflowed": 0,
        "groups_resized": 0,
        "groups_restacked": 0,
        "ungrouped_moved": 0,
        "nodes_nudged": 0,
        "elk_errors": 0,
        "overlaps_before": 0,
        "overlaps_after": 0,
        "wire_errors": [],
        "tabs_processed": [],
    }

    # Global overlap count before
    all_nodes = [r for r in records if r.get("z") in tabs and r.get("type") not in SKIP_TYPES and "x" in r]
    stats["overlaps_before"] = sum(
        count_overlaps([n for n in all_nodes if n.get("z") == t], sizes) for t in tabs
    )

    for tab_id, tab_label in tabs.items():
        if tab_filter and tab_filter.lower() not in tab_label.lower():
            continue
        tnodes = tab_nodes(records, tab_id)
        if not tnodes:
            continue
        groups = groups_on_tab(records, tab_id)
        group_members_map: dict[str, list[dict]] = {}
        group_locals: dict[str, dict] = {}

        for group in groups:
            gid = group["id"]
            members = group_members_of(tnodes, gid)
            group_members_map[gid] = members
            if group_filter and group_filter.lower() not in (group.get("name", "") or "").lower():
                # Not selected for reflow; still normalize/resize/restack.
                layout_group_done = False
            elif tab_label in conservative_only:
                # Curated tabs (e.g. Global 1/2/3): gentle de-overlap only,
                # never ELK reflow, even in --full mode.
                layout_group_done = conservative_group_tidy(
                    group, members, sizes,
                    min_gap=layout_cfg.get("conservative_min_gap", 4),
                    snap=layout_cfg.get("conservative_snap", 10),
                    max_move=layout_cfg.get("conservative_max_move", 200),
                    stats=stats,
                )
            elif full:
                layout_group_done = layout_group(group, members, sizes, elk_options, full=True, stats=stats)
            else:
                # Conservative: only nudge overlapping/out-of-bbox nodes, never
                # reflow the whole group with ELK. This preserves curated layouts.
                layout_group_done = conservative_group_tidy(
                    group, members, sizes,
                    min_gap=layout_cfg.get("conservative_min_gap", 4),
                    snap=layout_cfg.get("conservative_snap", 10),
                    max_move=layout_cfg.get("conservative_max_move", 200),
                    stats=stats,
                )
            local = normalize_group_local(group, members, sizes, layout_cfg["group_pad"], layout_cfg["group_min_w"], layout_cfg["group_min_h"])
            group_locals[gid] = local
            stats["groups_resized"] += 1

        restack_tab(tab_id, groups, group_locals, group_members_map, layout_cfg, stats)
        deoverlap_ungrouped(tab_id, tnodes, sizes, push_step, stats)
        stats["tabs_processed"].append(tab_label)

    # Global overlap count after
    all_nodes = [r for r in records if r.get("z") in tabs and r.get("type") not in SKIP_TYPES and "x" in r]
    stats["overlaps_after"] = sum(
        count_overlaps([n for n in all_nodes if n.get("z") == t], sizes) for t in tabs
    )

    wire_errors = validate_wires(records)
    stats["wire_errors"] = wire_errors

    # Report
    print("=" * 60)
    print("NODE-RED FLOWS TIDY")
    print("=" * 60)
    print(f"Mode: {'full' if full else 'conservative'}  Tabs processed: {len(stats['tabs_processed'])}")
    print(f"Groups reflowed (ELK): {stats['groups_reflowed']}")
    print(f"Groups resized: {stats['groups_resized']}")
    print(f"Groups re-stacked: {stats['groups_restacked']}")
    print(f"Nodes nudged (conservative): {stats['nodes_nudged']}")
    print(f"Ungrouped nodes moved: {stats['ungrouped_moved']}")
    print(f"Overlaps: {stats['overlaps_before']} -> {stats['overlaps_after']}")
    print(f"ELK errors: {stats['elk_errors']}")
    print(f"Wire errors: {len(wire_errors)}")
    for e in wire_errors[:10]:
        print(f"  {e}")

    report_path.parent.mkdir(parents=True, exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(stats, f, indent=2)
    print(f"Report: {report_path}")

    if wire_errors:
        print("ERROR: wire validation failed; not writing flows.json.", file=sys.stderr)
        return 1

    if not write:
        print("Dry run (use --write to apply).")
        return 0

    if backup:
        bak = flows_path.with_suffix(f".json.bak-tidy-{date.today().strftime('%Y%m%d')}")
        bak.write_text(flows_path.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"Backup: {bak}")

    with open(flows_path, "w", encoding="utf-8") as f:
        json.dump(records, f, indent=2)
        f.write("\n")
    print(f"Wrote {flows_path}")
    return 0


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Tidy Node-RED flow geometry (align, de-overlap, fit & re-stack groups).")
    p.add_argument("--root", default=".", help="Root used for relative defaults (flows.json, output/).")
    p.add_argument("-i", "--input", default="", help="Path to flows.json. Default: <root>/flows.json")
    p.add_argument("-c", "--config", default=str(DEFAULT_CONFIG), help=f"Path to tidy_config.yaml. Default: {DEFAULT_CONFIG}")
    p.add_argument("-r", "--report", default="", help="Report output path. Default: <root>/output/tidy_report.json")
    p.add_argument("--write", action="store_true", help="Apply changes to flows.json (default: dry-run)")
    p.add_argument("--dry-run", action="store_true", help="Explicit dry-run (default when --write not set)")
    p.add_argument("--backup", action="store_true", help="Write flows.json.bak-tidy-YYYYMMDD before --write")
    p.add_argument("--full", action="store_true", help="Reflow every group, not just dirty ones")
    p.add_argument("--tab", default=None, help="Only process tabs whose label contains this substring")
    p.add_argument("--group", default=None, help="Only reflow groups whose name contains this substring")
    return p.parse_args()


def resolve_path(root: Path, raw: str, default_name: str) -> Path:
    if raw:
        return Path(raw).expanduser().resolve()
    return (root / default_name).resolve()


def main() -> None:
    args = parse_args()
    root = Path(args.root).expanduser().resolve()
    flows_path = resolve_path(root, args.input, "flows.json")
    config_path = Path(args.config).expanduser().resolve()
    report_path = resolve_path(root, args.report, "output/tidy_report.json")

    if not flows_path.exists():
        print(f"ERROR: {flows_path} not found", file=sys.stderr)
        sys.exit(1)
    if not config_path.exists():
        print(f"ERROR: {config_path} not found", file=sys.stderr)
        sys.exit(1)
    if not ELK_BRIDGE.exists():
        print(f"ERROR: ELK bridge not found: {ELK_BRIDGE}", file=sys.stderr)
        sys.exit(1)
    if not shutil.which("node"):
        print("ERROR: node (Node.js) not found on PATH. Install Node.js to run ELK layout.", file=sys.stderr)
        sys.exit(1)

    write = args.write and not args.dry_run
    code = run(
        flows_path, config_path, report_path,
        write=write, backup=args.backup, full=args.full,
        tab_filter=args.tab, group_filter=args.group,
    )
    sys.exit(code)


if __name__ == "__main__":
    main()
