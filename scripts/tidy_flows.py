#!/usr/bin/env python3
"""Tidy Node-RED flow geometry: align nodes, remove overlaps, fit and re-stack groups.

Public-toolkit version. All paths are explicit (no workspace-specific defaults).

Usage:
    python tidy_flows.py --root .                              # dry-run, conservative
    python tidy_flows.py --root . --write --backup             # apply + dated backup
    python tidy_flows.py --root . --full                       # reflow every group
    python tidy_flows.py --root . --tab "Living Room"           # limit to matching tabs
    python tidy_flows.py --root . --group "Scenes"              # limit reflow to matching groups
    python tidy_flows.py --root . --report output/tidy.json

What it does:
  1. For each group on each processed tab, optionally run an ELK layered layout
     (via elk_layout.js, sibling to this script) to give the group's nodes clean,
     non-overlapping, aligned positions that respect the wire graph's
     left-to-right flow.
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

Requires Node.js and the `elkjs` npm package. Install once next to
elk_layout.js (or in the repo root):
    npm install elkjs
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
ELK_BRIDGE = SCRIPT_DIR / "elk_layout.js"
DEFAULT_CONFIG = SCRIPT_DIR / "config.example.tidy.yaml"

SKIP_TYPES = {"tab", "group"}


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Tidy Node-RED flow geometry (align, de-overlap, fit & re-stack groups).")
    p.add_argument("--root", default=".", help="Root used for relative defaults (flows.json, output/).")
    p.add_argument("-i", "--input", default="", help="Input flows.json path. Default: <root>/flows.json")
    p.add_argument("-c", "--config", default="", help="tidy_config.yaml path. Default: scripts/config.example.tidy.yaml")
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


# ---------------------------------------------------------------------------
# Loading / indexing
# ---------------------------------------------------------------------------

def load_flows(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_config(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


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
# Geometry
# ---------------------------------------------------------------------------

def node_size(node: dict, sizes: dict) -> tuple[int, int]:
    w = node.get("w")
    h = node.get("h")
    if isinstance(w, (int, float)) and isinstance(h, (int, float)) and w > 0 and h > 0:
        return int(w), int(h)
    s = sizes.get(node.get("type", ""), sizes.get("default", {"w": 110, "h": 32}))
    return int(s["w"]), int(s["h"])


def node_box(node: dict, sizes: dict) -> tuple[float, float, float, float]:
    w, h = node_size(node, sizes)
    return node["x"] - w / 2, node["y"] - h / 2, node["x"] + w / 2, node["y"] + h / 2


def boxes_overlap(a: tuple, b: tuple) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def group_bbox(group: dict, members: list[dict], sizes: dict) -> tuple[float, float, float, float]:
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
    if not nodes:
        return {}
    node_json = [{"id": n["id"], "w": node_size(n, sizes)[0], "h": node_size(n, sizes)[1]} for n in nodes]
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

def layout_group(group, members, sizes, elk_options, full, stats) -> bool:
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


def normalize_group_local(group, members, sizes, pad, min_w, min_h) -> dict:
    if not members:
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


def restack_tab(groups, group_locals, group_members_map, layout_cfg, stats) -> None:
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
        group["nodes"] = [m["id"] for m in members]
        y += group["h"] + gap
        stats["groups_restacked"] += 1


def deoverlap_ungrouped(all_tab_nodes, sizes, push_step, stats) -> None:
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

def run(flows_path, config_path, report_path, write, backup, full, tab_filter, group_filter) -> int:
    config = load_config(config_path)
    sizes = config.get("node_sizes", {})
    elk_options = config.get("elk_options", {})
    layout_cfg = config["layout"]
    push_step = config.get("conservative", {}).get("ungrouped_push_step", 60)
    passthrough = set(config.get("passthrough_tabs", []))

    records = load_flows(flows_path)
    by_id, tabs = build_indexes(records)

    stats = {
        "groups_reflowed": 0, "groups_resized": 0, "groups_restacked": 0,
        "ungrouped_moved": 0, "elk_errors": 0,
        "overlaps_before": 0, "overlaps_after": 0,
        "wire_errors": [], "tabs_processed": [],
    }

    all_nodes = [r for r in records if r.get("z") in tabs and r.get("type") not in SKIP_TYPES and "x" in r]
    processed_tab_ids = {t for t, lbl in tabs.items() if lbl not in passthrough}
    stats["overlaps_before"] = sum(count_overlaps([n for n in all_nodes if n.get("z") == t], sizes) for t in processed_tab_ids)

    for tab_id, tab_label in tabs.items():
        if tab_label in passthrough:
            print(f"  skipping passthrough tab: {tab_label}")
            continue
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
            if not (group_filter and group_filter.lower() not in (group.get("name", "") or "").lower()):
                layout_group(group, members, sizes, elk_options, full, stats)
            group_locals[gid] = normalize_group_local(
                group, members, sizes, layout_cfg["group_pad"], layout_cfg["group_min_w"], layout_cfg["group_min_h"]
            )
            stats["groups_resized"] += 1
        restack_tab(groups, group_locals, group_members_map, layout_cfg, stats)
        deoverlap_ungrouped(tnodes, sizes, push_step, stats)
        stats["tabs_processed"].append(tab_label)

    all_nodes = [r for r in records if r.get("z") in tabs and r.get("type") not in SKIP_TYPES and "x" in r]
    stats["overlaps_after"] = sum(count_overlaps([n for n in all_nodes if n.get("z") == t], sizes) for t in processed_tab_ids)
    wire_errors = validate_wires(records)
    stats["wire_errors"] = wire_errors

    print("=" * 60)
    print("NODE-RED FLOWS TIDY")
    print("=" * 60)
    print(f"Mode: {'full' if full else 'conservative'}  Tabs processed: {len(stats['tabs_processed'])}  Passthrough skipped: {len(passthrough)}")
    print(f"Groups reflowed (ELK): {stats['groups_reflowed']}")
    print(f"Groups resized: {stats['groups_resized']}")
    print(f"Groups re-stacked: {stats['groups_restacked']}")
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


def main() -> None:
    args = parse_args()
    root = Path(args.root).expanduser().resolve()
    flows_path = resolve_path(root, args.input, "flows.json")
    config_path = Path(args.config).expanduser().resolve() if args.config else DEFAULT_CONFIG
    report_path = resolve_path(root, args.report, "output/tidy_report.json")

    if not flows_path.exists():
        print(f"ERROR: {flows_path} not found", file=sys.stderr)
        sys.exit(1)
    if not config_path.exists():
        print(f"ERROR: config not found: {config_path}", file=sys.stderr)
        sys.exit(1)
    if not ELK_BRIDGE.exists():
        print(f"ERROR: ELK bridge not found: {ELK_BRIDGE}", file=sys.stderr)
        sys.exit(1)
    if not shutil.which("node"):
        print("ERROR: node (Node.js) not found on PATH. Install Node.js to run ELK layout.", file=sys.stderr)
        sys.exit(1)

    write = args.write and not args.dry_run
    code = run(flows_path, config_path, report_path, write, args.backup, args.full, args.tab, args.group)
    sys.exit(code)


if __name__ == "__main__":
    main()
