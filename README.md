# gitree

A CLI tool that renders a **ClearCase-style version tree** for a single file in
a git repo. It recreates the thing ClearCase did well: a node-and-edge diagram
of one file's history, where versions are labeled boxes and branches literally
fan out like a tree, rather than the commit-log-with-colored-lanes view most git
GUIs render.

![example](docs/example.png)

## Usage

From anywhere inside a git repo:

```
gitree path/to/file
```

It shells out to git, builds a cross-branch DAG of that file's versions, writes
a self-contained `gitree-<file>.html`, and opens it in your default browser.
The HTML is standalone (D3 + data embedded inline): save it, email it, open it
offline. No backend, no daemon, nothing to shut down.

### Options

| flag              | meaning                                                        |
| ----------------- | ------------------------------------------------------------- |
| `-o`, `--output`  | output HTML path (default: `gitree-<file>.html` in the cwd)   |
| `--cdn`           | link D3 from a CDN instead of inlining it (smaller file, needs network to view) |
| `--no-open`       | write the file but don't auto-open a browser                  |

By default D3 is **inlined** so the file works fully offline. On the first run
gitree downloads `d3.min.js` once into a cache (`%LOCALAPPDATA%\gitree\cache` on
Windows, `~/.cache/gitree` elsewhere) and reuses it after that. If the download
fails and there is no cache, it falls back to a CDN `<script>` tag.

## Requirements

- Python 3 (standard library only: `subprocess`, `json`, `webbrowser`,
  `argparse`, `urllib`).
- git on your `PATH`.

Drop `gitree.py` somewhere on your `PATH` (optionally rename it to `gitree`).

## Reading the diagram

- **Boxes** are versions of the file. Each shows the short hash, author, date,
  and the truncated commit subject. A colored badge shows any branch/tag that
  decorates that commit.
- **The root** (top) is the file's birth; time flows downward.
- **Lanes** (columns) are branches, color-coded. The mainline stays in one
  column; branch-offs get their own.
- **Solid edges** are normal parent -> child links. **Dashed edges** are merges
  (a version with two parents).
- Scroll to zoom, drag to pan, hover a box for the full hash, message, and refs.

## How it works (and the honest caveats)

### Which commits show up

gitree runs, roughly:

```
git log --all --full-history -M --date=iso \
  --pretty='%H|%P|%an|%ad|%D|%s' -- <file>
```

- `--all` walks every ref, so the tree is cross-branch, not just `HEAD`'s
  ancestry.
- `--full-history` keeps merge topology even when the merge commit itself did
  not change the file. This matters: with git's default history simplification,
  PR-style "merge branch into main" commits are pruned for a file, which
  flattens the tree and hides the branch structure. `--full-history` recovers
  the real fan-out.

### The DAG (reparenting)

Because `--full-history` reports each commit's *original* parents, a parent may
be a commit that never touched the file and so isn't in our set. gitree walks
the full commit graph (`git rev-list --all --parents`) to reparent each selected
version onto its **nearest selected ancestors**, then applies a transitive
reduction to drop redundant shortcut edges. The result is a connected,
readable per-file DAG. A side effect: a raw merge only stays a two-parent node
when *both* sides actually contributed a version of the file, which is the
honest thing to show.

### Lanes / branch assignment is a heuristic

This is the hard part, and it is best-effort. In git a commit does not belong to
a branch: branches are movable pointers, and a commit can be reachable from
many. ClearCase was different (a version explicitly lived on a named branch), so
it got clean branch rows for free. We do not have that, so gitree guesses:

- Rows are **generations** (longest path from the root), so every edge points
  strictly downward.
- The **mainline lane** is chosen by following, at each split, the child whose
  history runs furthest downstream. This keeps the trunk in a single column
  instead of letting a short dead-end side branch steal it.
- Lanes are **named** from `%D` branch decorations, preferring `main`/`master`
  when present. When no file-touching commit on a lane carries a branch ref, the
  lane is labeled with whatever decoration was found (or left unlabeled).

Consequences to be aware of:

- Lane **names** reflect the decorations git actually reports for
  file-touching commits. If `main`'s tip did not touch the file, the mainline
  lane may be labeled with some other branch that did. That is expected.
- Lanes are **packed**: two unrelated short branches that never overlap in time
  can share a column. They are still distinct runs; they just reuse lane space.
- Rename-following is best-effort. `-M` detects renames, but git cannot cleanly
  combine `--follow` with `--full-history`, so a file that was renamed may split
  its history at the rename in some repos.

None of this affects which versions or merges are shown, only which column they
land in and what the column is called.

## Project layout

- `gitree.py` - the whole tool, single file, stdlib-only.
- `README.md` - this file.

## Roadmap

Phase 1 (done): correct cross-branch per-file DAG, merge handling, D3 render
with lanes, colors, distinct merge edges, zoom/pan/hover, standalone HTML.

Phase 2 (visual tuning): denser layouts for long histories, smarter lane
packing and labels, optional time-scaled rows, and tuning against more real
repos.
