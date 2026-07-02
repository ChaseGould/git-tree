#!/usr/bin/env python3
"""gitree - render a ClearCase-style version tree for a single file in a git repo.

Usage:
    gitree path/to/file [options]

Shells out to git, builds a per-file DAG across all branches, and writes a
self-contained HTML file (D3 + data embedded inline) that it opens in your
browser. See README.md for the branch-lane heuristic and its caveats.
"""

import argparse
import json
import os
import subprocess
import sys
import webbrowser
from collections import defaultdict, deque

D3_CDN_URL = "https://cdn.jsdelivr.net/npm/d3@7/dist/d3.min.js"

# Field / record separators unlikely to appear in commit metadata. Using these
# instead of '|' means a '|' in a commit subject can't corrupt the parse.
FS = "\x1f"  # between fields of one commit
RS = "\x1e"  # between commits


# --------------------------------------------------------------------------- #
# git plumbing
# --------------------------------------------------------------------------- #
def run_git(args, cwd=None):
    """Run a git command, returning stdout. Raises on failure."""
    result = subprocess.run(
        ["git"] + args,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed:\n{result.stderr.strip()}"
        )
    return result.stdout


def repo_root(start):
    try:
        out = run_git(["rev-parse", "--show-toplevel"], cwd=start)
    except RuntimeError:
        return None
    return out.strip() or None


def collect_file_history(root, rel_path):
    """Return list of Node dicts for commits that touched rel_path (all branches).

    Uses --full-history so merge topology is preserved even when the merge
    commit itself did not change the file (the common PR-merge pattern).
    """
    pretty = FS.join(["%H", "%P", "%an", "%ad", "%D", "%s"]) + RS
    out = run_git(
        [
            "log",
            "--all",
            "--full-history",
            "-M",
            "--date=iso",
            f"--pretty=format:{pretty}",
            "--",
            rel_path,
        ],
        cwd=root,
    )
    nodes = []
    for record in out.split(RS):
        record = record.strip("\n")
        if not record:
            continue
        parts = record.split(FS)
        if len(parts) < 6:
            continue
        h, parents, author, date, decor, subject = parts[:6]
        refs = [r.strip() for r in decor.split(",") if r.strip()] if decor else []
        # Drop the bare "HEAD" pointer; keep "HEAD -> main" as its branch.
        refs = [normalize_ref(r) for r in refs]
        refs = [r for r in refs if r and r != "HEAD"]
        nodes.append(
            {
                "hash": h,
                "parents": parents.split() if parents else [],
                "author": author,
                "date": date,
                "refs": refs,
                "subject": subject,
            }
        )
    return nodes


def normalize_ref(ref):
    ref = ref.strip()
    if "->" in ref:  # "HEAD -> main"
        ref = ref.split("->", 1)[1].strip()
    for prefix in ("tag: ", "origin/", "refs/heads/", "refs/remotes/"):
        if ref.startswith(prefix):
            ref = ref[len(prefix):]
    return ref


def full_parent_map(root):
    """hash -> [parent hashes] for every commit reachable from any ref.

    Used to reparent the filtered per-file nodes onto their nearest selected
    ancestors, so the DAG stays connected even across commits that never
    touched the file.
    """
    out = run_git(["rev-list", "--all", "--parents"], cwd=root)
    pmap = {}
    for line in out.splitlines():
        hashes = line.split()
        if hashes:
            pmap[hashes[0]] = hashes[1:]
    return pmap


# --------------------------------------------------------------------------- #
# DAG construction
# --------------------------------------------------------------------------- #
def nearest_selected_ancestors(start_parents, selected, pmap):
    """BFS up the real parent graph from start_parents to the first selected
    commits on each line. Returns a set of selected ancestor hashes."""
    found = set()
    seen = set()
    queue = deque(start_parents)
    while queue:
        h = queue.popleft()
        if h in seen:
            continue
        seen.add(h)
        if h in selected:
            found.add(h)
            continue  # stop climbing this line once we hit a selected commit
        for p in pmap.get(h, []):
            queue.append(p)
    return found


def build_edges(nodes, pmap):
    """Return edges [{from, to, kind}] connecting selected nodes.

    'from' is the parent (ancestor), 'to' is the child. kind is 'merge' when the
    child originally had >1 parent, else 'normal'. Redundant transitive edges
    are removed so the tree stays readable.
    """
    selected = {n["hash"] for n in nodes}
    # child -> set(parents) among selected nodes
    parents_of = defaultdict(set)
    merge_children = set()
    for n in nodes:
        anc = nearest_selected_ancestors(n["parents"], selected, pmap)
        anc.discard(n["hash"])
        parents_of[n["hash"]] = anc
        if len(n["parents"]) > 1:
            merge_children.add(n["hash"])

    parents_of = transitive_reduction(parents_of)

    edges = []
    for child, parents in parents_of.items():
        for parent in parents:
            kind = "merge" if child in merge_children and len(parents_of[child]) > 1 else "normal"
            edges.append({"from": parent, "to": child, "kind": kind})
    return edges


def transitive_reduction(parents_of):
    """Drop edge A->B (A parent of B) when A is also reachable from B through
    another parent chain, i.e. remove shortcuts that a longer path implies."""
    # Build ancestor closure over the selected-only parent graph.
    # ancestors[x] = all selected commits reachable by going parent-ward from x.
    ancestors = {}

    def compute(node, stack):
        if node in ancestors:
            return ancestors[node]
        if node in stack:  # cycle guard (shouldn't happen in a DAG)
            return set()
        stack.add(node)
        acc = set()
        for p in parents_of.get(node, ()):
            acc.add(p)
            acc |= compute(p, stack)
        stack.discard(node)
        ancestors[node] = acc
        return acc

    for node in list(parents_of.keys()):
        compute(node, set())

    reduced = {}
    for node, parents in parents_of.items():
        keep = set(parents)
        for p in parents:
            # If another parent q of node can reach p, then node->p is redundant.
            for q in parents:
                if q != p and p in ancestors.get(q, ()):
                    keep.discard(p)
                    break
        reduced[node] = keep
    return reduced


# --------------------------------------------------------------------------- #
# Layout: generations (rows) + branch lanes (columns)
# --------------------------------------------------------------------------- #
def assign_generations(nodes, edges):
    """generation = longest path length from a root. Guarantees every edge
    points strictly downward (parent.gen < child.gen)."""
    children = defaultdict(list)
    parents = defaultdict(list)
    for e in edges:
        children[e["from"]].append(e["to"])
        parents[e["to"]].append(e["from"])
    ids = [n["hash"] for n in nodes]

    gen = {h: 0 for h in ids}
    # Topological longest-path via Kahn's algorithm.
    indeg = {h: len(parents[h]) for h in ids}
    queue = deque([h for h in ids if indeg[h] == 0])
    order = []
    while queue:
        h = queue.popleft()
        order.append(h)
        for c in children[h]:
            gen[c] = max(gen[c], gen[h] + 1)
            indeg[c] -= 1
            if indeg[c] == 0:
                queue.append(c)
    return gen


def assign_lanes(nodes, edges, gen):
    """Best-effort branch-lane assignment.

    - The 'first parent' line of a commit stays in its parent's lane.
    - Branch-offs and merge second-parents get their own lane.
    - Lanes anchored by a %D branch ref keep a stable name for coloring.
    This is a heuristic (git commits have no intrinsic branch); see README.
    """
    by_hash = {n["hash"]: n for n in nodes}
    children = defaultdict(list)
    parents = defaultdict(list)
    for e in edges:
        children[e["from"]].append(e["to"])
        parents[e["to"]].append(e["from"])

    # reach[h] = furthest generation reachable downstream from h. The mainline
    # is the path that runs furthest, so we let a lane follow max-reach children.
    reach = {}

    def compute_reach(h, stack):
        if h in reach:
            return reach[h]
        stack.add(h)
        best = gen[h]
        for c in children[h]:
            if c not in stack:
                best = max(best, compute_reach(c, stack))
        stack.discard(h)
        reach[h] = best
        return best

    for n in nodes:
        compute_reach(n["hash"], set())

    # For each node, the single child that continues its lane: the one with the
    # greatest downstream reach (tie-break: earlier date, then hash).
    continuation = {}
    for h, kids in children.items():
        if kids:
            # Maximize reach; tie-break on earlier date, then hash.
            continuation[h] = min(
                kids, key=lambda c: (-reach[c], by_hash[c]["date"], c)
            )
    cont_children = set(continuation.values())

    # Order root->leaf by generation. Within a generation, continuation children
    # go first so the mainline claims its parent's lane before branch-offs do.
    ordered = sorted(
        nodes,
        key=lambda n: (
            gen[n["hash"]],
            0 if n["hash"] in cont_children else 1,
            n["date"],
            n["hash"],
        ),
    )

    lane_of = {}
    lane_refs = defaultdict(list)  # lane index -> refs seen on it (root->leaf order)
    used_lane_at_gen = defaultdict(set)  # generation -> set of occupied lanes

    def alloc_lane(g, prefer=None):
        if prefer is not None and prefer not in used_lane_at_gen[g]:
            return prefer
        lane = 0
        while lane in used_lane_at_gen[g]:
            lane += 1
        return lane

    for n in ordered:
        h = n["hash"]
        prefer = None
        # Continue the lane of a parent for whom we are the chosen continuation
        # child; prefer the parent with the greatest reach (the mainline).
        cont_parents = [p for p in parents[h] if continuation.get(p) == h]
        if cont_parents:
            best_parent = max(cont_parents, key=lambda p: reach[p])
            prefer = lane_of.get(best_parent)
        lane = alloc_lane(gen[h], prefer)
        lane_of[h] = lane
        used_lane_at_gen[gen[h]].add(lane)
        for r in n["refs"]:
            lane_refs[lane].append(r)

    # Name each lane, preferring a mainline ref over incidental decorations.
    lane_branch = {}
    priority = {"main": 0, "master": 1, "develop": 2, "dev": 3}
    for lane, refs in lane_refs.items():
        if not refs:
            continue
        lane_branch[lane] = min(
            refs, key=lambda r: (priority.get(r, 99), refs.index(r))
        )

    return lane_of, lane_branch


# --------------------------------------------------------------------------- #
# HTML / D3 emission
# --------------------------------------------------------------------------- #
def cache_dir():
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "gitree", "cache")
    return os.path.join(os.path.expanduser("~"), ".cache", "gitree")


def get_d3_inline():
    """Return d3.min.js source, fetching once into the cache. None on failure."""
    cdir = cache_dir()
    path = os.path.join(cdir, "d3.min.js")
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            pass
    try:
        import urllib.request

        with urllib.request.urlopen(D3_CDN_URL, timeout=15) as resp:
            data = resp.read().decode("utf-8")
        os.makedirs(cdir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(data)
        return data
    except Exception as exc:  # network down, offline, etc.
        print(f"gitree: could not fetch D3 for inlining ({exc}).", file=sys.stderr)
        return None


def build_html(payload, use_cdn):
    data_json = json.dumps(payload, ensure_ascii=False)
    if use_cdn:
        d3_tag = f'<script src="{D3_CDN_URL}"></script>'
    else:
        src = get_d3_inline()
        if src is None:
            print("gitree: falling back to CDN <script> tag.", file=sys.stderr)
            d3_tag = f'<script src="{D3_CDN_URL}"></script>'
        else:
            d3_tag = f"<script>{src}</script>"
    return HTML_TEMPLATE.replace("__D3__", d3_tag).replace(
        "__DATA__", data_json
    )


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>gitree __TITLE__</title>
<style>
  :root { color-scheme: light dark; --bg: #f6f7f9; --card: #ffffff; --fg: #1a1d21; }
  @media (prefers-color-scheme: dark) {
    :root { --bg: #12151a; --card: #1b2027; --fg: #e6e8eb; }
  }
  html, body { margin: 0; height: 100%; font-family: -apple-system, Segoe UI, Roboto, sans-serif; }
  body { background: var(--bg); color: var(--fg); }
  #bar {
    padding: 8px 14px; font-size: 13px; border-bottom: 1px solid rgba(128,128,128,.25);
    display: flex; gap: 16px; align-items: center; flex-wrap: wrap;
  }
  #bar b { font-size: 14px; }
  #bar .path { font-family: ui-monospace, Menlo, Consolas, monospace; opacity: .8; }
  #bar .hint { opacity: .55; margin-left: auto; }
  #legend { display: flex; gap: 12px; flex-wrap: wrap; }
  #legend span { display: inline-flex; align-items: center; gap: 5px; }
  #legend i { width: 11px; height: 11px; border-radius: 3px; display: inline-block; }
  svg { display: block; width: 100vw; height: calc(100vh - 44px); cursor: grab; }
  svg:active { cursor: grabbing; }
  .node rect { stroke-width: 1.5px; rx: 6px; }
  .node .hash { font-family: ui-monospace, Menlo, Consolas, monospace; font-weight: 700; font-size: 11px; }
  .node .meta { font-size: 10px; opacity: .85; }
  .node .subj { font-size: 10.5px; }
  .node .badge { font-size: 9px; font-weight: 700; }
  .edge { fill: none; stroke: #8a97a6; stroke-width: 1.6px; }
  .edge.merge { stroke-dasharray: 5 4; stroke-width: 1.6px; }
  #tip {
    position: fixed; pointer-events: none; z-index: 10; max-width: 380px;
    background: #1f2530; color: #f2f4f7; border: 1px solid #3a4658; border-radius: 8px;
    padding: 9px 11px; font-size: 12px; line-height: 1.45; opacity: 0;
    transition: opacity .08s; box-shadow: 0 6px 24px rgba(0,0,0,.35);
  }
  #tip .h { font-family: ui-monospace, monospace; color: #9ad; word-break: break-all; }
  #tip .s { margin-top: 4px; white-space: pre-wrap; }
  #tip .r { margin-top: 4px; color: #7fd18c; }
</style>
</head>
<body>
<div id="bar">
  <b>gitree</b>
  <span class="path">__PATHLABEL__</span>
  <span id="legend"></span>
  <span class="hint">scroll = zoom · drag = pan · hover a box for details</span>
</div>
<svg id="canvas"></svg>
<div id="tip"></div>
__D3__
<script>
const DATA = __DATA__;

const COL_W = 250, ROW_H = 108, NODE_W = 208, NODE_H = 74, MARGIN = 40;
const palette = ["#4c8bf5","#e0803a","#4aa564","#b5539b","#c14b4b","#6c6ff0",
                 "#2aa198","#a8842a","#8a5cf6","#3a86c9","#c05a86","#5f9e4a"];

function laneColor(l){ return palette[((l % palette.length) + palette.length) % palette.length]; }

const nodes = DATA.nodes;
const edges = DATA.edges;
const byHash = new Map(nodes.map(n => [n.hash, n]));

// pixel positions
for (const n of nodes){
  n.x = MARGIN + n.lane * COL_W;
  n.y = MARGIN + n.gen * ROW_H;
}
const maxLane = Math.max(0, ...nodes.map(n => n.lane));
const maxGen  = Math.max(0, ...nodes.map(n => n.gen));
const W = MARGIN * 2 + maxLane * COL_W + NODE_W;
const H = MARGIN * 2 + maxGen * ROW_H + NODE_H;

const svg = d3.select("#canvas");
const root = svg.append("g");

// edges first (under the boxes)
const linkGen = d => {
  const s = byHash.get(d.from), t = byHash.get(d.to);
  const x1 = s.x + NODE_W/2, y1 = s.y + NODE_H;
  const x2 = t.x + NODE_W/2, y2 = t.y;
  const my = (y1 + y2) / 2;
  return `M${x1},${y1} C${x1},${my} ${x2},${my} ${x2},${y2}`;
};
root.append("g").selectAll("path")
  .data(edges).join("path")
  .attr("class", d => "edge " + d.kind)
  .attr("d", linkGen)
  .attr("stroke", d => d.kind === "merge"
      ? laneColor(byHash.get(d.to).lane) : "#8a97a6");

// nodes
const g = root.append("g").selectAll("g")
  .data(nodes).join("g")
  .attr("class","node")
  .attr("transform", d => `translate(${d.x},${d.y})`);

g.append("rect")
  .attr("width", NODE_W).attr("height", NODE_H).attr("rx", 6)
  .attr("stroke", d => laneColor(d.lane))
  .style("fill", d => mix(laneColor(d.lane)));

g.each(function(d){
  const sel = d3.select(this);
  sel.append("rect")   // color spine on the left edge
     .attr("width",5).attr("height",NODE_H).attr("rx",3)
     .attr("fill", laneColor(d.lane)).attr("stroke","none");
  sel.append("text").attr("class","hash").attr("x",12).attr("y",18)
     .attr("fill", laneColor(d.lane)).text(d.hash.slice(0,9));
  sel.append("text").attr("class","meta").attr("x",12).attr("y",33)
     .text(d.author + "  ·  " + d.date.slice(0,10));
  sel.append("text").attr("class","subj").attr("x",12).attr("y",50)
     .text(trunc(d.subject, 30));
  if (d.refs && d.refs.length){
    sel.append("text").attr("class","badge").attr("x",12).attr("y",65)
       .attr("fill", laneColor(d.lane)).text("⌥ " + d.refs.join(", "));
  }
});

function mix(hex){ return "color-mix(in srgb, " + hex + " 12%, var(--bg,#fff))"; }
function trunc(s,n){ return s.length > n ? s.slice(0,n-1) + "…" : s; }

// tooltip
const tip = d3.select("#tip");
g.on("mousemove", (ev,d) => {
    tip.style("opacity",1)
       .style("left", Math.min(ev.clientX+14, innerWidth-390) + "px")
       .style("top", (ev.clientY+14) + "px")
       .html(`<div class="h">${d.hash}</div>`
           + `<div>${esc(d.author)} · ${esc(d.date)}</div>`
           + `<div class="s">${esc(d.subject)}</div>`
           + (d.refs && d.refs.length ? `<div class="r">${esc(d.refs.join(", "))}</div>` : ""));
  })
  .on("mouseleave", () => tip.style("opacity",0));

function esc(s){ return (s||"").replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])); }

// legend from lane branches
const legend = d3.select("#legend");
(DATA.laneBranches || []).forEach(lb => {
  const s = legend.append("span");
  s.append("i").style("background", laneColor(lb.lane));
  s.append(() => document.createTextNode(lb.name));
});

// zoom / pan. On load, fit to width (keep boxes readable) unless the tree is
// short enough to fit whole; then pin to the top so history reads top-down.
const zoom = d3.zoom().scaleExtent([0.05, 3]).on("zoom", ev => root.attr("transform", ev.transform));
svg.call(zoom);
const vw = svg.node().clientWidth, vh = svg.node().clientHeight;
let scale = Math.min(1, (vw - MARGIN) / W);
if (H * scale <= vh) scale = Math.min(1, vh / H, (vw - MARGIN) / W);
const tx = Math.max(MARGIN/2, (vw - W * scale) / 2), ty = MARGIN/2;
svg.call(zoom.transform, d3.zoomIdentity.translate(tx, ty).scale(scale));
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def build_payload(nodes, edges, gen, lane_of, lane_branch, rel_path):
    out_nodes = []
    for n in nodes:
        out_nodes.append(
            {
                "hash": n["hash"],
                "author": n["author"],
                "date": n["date"],
                "subject": n["subject"],
                "refs": n["refs"],
                "gen": gen[n["hash"]],
                "lane": lane_of[n["hash"]],
            }
        )
    lane_branches = [
        {"lane": lane, "name": name} for lane, name in sorted(lane_branch.items())
    ]
    return {"path": rel_path, "nodes": out_nodes, "edges": edges,
            "laneBranches": lane_branches}


def default_output_name(rel_path):
    flat = rel_path.replace("/", "-").replace("\\", "-").lstrip(".-")
    return f"gitree-{flat}.html"


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="gitree",
        description="Render a ClearCase-style version tree for one file.",
    )
    ap.add_argument("file", help="path to the file (relative or absolute)")
    ap.add_argument("-o", "--output", help="output HTML path (default: cwd)")
    ap.add_argument("--cdn", action="store_true",
                    help="link D3 from CDN instead of inlining it")
    ap.add_argument("--no-open", action="store_true",
                    help="do not auto-open the result in a browser")
    args = ap.parse_args(argv)

    target = os.path.abspath(args.file)
    start_dir = os.path.dirname(target) if os.path.exists(target) else os.getcwd()
    root = repo_root(start_dir)
    if not root:
        sys.exit(f"gitree: not inside a git repository (looked from {start_dir})")

    rel_path = os.path.relpath(target, root).replace(os.sep, "/")

    print(f"gitree: collecting history for {rel_path} ...", file=sys.stderr)
    nodes = collect_file_history(root, rel_path)
    if not nodes:
        sys.exit(f"gitree: no history found for '{rel_path}' in {root}")

    pmap = full_parent_map(root)
    edges = build_edges(nodes, pmap)
    gen = assign_generations(nodes, edges)
    lane_of, lane_branch = assign_lanes(nodes, edges, gen)
    payload = build_payload(nodes, edges, gen, lane_of, lane_branch, rel_path)

    n_merge = sum(1 for e in edges if e["kind"] == "merge")
    print(
        f"gitree: {len(nodes)} versions, {len(edges)} edges "
        f"({n_merge} merge), {max(lane_of.values())+1} lanes.",
        file=sys.stderr,
    )

    html = build_html(payload, use_cdn=args.cdn)
    html = html.replace("__TITLE__", os.path.basename(rel_path))
    html = html.replace("__PATHLABEL__", rel_path)

    out_path = os.path.abspath(args.output) if args.output \
        else os.path.join(os.getcwd(), default_output_name(rel_path))
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"gitree: wrote {out_path}", file=sys.stderr)

    if not args.no_open:
        webbrowser.open(f"file://{out_path.replace(os.sep, '/')}")


if __name__ == "__main__":
    main()
