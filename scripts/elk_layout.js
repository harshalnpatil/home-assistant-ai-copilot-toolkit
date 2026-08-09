#!/usr/bin/env node
/*
 * elk_layout.js — ELK layered layout bridge for Node-RED flows.
 *
 * Reads a JSON layout request on stdin, runs ELK (elkjs), and writes a JSON
 * response of node positions (in Node-RED center coordinates) on stdout.
 *
 * Request shape:
 *   {
 *     "options": { ...ELK layout options... },   // optional, merged over defaults
 *     "nodes":   [ { "id": "...", "w": 110, "h": 32 } ],
 *     "edges":   [ { "src": "nodeIdA", "dst": "nodeIdB" } ]
 *   }
 *
 * Response shape:
 *   { "ok": true, "positions": [ { "id": "...", "x": 123.5, "y": 45.0 } ] }
 * On error:
 *   { "ok": false, "error": "message" }
 *
 * Positions are returned as Node-RED center coordinates: ELK gives top-left
 * (x, y) per child; this bridge adds width/2 and height/2 so callers can write
 * them straight into a node's `x`/`y`.
 *
 * Usage:
 *   node elk_layout.js < request.json > response.json
 *   cat request.json | node elk_layout.js
 *
 * Requires the `elkjs` npm package (see package.json). Install once with:
 *   npm install
 */

"use strict";

const ELK = require("elkjs");

// Defaults tuned for Node-RED left-to-right flows. Callers may override any
// of these via the request "options" object.
const DEFAULT_OPTIONS = {
  "elk.algorithm": "layered",
  "elk.direction": "RIGHT",
  // Longest-path layering keeps sources at the left edge and gives a stable
  // column assignment that matches Node-RED's left-to-right reading order.
  "elk.layered.layering.strategy": "LONGEST_PATH",
  // Node placement that reduces edge crossings.
  "elk.layered.nodePlacement.strategy": "NETWORK_SIMPLEX",
  "elk.layered.nodePlacement.networkSimplex.thr": 16,
  // Spacing. Column gap = space between layers (horizontal); node gap = space
  // between nodes in the same layer (vertical). Callers usually override.
  "elk.layered.spacing.nodeNodeBetweenLayers": "160",
  "elk.spacing.nodeNode": "40",
  // Keep edges clear of node bodies where possible.
  "elk.layered.spacing.edgeNodeBetweenLayers": "20",
  "elk.spacing.edgeNode": "20",
  // Do not force every node into its own layer; allow compact packing.
  "elk.layered.layering.layerConstraint": "NONE",
  // Padding around the whole drawing.
  "elk.padding": "[top=20,left=20,bottom=20,right=20]",
};

function readStdin() {
  return new Promise((resolve, reject) => {
    const chunks = [];
    process.stdin.setEncoding("utf-8");
    process.stdin.on("data", (c) => chunks.push(c));
    process.stdin.on("end", () => resolve(chunks.join("")));
    process.stdin.on("error", reject);
  });
}

async function main() {
  let raw;
  try {
    raw = await readStdin();
  } catch (e) {
    process.stdout.write(JSON.stringify({ ok: false, error: "stdin read failed: " + e.message }));
    process.exitCode = 1;
    return;
  }

  if (!raw.trim()) {
    process.stdout.write(JSON.stringify({ ok: false, error: "empty stdin" }));
    process.exitCode = 1;
    return;
  }

  let req;
  try {
    req = JSON.parse(raw);
  } catch (e) {
    process.stdout.write(JSON.stringify({ ok: false, error: "invalid JSON: " + e.message }));
    process.exitCode = 1;
    return;
  }

  const nodes = Array.isArray(req.nodes) ? req.nodes : [];
  const edges = Array.isArray(req.edges) ? req.edges : [];
  const options = Object.assign({}, DEFAULT_OPTIONS, req.options || {});

  if (nodes.length === 0) {
    process.stdout.write(JSON.stringify({ ok: true, positions: [] }));
    return;
  }

  // Build the ELK graph. Children carry width/height; edges reference child ids.
  const graph = {
    id: "root",
    layoutOptions: options,
    children: nodes.map((n) => ({
      id: String(n.id),
      width: Number(n.w) || 110,
      height: Number(n.h) || 32,
    })),
    edges: edges.map((e, i) => ({
      id: `e${i}`,
      sources: [String(e.src)],
      targets: [String(e.dst)],
    })),
  };

  let elk;
  try {
    elk = new ELK();
  } catch (e) {
    process.stdout.write(JSON.stringify({ ok: false, error: "elkjs not available: " + e.message }));
    process.exitCode = 1;
    return;
  }

  try {
    const laid = await elk.layout(graph);
    const positions = (laid.children || []).map((c) => ({
      id: c.id,
      // Convert ELK top-left to Node-RED center coordinates.
      x: (c.x || 0) + (c.width || 0) / 2,
      y: (c.y || 0) + (c.height || 0) / 2,
    }));
    process.stdout.write(JSON.stringify({ ok: true, positions }));
  } catch (e) {
    process.stdout.write(JSON.stringify({ ok: false, error: "elk layout failed: " + e.message }));
    process.exitCode = 1;
  }
}

main();
