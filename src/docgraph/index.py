"""
Build the DocGraph SQLite/FTS5 index from a repo's markdown corpus.

Schema decisions each trace to a specific finding from the audit phase
(three real corpora: trading-dashboard, veto-webapp, rl-stocks):

  - contentless FTS5 + porter stemming     -> the repo is the source of
    truth; re-read bodies from disk at pack-assembly time, don't store
    twice. Porter so "authenticate" matches "authentication" w/o embeddings.
  - title stored SEPARATELY from a disambiguated indexed_title -> rl-stocks
    had 26- and 31-way H1 title collisions on generated reports; when a
    title repeats within a project we append the path stem so FTS ranking
    can tell them apart.
  - edges table = parent-directory co-location, NOT frontmatter related:
    -> link_coverage_pct was ~0-7% across every repo, so explicit links
    are a dead signal. Co-location scoped to IMMEDIATE parent (results/
    stage2_h4/ is meaningful; all of results/ is not — the rl-stocks
    102-file sessions/ dir proved whole-top-level-dir is just noise).
  - content_hash + a >20 byte guard on dedupe -> empty files trivially
    share the empty-string hash; that was a false positive in rl-stocks.
"""
import hashlib
import re
import json
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path, PurePosixPath

import frontmatter  # python-frontmatter

from .code_chunks import CodeChunk
from .code_chunks import build_chunks as _build_code_chunks
from .code_chunks import is_chunking_candidate as _is_code_chunking_candidate
from .code_refs import (
    CODE_EXTENSIONS, MAX_CODE_REFS_PER_DOC, extract_code_mentions, extract_symbol_mentions,
    resolve_code_ref_detailed, resolve_symbol_ref, split_code_key,
)
from .discover import _excluded, discover  # the validated 4-bucket rule
from .links import (MAX_LINK_FANOUT, build_wikilink_index, extract_links,
                    extract_wikilinks, is_attachment, wiki_candidates, resolve_link, resolve_wikilink)
from .sections import is_chunking_candidate, split_sections, token_est as _token_est_shared

H1_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
MIN_DEDUPE_BYTES = 20  # guard against empty/near-empty files trivially
                        # sharing the empty-string hash (real rl-stocks finding)


def _token_est(text: str) -> int:
    # Cheap heuristic, matches what the audit used. Swap for tiktoken later
    # if pack budgeting needs to be exact rather than approximate.
    return len(text) // 4


def _dedupe_by_hash(rows: list[dict]) -> tuple[list[dict], int]:
    # Same content at multiple paths (the .claude/ vs .agents/ skill mirror
    # is the concrete case that motivated this) previously got indexed and
    # chunked separately, so a context pack could return the identical text
    # twice — confirmed on real output, burning ~half the token budget on
    # zero new information. Keep one canonical copy (first path, sorted, for
    # determinism); drop the rest before they ever reach docs/chunks/FTS.
    by_hash: dict[str, list[dict]] = {}
    for r in rows:
        if r["bytes"] < MIN_DEDUPE_BYTES:
            by_hash.setdefault(f'unique:{r["path"]}', []).append(r)  # never dedupe trivial files against each other
        else:
            by_hash.setdefault(r["hash"], []).append(r)
    kept, dropped = [], 0
    for group in by_hash.values():
        group.sort(key=lambda r: r["path"])
        kept.append(group[0])
        dropped += len(group) - 1
    kept.sort(key=lambda r: r["path"])
    return kept, dropped


def _resolve_title(post: frontmatter.Post, body: str, path: Path) -> str:
    if "title" in post.metadata:
        return str(post.metadata["title"]).strip()
    m = H1_RE.search(body)
    return m.group(1).strip() if m else path.stem


def build(repo_root: Path, db_path: Path, exclude_buckets: set[str] | None = None,
          include_all: bool = False) -> dict:
    repo_root = repo_root.resolve()
    if not repo_root.is_dir():
        raise NotADirectoryError(repo_root)
    db_path = Path(db_path)
    with tempfile.NamedTemporaryFile(dir=db_path.parent, prefix=db_path.name + ".", delete=False) as f:
        temp = Path(f.name)
    try:
        with closing(sqlite3.connect(temp)) as conn:
            result = _populate(conn, repo_root, db_path, exclude_buckets, include_all)
            _validate(conn, result["files"] + result["code_files_indexed"])
        for attempt in range(6):
            try:
                temp.replace(db_path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * 2**attempt)
        return result
    finally:
        temp.unlink(missing_ok=True)


def _validate(conn: sqlite3.Connection, expected: int) -> None:
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")
    if conn.execute("SELECT count(*) FROM docs").fetchone()[0] != expected:
        raise ValueError("Document count mismatch")
    endpoints = {row[0] for row in conn.execute("SELECT path FROM docs")}
    endpoints.update(row[0] for row in conn.execute(
        "SELECT path || '#' || heading FROM chunks WHERE heading IS NOT NULL"))
    for (meta,) in conn.execute("SELECT metadata FROM viewer"):
        if not endpoints.issuperset(json.loads(meta)["targets"]):
            raise ValueError("Invalid viewer target")
    for source, target in conn.execute("SELECT source, target FROM edges"):
        if source not in endpoints or target not in endpoints:
            raise ValueError(f"Invalid edge {source} -> {target}")


def _populate(conn: sqlite3.Connection, repo_root: Path, db_path: Path,
              exclude_buckets: set[str] | None, include_all: bool) -> dict:
    conn.executescript(DROP + SCHEMA)  # always rebuild clean — no stale-state carryover

    discovered = discover(repo_root, exclude_buckets or set(), include_all)
    rows = []
    for path, bucket in discovered:
        raw = path.read_text(encoding="utf-8", errors="replace")
        post = frontmatter.loads(raw)
        body = post.content
        tags = post.get("tags") or []
        if not isinstance(tags, list):
            tags = str(tags).replace(",", " ").split()
        rel = path.relative_to(repo_root).as_posix()
        rows.append({
            "path": rel,
            "tags": [str(t).strip().lstrip("#").lower() for t in tags if str(t).strip()],
            "modified": path.stat().st_mtime,
            "parent": PurePosixPath(rel).parent.as_posix(),
            "bucket": bucket,
            "title": _resolve_title(post, body, path),
            "body": body,
            "hash": hashlib.sha256(raw.encode()).hexdigest()[:12],
            "bytes": len(raw),
            "token_est": _token_est(raw),
        })

    rows, dupes_dropped = _dedupe_by_hash(rows)

    _disambiguate_titles(rows)          # rl-stocks collision fix
    _insert(conn, rows)
    edge_result = _build_colocation_edges(conn, rows)  # decision B, parent-scoped, size-capped
    link_result = _build_link_edges(conn, rows)  # V2: directional, doc-level, hub-capped
    code_result = _build_code_edges(conn, repo_root, rows, include_all)  # V3/V4: directional, doc-level, hub-capped

    conn.commit()
    stats = {
        "files": len(rows), "edges": edge_result["edges"], "db": str(db_path),
        "duplicates_dropped": dupes_dropped,
        "colocation_groups_skipped": edge_result["skipped_groups"],
        "files_with_no_colocation_edges": edge_result["skipped_files"],
        "link_edges": link_result["edges"],
        "dead_links": link_result["dead_links"],
        "link_hub_docs_skipped": link_result["hub_docs_skipped"],
        "code_edges": code_result["edges"],
        "code_files_indexed": code_result["code_files_indexed"],
        "dead_code_refs": code_result["dead_code_refs"],
        "ambiguous_code_refs": code_result["ambiguous_code_refs"],
        "code_hub_docs_skipped": code_result["hub_docs_skipped"],
        "code_hub_refs": code_result["hub_refs"],
        "code_resolved_by_method": code_result["resolved_by_method"],
        "symbol_edges": code_result["symbol_edges"],
    }
    return stats


def _disambiguate_titles(rows: list[dict]) -> None:
    # Within a (parent-dir) group, if a title repeats, append the stem so
    # the INDEXED title is unique even when the H1 isn't.
    seen: dict[tuple[str, str], int] = {}
    for r in rows:
        key = (r["parent"], r["title"])
        seen[key] = seen.get(key, 0) + 1
    for r in rows:
        key = (r["parent"], r["title"])
        if seen[key] > 1:
            r["indexed_title"] = f'{r["title"]} ({Path(r["path"]).stem})'
        else:
            r["indexed_title"] = r["title"]


def _insert(conn: sqlite3.Connection, rows: list[dict]) -> None:
    for r in rows:
        cur = conn.execute(
            "INSERT INTO docs(path,parent,bucket,title,indexed_title,hash,bytes,token_est) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (r["path"], r["parent"], r["bucket"], r["title"],
             r["indexed_title"], r["hash"], r["bytes"], r["token_est"]),
        )
        doc_id = cur.lastrowid

        # Only actually split when it clears the same bar the audit used
        # (>2000 tokens AND >=2 H2s) — everything else stays one whole-file
        # chunk, unchanged from before this fix.
        sections = split_sections(r["body"]) if is_chunking_candidate(r["body"]) else [(None, r["body"])]

        for heading, text in sections:
            display_title = r["indexed_title"] if heading is None else f'{r["indexed_title"]} \u00a7 {heading}'
            # Matching title deliberately narrower than display title: a
            # section chunk matches on its OWN heading, not the file's
            # overall title — otherwise any query word that happens to hit
            # the file's title (e.g. "exit" matching "Exit Signal TODO
            # Plan") pulls back EVERY section of that file once OR-fallback
            # kicks in, defeating the whole point of chunking.
            fts_title = heading if heading is not None else r["indexed_title"]
            cc = conn.execute(
                "INSERT INTO chunks(doc_id,path,heading,indexed_title,token_est) VALUES(?,?,?,?,?)",
                (doc_id, r["path"], heading, display_title, _token_est_shared(text)),
            )
            conn.execute(
                "INSERT INTO docs_fts(rowid,indexed_title,body) VALUES(?,?,?)",
                (cc.lastrowid, fts_title, text),
            )


MAX_COLOCATION_GROUP = 10
# Above this, "same directory" stops being a meaningful relatedness signal
# and starts being noise — a 31-file docs/ folder isn't one relationship,
# it's 465 unrelated pairs. No edges beats wrong edges; these files still
# get found via FTS, they just don't get an artificial relevance boost
# from a neighbor that happens to share a folder.


def _build_colocation_edges(conn: sqlite3.Connection, rows: list[dict]) -> dict:
    by_parent: dict[str, list[str]] = {}
    for r in rows:
        by_parent.setdefault(r["parent"], []).append(r["path"])
    n, skipped_groups, skipped_files = 0, 0, 0
    for paths in by_parent.values():
        if len(paths) < 2:
            continue
        if len(paths) > MAX_COLOCATION_GROUP:
            skipped_groups += 1
            skipped_files += len(paths)
            continue
        for i, a in enumerate(paths):
            for b in paths[i + 1:]:
                conn.execute(
                    "INSERT OR IGNORE INTO edges(source,target,kind,weight) VALUES(?,?,?,?)",
                    (a, b, "colocation", 1.0),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO edges(source,target,kind,weight) VALUES(?,?,?,?)",
                    (b, a, "colocation", 1.0),
                )
                n += 2
    return {"edges": n, "skipped_groups": skipped_groups, "skipped_files": skipped_files}


def _build_link_edges(conn: sqlite3.Connection, rows: list[dict]) -> dict:
    # Directional, doc-level only (no kind='link_section' — heading-anchor
    # resolution isn't reliable enough to be worth the false-edge risk, and
    # co-location is already doc-level so this keeps retrieve()'s neighbor
    # lookups the same shape for both edge kinds). A link is an asymmetric
    # authorial signal (A cites B; B doesn't thereby cite A back), unlike
    # co-location's symmetric same-folder relationship — no reverse insert.
    known_paths = {r["path"] for r in rows}
    wiki_index = build_wikilink_index(known_paths)
    n, dead_links, hub_docs_skipped = 0, 0, 0
    for r in rows:
        targets: set[str] = set()
        for raw_target, _anchor in extract_links(r["body"]):
            target = resolve_link(r["path"], raw_target, known_paths)
            if target is None:
                dead_links += 1
            elif target != r["path"]:
                targets.add(target)
        issues = {}
        for name in extract_wikilinks(r["body"]):
            target = resolve_wikilink(name, wiki_index, r["path"])
            if target is None and not is_attachment(name):
                candidates = wiki_candidates(name, wiki_index, r["path"])
                issues[name] = dict(kind="ambiguous" if candidates else "missing",
                                    matches=candidates or wiki_index.get(name.lower().removesuffix(".md").split("/")[-1], []))
            if target is None and is_attachment(name):
                continue
            if target is None:
                dead_links += 1
            elif target != r["path"]:
                targets.add(target)
        meta = dict(tags=r["tags"], modified=r["modified"], issues=issues, targets=sorted(targets))
        conn.execute("INSERT INTO viewer VALUES (?,?)", (r["path"], json.dumps(meta)))
        if len(targets) > MAX_LINK_FANOUT:
            # A link-hub doc (INDEX.md/README linking to nearly everything)
            # isn't MAX_LINK_FANOUT individually meaningful relationships —
            # skip the whole doc's link edges rather than truncate an
            # arbitrary subset, same rule _build_colocation_edges uses.
            hub_docs_skipped += 1
            continue
        for target in targets:
            conn.execute(
                "INSERT OR IGNORE INTO edges(source,target,kind,weight) VALUES(?,?,?,?)",
                (r["path"], target, "link", 1.0),
            )
            n += 1
    return {"edges": n, "dead_links": dead_links, "hub_docs_skipped": hub_docs_skipped}


def _discover_code_files(repo_root: Path, vault: bool = False) -> set[str]:
    found = set()
    for ext in CODE_EXTENSIONS:
        for p in repo_root.rglob(f"*.{ext}"):
            rel = p.relative_to(repo_root)
            if _excluded(p, repo_root, vault):
                continue
            found.add(rel.as_posix())
    return found


HUB_NAME_FANOUT = 5
# V4: a module-level name referenced by more than this many chunks in one
# file gets NO symbol edges from that name at all — skip-not-truncate, same
# rule as MAX_LINK_FANOUT/MAX_CODE_REFS_PER_DOC/MAX_COLOCATION_GROUP. Added
# after a real-corpus fanout audit (docs/HANDOFF.md's V4 entry) found a
# Flask `app`-style singleton referenced by every chunk in a file, which
# would otherwise wire the whole file into one clique and make retrieve()'s
# MAX_SYMBOL_FANOUT trip on every seed touching that file.


def _code_chunks_for(
    code_path: str, repo_root: Path, cache: dict[str, tuple],
) -> tuple[str, list[CodeChunk], dict[str, set[str]], dict[str, str]]:
    """Read + chunk one code file, memoized per index run so a file
    referenced by multiple docs is only ever parsed once (preserves the
    existing "reference-driven, not index-all-code" principle — this is
    only ever called for files some doc already filename-references)."""
    if code_path in cache:
        return cache[code_path]
    body = (repo_root / code_path).read_text(encoding="utf-8", errors="replace")
    if _is_code_chunking_candidate(body):
        chunks, used_names, defining_heading = _build_code_chunks(body)
    else:
        chunks = [CodeChunk(None, body, _token_est_shared(body))]
        used_names, defining_heading = {}, {}
    result = (body, chunks, used_names, defining_heading)
    cache[code_path] = result
    return result


def _build_code_edges(conn: sqlite3.Connection, repo_root: Path, rows: list[dict], vault: bool = False) -> dict:
    # Reference-driven: a code file only gets inserted into docs/chunks if at
    # least one doc actually mentions it — this is not "index all code in
    # the repo." No docs_fts row for code chunks, which is the key mechanism
    # that keeps code out of FTS seeding/co-location matching entirely
    # (_SEED_SQL/_NEIGHBOR_SQL both join through docs_fts, so a code chunk
    # with no FTS row is structurally unreachable except via the code_ref
    # edge). Code chunks instead get a row in the separate code_fts table —
    # a relevance signal used only to ORDER code_ref/code-neighbor results
    # once they're already reachable, never to seed or gate them. Code files
    # skip the generic dedup/co-location pipeline entirely — a fully
    # separate insertion path so this can't destabilize the existing
    # markdown pipeline.
    known_code_paths = _discover_code_files(repo_root, vault)
    doc_paths = {r["path"] for r in rows}

    n, dead_refs, ambiguous_refs, hub_docs_skipped = 0, 0, 0, 0
    # Per-mention occurrence counts by how each resolved (V5 instrumentation).
    method_counts = {"exact": 0, "rooted": 0, "suffix": 0, "basename": 0, "scoped": 0, "depth": 0}
    inserted: dict[str, int] = {}  # code path -> doc_id
    per_doc_targets: dict[str, set[str]] = {}
    chunk_cache: dict[str, tuple] = {}
    # Visualizer/diagnostic audit trail: one row per distinct (doc, mention).
    audit_rows: dict[tuple[str, str], tuple] = {}
    hub_rows: list[tuple[str, str, int]] = []

    for r in rows:
        filename_targets: set[str] = set()
        for raw_target in extract_code_mentions(r["body"]):
            resolved, status, method, n_candidates = resolve_code_ref_detailed(
                r["path"], raw_target, known_code_paths)
            audit_rows[(r["path"], raw_target)] = (
                r["path"], raw_target, status, method, resolved, n_candidates)
            if status == "dead":
                dead_refs += 1
            elif status == "ambiguous":
                ambiguous_refs += 1
            elif resolved is not None:
                method_counts[method] += 1
                if resolved not in doc_paths:
                    filename_targets.add(resolved)

        # V4: try to sharpen each filename target into a specific symbol
        # chunk via backticked symbol mentions in the same doc. A mention
        # resolving into exactly one (file, heading) pair replaces that
        # file's bare-path target with a "path#heading" composite; 2+
        # matches across different candidate files is tracked as ambiguous
        # (same bucket as a filename ambiguity — could be made real by
        # disambiguating); 0 matches is not evidence of anything and is
        # silently dropped, leaving the bare-path (V3) fallback in place.
        symbol_targets: set[str] = set()
        resolved_symbol_files: set[str] = set()
        if filename_targets:
            for mention in extract_symbol_mentions(r["body"]):
                matches = []
                for code_path in filename_targets:
                    try:
                        _, chunks, _, _ = _code_chunks_for(code_path, repo_root, chunk_cache)
                    except OSError:
                        continue
                    headings = {c.heading for c in chunks if c.heading is not None}
                    heading = resolve_symbol_ref(mention, headings)
                    if heading is not None:
                        matches.append((code_path, heading))
                if len(matches) == 1:
                    code_path, heading = matches[0]
                    symbol_targets.add(f"{code_path}#{heading}")
                    resolved_symbol_files.add(code_path)
                elif len(matches) > 1:
                    ambiguous_refs += 1

        targets = (filename_targets - resolved_symbol_files) | symbol_targets
        if not targets:
            continue
        if len(targets) > MAX_CODE_REFS_PER_DOC:
            # Same skip-entirely-not-truncate rule as link/colocation hubs —
            # no evidence yet for which N of a doc's code refs matter more.
            hub_docs_skipped += 1
            hub_rows.append((r["path"], "code", len(targets)))
            continue
        per_doc_targets[r["path"]] = targets

    referenced_files = {
        split_code_key(t)[0]
        for targets in per_doc_targets.values()
        for t in targets
    }
    for code_path in referenced_files:
        if code_path in inserted:
            continue
        try:
            body, chunks, used_names, defining_heading = _code_chunks_for(code_path, repo_root, chunk_cache)
        except OSError:
            continue
        filename = Path(code_path).name
        cur = conn.execute(
            "INSERT INTO docs(path,parent,bucket,title,indexed_title,hash,bytes,token_est) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (code_path, PurePosixPath(code_path).parent.as_posix(), "code", filename, filename,
             hashlib.sha256(body.encode()).hexdigest()[:12], len(body), _token_est(body)),
        )
        doc_id = cur.lastrowid
        for c in chunks:
            # § for the file-boundary separator (matches _insert's markdown
            # convention), " > " reserved for intra-file nesting (matches
            # code_chunks.py's "Class > method" heading shape) — same two
            # separators, same meaning, in both pipelines.
            indexed_title = filename if c.heading is None else f"{filename} § {c.heading}"
            cc = conn.execute(
                "INSERT INTO chunks(doc_id,path,heading,indexed_title,token_est) VALUES(?,?,?,?,?)",
                (doc_id, code_path, c.heading, indexed_title, c.token_est),
            )
            # Narrower fts_title rule mirrors _insert's docs_fts convention
            # (:169): the chunk's own heading only, filename for the
            # preamble. The filename is constant across every chunk of a
            # file, so putting it in every row's title would add an
            # identical term to every in-file score, flattening exactly the
            # ranking this table exists to provide — and a code task usually
            # *does* mention the filename (that's why the code_ref edge
            # exists), so it would match every chunk equally and collapse
            # back to document order through the tiebreak.
            fts_title = c.heading if c.heading is not None else filename
            conn.execute(
                "INSERT INTO code_fts(rowid,indexed_title,body) VALUES(?,?,?)",
                (cc.lastrowid, fts_title, c.text),
            )
        inserted[code_path] = doc_id

        # V4: kind='symbol' edges from this file's shared module-level
        # names. A def/class's own chunk is always a participant for its
        # own name (defining_heading) — this is what connects a function to
        # its sole caller even when the function never references itself.
        participants: dict[str, set[str]] = {}
        for heading, names in used_names.items():
            for name in names:
                participants.setdefault(name, set()).add(heading)
        for name, heading in defining_heading.items():
            participants.setdefault(name, set()).add(heading)

        for name, headings in participants.items():
            if len(headings) > HUB_NAME_FANOUT:
                # Hub name (e.g. a Flask `app`, a shared `logger`) — skip
                # entirely rather than connect nearly the whole file.
                continue
            ordered = sorted(headings)
            for i, h1 in enumerate(ordered):
                for h2 in ordered[i + 1:]:
                    key1, key2 = f"{code_path}#{h1}", f"{code_path}#{h2}"
                    conn.execute(
                        "INSERT OR IGNORE INTO edges(source,target,kind,weight) VALUES(?,?,?,?)",
                        (key1, key2, "symbol", 1.0),
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO edges(source,target,kind,weight) VALUES(?,?,?,?)",
                        (key2, key1, "symbol", 1.0),
                    )

    for source, targets in per_doc_targets.items():
        for target in targets:
            # A discovered file can become unreadable before it is inserted.
            # Never persist a reference to a code node/chunk that does not
            # exist in this rebuild.
            code_path, _heading = split_code_key(target)
            if code_path not in inserted:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO edges(source,target,kind,weight) VALUES(?,?,?,?)",
                (source, target, "code_ref", 1.0),
            )
            n += 1

    conn.executemany(
        "INSERT INTO code_ref_audit(source,mention,status,method,target,candidates) VALUES(?,?,?,?,?,?)",
        audit_rows.values(),
    )
    conn.executemany("INSERT INTO hub_skips(source,kind,refs) VALUES(?,?,?)", hub_rows)

    symbol_edges = conn.execute("SELECT COUNT(*) FROM edges WHERE kind='symbol'").fetchone()[0]

    return {
        "edges": n, "code_files_indexed": len(inserted),
        "dead_code_refs": dead_refs, "ambiguous_code_refs": ambiguous_refs,
        "hub_docs_skipped": hub_docs_skipped,
        "hub_refs": {path: refs for path, _kind, refs in hub_rows},
        "resolved_by_method": method_counts,
        "symbol_edges": symbol_edges,
    }


DROP = """
DROP TABLE IF EXISTS docs;
DROP TABLE IF EXISTS chunks;
DROP TABLE IF EXISTS viewer;
DROP TABLE IF EXISTS edges;
DROP TABLE IF EXISTS docs_fts;
DROP TABLE IF EXISTS code_ref_audit;
DROP TABLE IF EXISTS hub_skips;
DROP TABLE IF EXISTS code_fts;
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS viewer(path TEXT PRIMARY KEY REFERENCES docs(path), metadata TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS docs (
    id            INTEGER PRIMARY KEY,
    path          TEXT UNIQUE NOT NULL,
    parent        TEXT NOT NULL,
    bucket        TEXT NOT NULL,
    title         TEXT,
    indexed_title TEXT,
    hash          TEXT NOT NULL,
    bytes         INTEGER,
    token_est     INTEGER
);
CREATE TABLE IF NOT EXISTS chunks (
    id            INTEGER PRIMARY KEY,
    doc_id        INTEGER NOT NULL REFERENCES docs(id),
    path          TEXT NOT NULL,
    heading       TEXT,
    indexed_title TEXT,
    token_est     INTEGER
);
CREATE TABLE IF NOT EXISTS edges (
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    kind   TEXT NOT NULL,
    weight REAL DEFAULT 1.0,
    PRIMARY KEY (source, target, kind)
);
-- Diagnostics only (never read by retrieve()): how each doc->code filename
-- mention resolved, and which docs the hub rule discarded whole. Feeds the
-- visualizer and the V5 validation gate's counters.
CREATE TABLE IF NOT EXISTS code_ref_audit (
    source     TEXT NOT NULL,
    mention    TEXT NOT NULL,
    status     TEXT NOT NULL,   -- resolved | ambiguous | dead
    method     TEXT,            -- exact | basename | scoped | depth (resolved only)
    target     TEXT,
    candidates INTEGER,
    PRIMARY KEY (source, mention)
);
CREATE TABLE IF NOT EXISTS hub_skips (
    source TEXT NOT NULL,
    kind   TEXT NOT NULL,
    refs   INTEGER NOT NULL,
    PRIMARY KEY (source, kind)
);
CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
    indexed_title, body,
    content='', tokenize='porter'
);
CREATE VIRTUAL TABLE IF NOT EXISTS code_fts USING fts5(
    indexed_title, body, content='', tokenize='porter'
);
"""

if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Build the DocGraph SQLite/FTS5 index.")
    p.add_argument("repo_root", type=Path)
    p.add_argument("db_path", type=Path)
    p.add_argument("--exclude-bucket", action="append", default=[],
                    choices=["root", "docs", "skills", "subdir-allcaps"])
    p.add_argument("--all-markdown", action="store_true",
                   help="also index every other .md (Obsidian-style vaults); bucket 'vault'")
    args = p.parse_args()
    result = build(args.repo_root, args.db_path, set(args.exclude_bucket), args.all_markdown)
    print(f"Indexed {result['files']} files, {result['edges']} co-location edges -> {result['db']}")
    if result["duplicates_dropped"]:
        print(f"  ({result['duplicates_dropped']} byte-identical duplicate files skipped — "
              f"kept one canonical copy each)")
    if result["colocation_groups_skipped"]:
        print(f"  ({result['colocation_groups_skipped']} directories over "
              f"{MAX_COLOCATION_GROUP} files skipped for co-location — "
              f"{result['files_with_no_colocation_edges']} files get no "
              f"co-location edges, FTS-only retrieval still applies)")
    print(f"  {result['link_edges']} link edges, {result['dead_links']} dead links")
    if result["link_hub_docs_skipped"]:
        print(f"  ({result['link_hub_docs_skipped']} docs over {MAX_LINK_FANOUT} "
              f"resolved links skipped as link hubs — no link edges from them)")
    print(f"  {result['code_edges']} code_ref edges, {result['code_files_indexed']} code files indexed, "
          f"{result['dead_code_refs']} dead code refs, {result['ambiguous_code_refs']} ambiguous code refs")
    m = result["code_resolved_by_method"]
    print(f"  code ref resolution (mentions): exact={m['exact']} rooted={m['rooted']} suffix={m['suffix']} basename={m['basename']} "
          f"scoped={m['scoped']} depth={m['depth']} ambiguous={result['ambiguous_code_refs']}")
    if result["code_hub_docs_skipped"]:
        print(f"  ({result['code_hub_docs_skipped']} docs over {MAX_CODE_REFS_PER_DOC} "
              f"resolved code refs skipped as code hubs — no code_ref edges from them)")
        for path, refs in sorted(result["code_hub_refs"].items(), key=lambda kv: -kv[1]):
            print(f"      hub-skipped: {path} ({refs} distinct resolved refs)")
    print(f"  {result['symbol_edges']} symbol edges (V4, intra-file, "
          f"HUB_NAME_FANOUT={HUB_NAME_FANOUT})")
