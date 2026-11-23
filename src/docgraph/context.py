"""
The context broker: task string -> ranked, token-budgeted markdown pack.

Two fixes folded in here, both driven by a real failure case (task: write
ExitManager tests; got EXIT_SIGNAL_TODO.md at 43% of budget mostly-irrelevant
content, plus PHASE1_INFRASTRUCTURE.md — an unrelated Foundry telemetry doc
that only shares generic words like "reset"/"boundary" with the task):

  1. Chunk-level retrieval. Long catalog-style docs (chunking_candidate at
     index time) are indexed per-H2-section, not as one FTS row. A task
     that matches one section pulls just that section into the pack,
     not the surrounding 200 irrelevant lines.
  2. AND-first, OR-fallback query. A plain OR-of-all-words query means any
     doc sharing even one generic word with the task can seed the pack.
     Try requiring every significant word first (rare co-occurrence = high
     precision); only widen to OR if that's too strict to seed anything.
     This is also what makes neighbor expansion safe: a co-located neighbor
     only gets pulled in if it clears the SAME query bar as a real seed
     would, not just because it happens to share a directory.
"""
import hashlib
import json
import posixpath
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import frontmatter

from .code_chunks import extract_chunk as _extract_code_chunk
from .code_refs import CODE_EXTENSIONS, split_code_key
from .sections import extract_section


class IndexStaleError(RuntimeError):
    """The repository no longer matches the content used to build an index."""


def _source_hash(raw: str) -> str:
    """Match index.py's persisted, truncated source hash exactly."""
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def _require_schema(conn: sqlite3.Connection) -> None:
    """Raise (not silently degrade) when an old index predates code_fts.

    Retrieval on a `db/*.db` built before this table would otherwise hit
    `sqlite3.OperationalError: no such table` partway through retrieve(), or
    worse, only on the code_ref path — after _require_fresh_sources already
    passed. Same rebuild-only contract as docs/INDEXING.md; every existing
    caller already handles IndexStaleError.
    """
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='code_fts'"
    ).fetchone()
    if row is None:
        raise IndexStaleError(
            "index predates the code_fts relevance table; rebuild it with "
            "`python -m docgraph.index <repo_root> <db_path>`"
        )


def _require_fresh_sources(conn: sqlite3.Connection, repo_root: Path) -> None:
    """Fail before ranking when indexed source content has changed or vanished.

    Chunk bodies are intentionally not stored in SQLite. Rendering against a
    changed working tree could otherwise silently select a different section
    or fall back to the entire file when an indexed heading disappears.
    """
    stale: list[str] = []
    unreadable: list[str] = []
    for row in conn.execute("SELECT path, hash FROM docs ORDER BY path"):
        try:
            raw = (repo_root / row["path"]).read_text(encoding="utf-8", errors="replace")
        except OSError:
            unreadable.append(row["path"])
            continue
        if _source_hash(raw) != row["hash"]:
            stale.append(row["path"])

    if stale or unreadable:
        details = []
        if stale:
            details.append("changed: " + ", ".join(stale[:3]))
        if unreadable:
            details.append("missing/unreadable: " + ", ".join(unreadable[:3]))
        extra = len(stale) + len(unreadable) - 3
        suffix = f" (+{extra} more)" if extra > 0 else ""
        raise IndexStaleError(
            "index is stale relative to the source repository ("
            + "; ".join(details)
            + suffix
            + "); rebuild it with `python -m docgraph.index <repo_root> <db_path>`"
        )

_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
# Bare file extensions never carry topical content — they only ever show up
# in a task string because a target/reference filename was mentioned, and
# they can never appear in existing prose. Under AND-first this makes them
# an impossible-to-satisfy constraint that forces every such task into
# OR-fallback regardless of how well the rest of the words would've matched.
_EXTENSION_STOPWORDS = {
    "py", "js", "ts", "jsx", "tsx", "md", "json", "yaml", "yml",
    "txt", "sh", "toml", "cfg", "ini", "html", "css", "sql",
}


def _fts_words(task: str) -> list[str]:
    seen, out = set(), []
    for w in _WORD_RE.findall(task.lower()):
        if len(w) > 1 and w not in seen and w not in _EXTENSION_STOPWORDS:
            seen.add(w)
            out.append(w)
    return out


def _fts_query(words: list[str], mode: str) -> str:
    if not words:
        return '""'
    return (" AND " if mode == "AND" else " OR ").join(words)


_SEED_SQL = (
    "SELECT c.id, c.path, c.indexed_title, c.token_est, c.heading, bm25(docs_fts) AS score "
    "FROM docs_fts JOIN chunks c ON c.id = docs_fts.rowid "
    "WHERE docs_fts MATCH ? ORDER BY score LIMIT ?"
)
_NEIGHBOR_SQL = (
    "SELECT c.id, c.path, c.indexed_title, c.token_est, c.heading, bm25(docs_fts) AS score "
    "FROM docs_fts JOIN chunks c ON c.id = docs_fts.rowid "
    "WHERE docs_fts MATCH ? AND c.path = ? ORDER BY score LIMIT 1"
)
# No FTS gate — unconditional inclusion is the entire point of a link edge
# (V1's neighbor rule requires the SAME query bar every seed clears; a link
# recovers exactly the case where a relevant target shares no vocabulary
# with the task, so gating it on that vocabulary would defeat it). The
# LEFT JOIN orders, it never filters: a `WHERE ... MATCH` would drop
# non-matching targets and turn this tier back into the gated one it
# exists not to be.
#
# Supersedes the original rationale, which took the target's first chunk
# in document order as a proxy for "where a reader following the link
# would land." That was reasonable while inclusion carried no query — but
# the proxy was wrong about its own premise. A reader following a link
# does not read the target from the top; they scan for the part that
# answers the question they followed it with. The task string IS that
# question, and docs_fts has always had a row for every chunk of every
# link target (_insert, index.py:146-176; rowid == chunks.id), so the
# signal was available the whole time and simply was not consulted. bm25
# is negative (lower = better); non-matches sort last via
# (m.score IS NULL) and c.id breaks the tie, so a target matching nothing
# still returns bit-for-bit the row the old `ORDER BY c.id LIMIT 1`
# returned.
#
# Query mode is OR, unconditionally, and for a different reason than the
# code tier's OR. AND does match prose, so "AND matches ~no code chunks"
# does not transfer. The reason is this tier's premise: a link edge earns
# its place on targets LEXICALLY DISJOINT from the task
# (link_fixtures.json's organic cases sit at jaccard 0.10-0.33). AND
# demands every task word in one chunk, so on exactly those targets every
# score is NULL, ordering collapses to c.id, and the fix no-ops on the
# cases that motivated it. OR costs nothing here because this is not an
# admission decision -- the target is already in the pack and the only
# question is which of its sections wins the one slot, so a generic
# shared word scores about equally across siblings and IDF does the
# discriminating. Mode tracks the seeds only in the neighbor tier
# (see neighbor_query above), where it gates.
_LINK_SQL = (
    "SELECT c.id, c.path, c.indexed_title, c.token_est, c.heading, m.score AS score "
    "FROM chunks c "
    "LEFT JOIN (SELECT rowid AS rid, bm25(docs_fts) AS score "
    "           FROM docs_fts WHERE docs_fts MATCH ?) m ON m.rid = c.id "
    "WHERE c.path = ? "
    "ORDER BY (m.score IS NULL), m.score, c.id LIMIT 1"
)
# Per-path best score, mirroring _CODE_PATH_SCORE_SQL -- sorts link targets
# by relevance before MAX_LINK_NEIGHBORS_PER_SEED truncates, so the cap
# cuts by relevance instead of by filename. LIMIT -1 is the same
# anti-flattening guard _CODE_PATH_SCORE_SQL needs: without it, SQLite's
# query planner flattens this subquery into the outer GROUP BY and bm25()
# loses the query context it needs, raising "unable to use function bm25
# in the requested context". Unlike the code tier's version, this table
# has no #symbol suffix to strip -- link targets are always plain doc
# paths -- so no split_code_key equivalent is needed on the result.
_LINK_PATH_SCORE_SQL = (
    "SELECT c.path AS path, MIN(m.score) AS score FROM chunks c "
    "JOIN (SELECT rowid AS rid, bm25(docs_fts) AS score "
    "      FROM docs_fts WHERE docs_fts MATCH ? LIMIT -1) m ON m.rid = c.id "
    "GROUP BY c.path"
)
MAX_LINK_NEIGHBORS_PER_SEED = 5
# Retrieve-time cap, independent of index.py's MAX_LINK_FANOUT: that one
# bounds what a hub doc contributes to the edges table at index time; this
# one bounds what any single retrieval pulls from it, and is tunable
# without reindexing.

# V4: one code file can now be multiple chunks (def/class-boundary sliced).
# _CODE_CHUNK_SQL fetches one specific chunk by (path, heading) — the
# symbol-resolved case; _CODE_FILE_CHUNKS_SQL fetches every chunk for a
# path in document order — the filename-only fallback, and (since a
# non-sliced file has exactly one chunk row) also what makes V3's old
# single-chunk behavior fall out unchanged for files that were never
# chunking candidates.
_CODE_CHUNK_SQL = (
    "SELECT c.id, c.path, c.indexed_title, c.token_est, c.heading, NULL AS score "
    "FROM chunks c WHERE c.path = ? AND c.heading IS ? ORDER BY c.id LIMIT 1"
)
_CODE_FILE_CHUNKS_SQL = (
    "SELECT c.id, c.path, c.indexed_title, c.token_est, c.heading, m.score AS score "
    "FROM chunks c "
    "LEFT JOIN (SELECT rowid AS rid, bm25(code_fts) AS score "
    "           FROM code_fts WHERE code_fts MATCH ?) m ON m.rid = c.id "
    "WHERE c.path = ? "
    "ORDER BY (m.score IS NULL), m.score, c.id"
)
# LEFT JOIN, never a filter: the code_ref tier is deliberately unconditional
# (a task sharing zero vocabulary with the code still gets the file back —
# see test_filename_only_code_refs_are_labeled_for_validation). A `WHERE ...
# MATCH` JOIN would silently drop every non-matching chunk instead of just
# reordering them; bm25 is negative (lower = better) so non-matches sort
# last via `(m.score IS NULL)`, and c.id keeps document order as the
# same-score tiebreak, identical to today when nothing matches at all.
_CODE_PATH_SCORE_SQL = (
    "SELECT c.path AS path, MIN(m.score) AS score FROM chunks c "
    "JOIN (SELECT rowid AS rid, bm25(code_fts) AS score "
    "      FROM code_fts WHERE code_fts MATCH ? LIMIT -1) m ON m.rid = c.id "
    # LIMIT -1 (a no-op on row count) stops SQLite's query planner from
    # flattening this subquery into the outer GROUP BY -- flattened, bm25()
    # loses the query context it needs and raises "unable to use function
    # bm25 in the requested context". The plain per-row JOIN in
    # _CODE_FILE_CHUNKS_SQL doesn't hit this; only the GROUP BY here does.
    "GROUP BY c.path"
)
_SYMBOL_NEIGHBORS_SQL = "SELECT target FROM edges WHERE source = ? AND kind = 'symbol'"
MAX_CODE_NEIGHBORS_PER_SEED = 5
CODE_TIER_CHUNK_STEP = 1_000_000
# The in-file chunk position `k` divides by this; the target position `j`
# divides by 100 and the seed position `i` steps by 1, so the three terms
# only nest correctly while k < CODE_TIER_CHUNK_STEP / 100 -- past that,
# chunk k of target j ties chunk 0 of target j+1 and the two files'
# chunks interleave. Not a float-precision question: ulp() at these
# magnitudes (~3.6e-15 near rank values of 20-40) leaves eight orders of
# magnitude of slack even at a 1e-9 step. It is arithmetic, and the
# constraint is k's step against j's step of 1/100.
#
# j is safe by construction (MAX_CODE_NEIGHBORS_PER_SEED = 5, so j <= 4).
# k is NOT: the `filename` and `symbol_fallback` paths emit every chunk of
# the file (_CODE_FILE_CHUNKS_SQL has no LIMIT, code_chunks.build_chunks
# has no cap), so k is bounded only by the number of top-level defs in one
# source file. At the previous denominator of 10_000 the threshold was 101
# chunks, which code_fts ranking made reachable rather than theoretical: a
# high-k on-topic chunk is now the expected outcome of a large file, not a
# rarity. 1_000_000 moves the threshold to 10_001 chunks in one file.
#
# This raises the threshold; it does not remove it. The collision-free
# formulation is a (base+i, j, k) tuple sort key, deferred because `rank`
# is a float in the JSONL query-log schema (_log_query) and rides the
# /context HTTP payload (serve.py, transitively -- the whole retrieve()
# dict is serialized, so there's no declaration site to grep). Failure
# mode is ties, not exceptions -- sorted() is stable, so the pack degrades
# gracefully and what actually breaks is the claim that `rank` encodes
# tier position.


def _code_tier_rank(base: int, i: int, j: int, k: int) -> float:
    return base + i + j / 100.0 + k / CODE_TIER_CHUNK_STEP
CODE_TIER_BUDGET_SHARE = 0.3
# Retrieve-time, tunable without reindexing. The fraction of max_tokens the
# doc tiers may not spend, so the code tier is never starved to nothing by
# seeds that outrank it. Capped at actual code demand at fill time, so it
# costs a doc-only query nothing.
MAX_SYMBOL_FANOUT = 5
# Retrieve-time, tunable without reindexing (like MAX_CODE_NEIGHBORS_PER_SEED).
# Skip-not-truncate: if a symbol-resolved chunk's one-hop expansion (preamble
# + seed + same-name neighbors) would exceed this, the WHOLE expansion is
# discarded and degraded to the filename-only fallback (all chunks in the
# file, document order) rather than truncated to an arbitrary subset.

OVERSIZED_WHOLE_FILE_BUDGET_FRACTION = 0.25
# A *whole-file* code chunk (heading IS NULL) claiming more than this share of
# the entire token budget is an unsliceable script — `code_chunks.py`'s
# def/class slicer found no top-level structure, so the file is one indivisible
# blob (rl-stocks: `scripts/analyze_reward_divergence.py`, 444 lines, zero
# top-level defs, 4413 tokens = 55% of a default pack). Admitted first, it
# starves every other code target; there is no way to trim it, so it defers to
# the back of its own seed's code band instead.
#
# Expressed as a fraction of the budget rather than an absolute token count on
# purpose: the harm is "one chunk eats the pack", which is inherently relative,
# and a fixed constant would have to be tuned against whichever file we last
# looked at. Two things are deliberately exempt: a sliceable file's small
# preamble (heading IS NULL but tiny), and every symbol chunk (heading NOT
# NULL) — a large named function is often exactly the answer, so size alone
# is not grounds to demote it.


CODE_HEADING_RELEVANCE = True
# Retrieve-time, killable without reindexing. A code chunk whose heading (def /
# class name, e.g. "generate_rollback_guide", "TradingEnv > step") shares a word
# stem with the task is "relevant"; chunks are ordered by how many task stems
# their heading matches (more first, from any seed), then unmatched chunks;
# within each match-count group the breadth-first order, the oversized penalty
# and the seed bands are unchanged. Code ranks never drop below
# CODE_TIER_BASE, so seed/link tiers are untouched. Replaces corpus-wide
# in-degree demotion, which the 2026-11-23 replay refuted (useful chunks live in
# heavily-referenced files too).

_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
CODE_HEADING_NOISE = frozenset({"init", "self", "main", "get", "set", "run", "test"})
_TASK_STOPWORDS = frozenset({
    "how", "does", "what", "the", "for", "and", "this", "that", "with", "from",
    "into", "about", "when", "why", "which", "where", "are", "was", "has", "have",
    "can", "should", "explain", "work", "works", "change", "changed",
    # Generic function words: "one"/"two" in a task title matched run_one_multiplier
    # on a second corpus (coinbase-rl-bot) -- same failure as "data" in legacy-19.
    "one", "two", "all", "any", "new", "use", "used", "using", "per", "not", "but",
    "our", "its", "you", "your", "also", "than", "then", "them", "they", "out",
    # Generic task verbs ("write tests for X" matched _write_summary, "what does X
    # compute" matched compute_metrics): they name the request, not the code.
    "write", "show", "list", "find", "make", "build", "create", "add", "fix",
    "compute", "calculate", "describe", "tell", "give", "need", "want", "did",
})


def _identifier_stems(text: str | None) -> set[str]:
    """Word stems of an identifier or phrase: CamelCase and snake_case are split,
    tokens shorter than 3 chars dropped, then 5-char prefix (_stem_key)."""
    if not text:
        return set()
    spaced = _CAMEL_RE.sub(r"\1 \2", text)
    return {_stem_key(t) for t in re.findall(r"[A-Za-z0-9]+", spaced) if len(t) > 2}


def _task_stems(task: str) -> set[str]:
    # From the raw task, not _fts_words: that lowercases first, so "ExitManager"
    # would stay one token and never match an `exit_manager`-style heading.
    spaced = _CAMEL_RE.sub(r"\1 \2", task)
    return {
        _stem_key(t) for t in re.findall(r"[A-Za-z0-9]+", spaced)
        if len(t) > 2 and t.lower() not in _TASK_STOPWORDS
    } - CODE_HEADING_NOISE


def _heading_matches(heading: str | None, task_stems: set[str]) -> int:
    """How many distinct task stems the heading shares (0 = not relevant)."""
    return len((_identifier_stems(heading) - CODE_HEADING_NOISE) & task_stems)


def _heading_relevant(heading: str | None, task_stems: set[str]) -> bool:
    return _heading_matches(heading, task_stems) > 0


def retrieve(
    repo_root: Path,
    db_path: Path,
    task: str,
    max_tokens: int = 8000,
    seed_limit: int = 10,
) -> dict:
    """Run retrieval and return structured data (no rendering).

    {
      "task": str, "query_used": "AND"|"OR", "budget": int, "total_tokens": int,
      "chunks": [{"id", "path", "indexed_title", "heading", "token_est",
                  "score", "rank", "provenance": "seed"|"neighbor"|"link"|"code_ref",
                  "tier_detail": "filename"|"symbol_target"|"symbol_neighbor"|...,
                  "via": str | None,  # seed path that pulled in a link/code chunk
                  "body"}, ...],
      "budget_cut": [{"path", "heading", "provenance", "via", "rank", "token_est"}, ...]
        # candidates that scored into `ranked` but lost to the token budget --
        # what V2/V3/V4 tiers cost against a V1 baseline is only computable
        # if this counterfactual is captured alongside what was selected.
    }
    """
    repo_root = repo_root.resolve()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        _require_schema(conn)
        _require_fresh_sources(conn, repo_root)
    except Exception:
        conn.close()
        raise

    words = _fts_words(task)
    seeds = conn.execute(_SEED_SQL, (_fts_query(words, "AND"), seed_limit)).fetchall()
    query_used = "AND"
    if not seeds:
        # Only widen when AND found literally nothing — a small number of
        # AND hits is still higher-precision evidence than a larger OR set,
        # not weaker evidence. Requiring a minimum COUNT before trusting
        # the stricter query was backwards: it discarded exact single
        # matches in favor of noisier fallback results.
        seeds = conn.execute(_SEED_SQL, (_fts_query(words, "OR"), seed_limit)).fetchall()
        query_used = "OR"

    ranked: dict[int, float] = {}
    meta: dict[int, sqlite3.Row] = {}
    provenance: dict[int, str] = {}
    tier_detail: dict[int, str] = {}
    via: dict[int, str] = {}
    relevant: set[int] = set()
    for i, row in enumerate(seeds):
        ranked[row["id"]] = float(i)
        meta[row["id"]] = row
        provenance[row["id"]] = "seed"

    seed_paths = {row["path"] for row in seeds}
    # Neighbor expansion is score-floored: a co-located file only enters the
    # pack if it ALSO matches the query on its own terms (same AND/OR mode
    # the seeds used) — co-location alone is no longer sufficient, which is
    # what stops an unrelated same-directory file from riding in for free.
    neighbor_query = _fts_query(words, query_used)
    for i, row in enumerate(seeds):
        neighbors = conn.execute(
            "SELECT target FROM edges WHERE source = ? AND kind = 'colocation'",
            (row["path"],),
        ).fetchall()
        for nb in neighbors:
            if nb["target"] in seed_paths:
                continue
            for nc in conn.execute(_NEIGHBOR_SQL, (neighbor_query, nb["target"])).fetchall():
                if nc["id"] not in ranked:
                    ranked[nc["id"]] = i + 0.5
                    meta[nc["id"]] = nc
                    provenance[nc["id"]] = "neighbor"

    # Link neighbors are unconditional (no FTS gate) — ranked strictly below
    # every seed and every co-location neighbor (seed_limit + i + j/100),
    # ordered within that tier by the originating seed's rank. _LINK_SQL's
    # own comment above explains why its query mode is OR, unconditionally.
    link_query = _fts_query(words, "OR")
    link_path_scores: dict[str, float | None] = {
        r["path"]: r["score"] for r in conn.execute(_LINK_PATH_SCORE_SQL, (link_query,))
    }
    for i, row in enumerate(seeds):
        link_targets = conn.execute(
            "SELECT target FROM edges WHERE source = ? AND kind = 'link'",
            (row["path"],),
        ).fetchall()
        # Order by relevance (MIN bm25 per target path), not alphabetically,
        # before the neighbor cap truncates it -- mirrors the code tier's
        # _target_sort_key. Unmatched targets keep alphabetical order and
        # stay last, identical to today when nothing matches.
        def _link_target_sort_key(lt):
            score = link_path_scores.get(lt["target"])
            return (score is None, score if score is not None else 0.0, lt["target"])

        link_targets = sorted(link_targets, key=_link_target_sort_key)[:MAX_LINK_NEIGHBORS_PER_SEED]
        for j, lt in enumerate(link_targets):
            if lt["target"] in seed_paths:
                continue
            lc = conn.execute(_LINK_SQL, (link_query, lt["target"])).fetchone()
            if lc and lc["id"] not in ranked:
                ranked[lc["id"]] = seed_limit + i + j / 100.0
                meta[lc["id"]] = lc
                provenance[lc["id"]] = "link"
                via[lc["id"]] = row["path"]

    # Code neighbors are unconditional too, ranked strictly below the entire
    # link tier (which occupies [seed_limit, seed_limit*2)) regardless of
    # seed_limit's value.
    #
    # Query mode here is OR, unconditionally -- independent of query_used.
    # AND over a full task string matches essentially zero code chunks (a
    # 6-word task rarely appears verbatim in code), so every code_fts score
    # would come back NULL and ordering would silently fall back to document
    # order -- the exact defect this table exists to fix, restored
    # invisibly. bm25's own IDF weighting already does the discrimination
    # AND was standing in for. This is safe to diverge from the seeds
    # because these bm25 values are never compared across tiers -- code
    # chunks are placed by the positional _code_tier_rank(CODE_TIER_BASE, i, j, k)
    # formula below, and bm25 only decides j and k within it.
    code_query = _fts_query(words, "OR")
    CODE_TIER_BASE = seed_limit * 2
    task_stems = _task_stems(task) if CODE_HEADING_RELEVANCE else set()
    path_scores: dict[str, float | None] = {
        r["path"]: r["score"] for r in conn.execute(_CODE_PATH_SCORE_SQL, (code_query,))
    }
    for i, row in enumerate(seeds):
        code_targets = conn.execute(
            "SELECT target FROM edges WHERE source = ? AND kind = 'code_ref'",
            (row["path"],),
        ).fetchall()
        # Order by relevance (MIN bm25 per target file), not alphabetically,
        # before the neighbor cap truncates it -- the cap now cuts by
        # relevance instead of by filename. Unmatched files keep alphabetical
        # order and stay last, identical to today when nothing matches.
        def _target_sort_key(ct):
            t_path, t_heading = split_code_key(ct["target"])
            score = path_scores.get(t_path)
            # Task stems matched by the file's own name or the symbol name lead,
            # BEFORE bm25 and BEFORE the per-seed cap truncates. bm25 over the OR
            # query is polluted by stopword-like terms ("for", "write"): on
            # rl-stocks "write tests for ExitManager" scored exit_manager.py
            # sixth of six targets and the cap of 5 dropped it entirely.
            name_stems = _identifier_stems(posixpath.splitext(posixpath.basename(t_path))[0]) | _identifier_stems(t_heading)
            n_name = len((name_stems - CODE_HEADING_NOISE) & task_stems)
            return (-n_name, score is None, score if score is not None else 0.0, ct["target"])

        code_targets = sorted(code_targets, key=_target_sort_key)[:MAX_CODE_NEIGHBORS_PER_SEED]
        for j, ct in enumerate(code_targets):
            code_path, heading = split_code_key(ct["target"])
            if code_path in seed_paths:
                continue

            if heading is not None:
                # Symbol-resolved: seed on that chunk, one-hop expand over
                # kind='symbol' edges within the same file, always prepend
                # the preamble. If the resulting group is too big, discard
                # the expansion and degrade to the filename-only group
                # below (skip-not-truncate, not an arbitrary partial slice).
                seed_chunk = conn.execute(_CODE_CHUNK_SQL, (code_path, heading)).fetchone()
                if seed_chunk is None:
                    continue  # heading vanished since indexing — fail open by skipping
                neighbor_rows = conn.execute(_SYMBOL_NEIGHBORS_SQL, (ct["target"],)).fetchall()
                neighbor_chunks = []
                for nr in neighbor_rows:
                    n_path, n_heading = split_code_key(nr["target"])
                    nc = conn.execute(_CODE_CHUNK_SQL, (n_path, n_heading)).fetchone()
                    if nc:
                        neighbor_chunks.append(nc)
                preamble = conn.execute(_CODE_CHUNK_SQL, (code_path, None)).fetchone()
                group = []
                if preamble:
                    group.append((preamble, "symbol_preamble"))
                group.append((seed_chunk, "symbol_target"))
                group.extend((chunk, "symbol_neighbor") for chunk in neighbor_chunks)
                if len(group) > MAX_SYMBOL_FANOUT:
                    group = [
                        (chunk, "symbol_fallback")
                        for chunk in conn.execute(_CODE_FILE_CHUNKS_SQL, (code_query, code_path)).fetchall()
                    ]
            else:
                # Filename-only: preamble + every chunk in the file, ordered
                # by code_fts relevance (bm25, non-matches last, c.id as
                # tiebreak) instead of raw document order, budget-trimmed
                # downstream same as V3's whole-file inclusion.
                group = [
                    (chunk, "filename")
                    for chunk in conn.execute(_CODE_FILE_CHUNKS_SQL, (code_query, code_path)).fetchall()
                ]

            oversized = max_tokens * OVERSIZED_WHOLE_FILE_BUDGET_FRACTION
            for k, (cc, detail) in enumerate(group):
                if cc["id"] not in ranked:
                    # main's relevance-ordered rank (target-major, bm25 inside a file);
                    # the oversized-blob penalty pushes an unsliceable whole-file
                    # chunk to the back of its seed's band (b9b570a), and the
                    # optional heading-relevance shift (CODE_HEADING_RELEVANCE)
                    # moves task-stem-matching headings ahead by whole seed bands.
                    penalty = 0.5 if (
                        cc["heading"] is None and cc["token_est"] > oversized
                    ) else 0.0
                    n_match = _heading_matches(cc["heading"], task_stems)
                    shift = seed_limit * (len(task_stems) - n_match)
                    ranked[cc["id"]] = (
                        _code_tier_rank(CODE_TIER_BASE, i, j, k) + penalty + shift
                    )
                    if n_match > 0:
                        relevant.add(cc["id"])
                    meta[cc["id"]] = cc
                    provenance[cc["id"]] = "code_ref"
                    tier_detail[cc["id"]] = detail
                    via[cc["id"]] = row["path"]

    ordered = sorted(ranked.items(), key=lambda kv: kv[1])

    # Budget reservation for the code tier.
    #
    # Code chunks are ranked strictly below every doc tier (CODE_TIER_BASE
    # is seed_limit*2), so a single greedy pass lets the doc tiers consume
    # the entire budget before the code tier is reached at all. That is not
    # hypothetical: with code_fts ranking landing the right chunk first in
    # its tier, the fixture corpus at 1800 tokens spent 1791 on six seeds
    # and cut `generate_rollback_guide` anyway -- correctly ranked, never
    # selected. The greedy fill's `continue` then made it worse by
    # admitting a smaller, lower-ranked chunk in the cut one's place.
    #
    # So fill in two passes: doc tiers against a reduced ceiling, then the
    # code tier against the full budget (it inherits whatever the doc pass
    # left unspent, so the reservation is a floor for code, not a cap).
    #
    # The reserve is capped at what the code tier can actually use, so a
    # task with no code candidates reserves nothing and this is byte-for-
    # byte today's behavior. That cap is what keeps this from taxing every
    # doc-only query for a tier it isn't using.
    code_ids = [cid for cid, _ in ordered if provenance[cid] == "code_ref"]
    doc_ids = [cid for cid, _ in ordered if provenance[cid] != "code_ref"]
    code_demand = sum(meta[cid]["token_est"] for cid in code_ids)
    code_reserve = min(int(max_tokens * CODE_TIER_BUDGET_SHARE), code_demand)

    selected_ids: set[int] = set()
    running = 0

    def _fill(candidate_ids: list[int], ceiling: int) -> None:
        nonlocal running
        for chunk_id in candidate_ids:
            m = meta[chunk_id]
            # `and selected_ids` preserves the original guarantee that the
            # single highest-ranked candidate is admitted even when it alone
            # blows the budget -- an empty pack is worse than an over-budget
            # one. Only the globally-first candidate gets that exemption.
            if running + m["token_est"] > ceiling and selected_ids:
                continue
            selected_ids.add(chunk_id)
            running += m["token_est"]

    _fill(doc_ids, max_tokens - code_reserve)
    _fill(code_ids, max_tokens)

    # Rebuilt from `ordered` rather than from fill order, so the pack stays
    # in rank order exactly as the single-pass fill produced it.
    selected = [meta[cid] for cid, _ in ordered if cid in selected_ids]

    # Counterfactual: candidates that scored into `ranked` but the budget
    # trim above didn't select -- this is what a link/code_ref/symbol tier
    # (or a bigger seed set) may have displaced. Captured regardless of
    # whether the query log is enabled; it's cheap and belongs with the
    # rest of retrieve()'s structured output either way.
    budget_cut = [
        {
            "path": meta[chunk_id]["path"],
            "heading": meta[chunk_id]["heading"],
            "provenance": provenance[chunk_id],
            "tier_detail": tier_detail.get(chunk_id),
            "via": via.get(chunk_id),
            "relevant": chunk_id in relevant,
            "rank": rank,
            "token_est": meta[chunk_id]["token_est"],
        }
        for chunk_id, rank in ordered
        if chunk_id not in selected_ids
    ]

    chunks = []
    for m in selected:
        chunk_id = m["id"]
        try:
            raw = (repo_root / m["path"]).read_text(encoding="utf-8", errors="replace")
            full_body = frontmatter.loads(raw).content
            if Path(m["path"]).suffix.lstrip(".") in CODE_EXTENSIONS:
                # Code chunks have no markdown headings, so extract_section
                # would always short-circuit to the whole file — that was
                # coincidentally correct under V3's whole-file-only model
                # and stops being correct now that code files are sliced.
                body = _extract_code_chunk(full_body, m["heading"]).strip()
            else:
                body = extract_section(full_body, m["heading"]).strip()
        except OSError as e:
            body = f"[could not read source: {e}]"
        chunks.append({
            "id": chunk_id,
            "path": m["path"],
            "indexed_title": m["indexed_title"],
            "heading": m["heading"],
            "token_est": m["token_est"],
            "score": m["score"],
            "rank": ranked[chunk_id],
            "provenance": provenance[chunk_id],
            "tier_detail": tier_detail.get(chunk_id),
            "via": via.get(chunk_id),
            "relevant": chunk_id in relevant,
            "body": body,
        })

    conn.close()
    confidence = _assess_confidence(words, query_used, seeds, chunks)
    # Room the code tier actually had: budget minus everything non-code_ref
    # that was selected. The confound under every per-tier precision number
    # (V5 WS4) -- computed here, not in _log_query, so serve.py sees it too.
    code_tier_room = max_tokens - sum(
        c["token_est"] for c in chunks if c["provenance"] != "code_ref"
    )
    result = {
        "task": task,
        "query_used": query_used,
        "confidence": confidence,
        "budget": max_tokens,
        "code_tier_room": code_tier_room,
        "code_reserve": code_reserve,
        "total_tokens": running,
        "chunks": chunks,
        "budget_cut": budget_cut,
    }
    _log_query(result)
    return result


WEAK_COVERAGE_FLOOR = 0.5
# A pack is "weak" when even its best seed chunk contains fewer than this
# fraction of the task's significant words. Tunable without reindexing.


def _stem_key(word: str) -> str:
    return word.lower()[:5]  # crude prefix stem, only for coverage heuristics


def _assess_confidence(words: list[str], query_used: str, seeds, chunks: list[dict]) -> dict:
    """Honesty signal: does this pack plausibly answer the task, or is it
    whatever FTS could scrape together? Deliberately NOT based on query_used
    alone -- an AND match on one generic hub doc is weak too -- so it combines
    lexical coverage of the best seed chunk with absence of non-seed support."""
    seed_chunks = [c for c in chunks if c["provenance"] == "seed"]
    keys = {_stem_key(w) for w in words}
    best = 0.0
    for c in seed_chunks:
        text = " ".join((c["indexed_title"], c["heading"] or "", c["body"])).lower()
        toks = {t[:5] for t in re.findall(r"[a-z0-9]+", text)}
        if keys:
            best = max(best, len(keys & toks) / len(keys))
    support = any(c["provenance"] != "seed" for c in chunks)
    reasons = []
    if not seeds:
        reasons.append("no_match")
    else:
        if best < WEAK_COVERAGE_FLOOR:
            reasons.append("low_coverage")
        if query_used == "OR" and not support:
            reasons.append("or_fallback_no_support")
    return {
        "weak": bool(reasons),
        "reasons": reasons,
        "seed_count": len(seeds),
        "best_coverage": round(best, 2),
        "non_seed_support": support,
    }


_QUERY_LOG_ENV = "DOCGRAPH_QUERY_LOG"
# Opt-in (unset by default). Set via `-e DOCGRAPH_QUERY_LOG=/abs/path.jsonl`
# on `claude mcp add` -- the MCP server is a process Claude Code spawns, not
# a child of your interactive shell, so exporting this in a terminal never
# reaches it. See docs/HANDOFF.md and README's registration recipe.


def _log_query(data: dict) -> None:
    """Append-only JSONL query log, closing the V2/V3/V4 validation gate
    (docs/V4_NEXT_STEPS.md): does a link/code_ref/symbol-provenance chunk
    ever get used, and what did it cost (budget_cut) against a V1 baseline.
    Never allowed to break retrieval -- any failure here is swallowed.
    """
    log_path = os.environ.get(_QUERY_LOG_ENV)
    if not log_path:
        return
    try:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "task": data["task"],
            "query_used": data["query_used"],
            "budget": data["budget"],
            "code_tier_room": data.get("code_tier_room"),
            "total_tokens": data["total_tokens"],
            "chunks": [
                {
                    "path": c["path"], "heading": c["heading"],
                    "provenance": c["provenance"], "tier_detail": c["tier_detail"], "via": c["via"],
                    "rank": c["rank"], "token_est": c["token_est"], "relevant": c.get("relevant", False),
                }
                for c in data["chunks"]
            ],
            "budget_cut": data["budget_cut"],
            "confidence": data.get("confidence"),
        }
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def build_pack(
    repo_root: Path,
    db_path: Path,
    task: str,
    max_tokens: int = 8000,
    seed_limit: int = 10,
) -> str:
    return _render(retrieve(repo_root, db_path, task, max_tokens, seed_limit))


def _render(data: dict) -> str:
    out = ["# DocGraph context pack", "", f"Task: {data['task']}", "",
           f"{len(data['chunks'])} chunks, ~{data['total_tokens']} tokens "
           f"(budget {data['budget']}, {data['query_used']}-matched seeds)", ""]
    conf = data.get("confidence")
    if conf and conf["weak"]:
        out[-1:] = [
            f"> WEAK PACK ({', '.join(conf['reasons'])}): best chunk covers "
            f"{int(conf['best_coverage'] * 100)}% of the task's terms. The corpus may "
            f"not contain an answer -- treat this as a lead, not an answer, and "
            f"say so rather than citing it as authoritative.", ""]
    for c in data["chunks"]:
        out.append(f"## {c['indexed_title']}")
        loc = c["path"] + (f" § {c['heading']}" if c["heading"] else "")
        out.append(f"Source: {loc}")
        out.append("")
        if c["provenance"] == "code_ref":
            lang = Path(c["path"]).suffix.lstrip(".")
            out.append(f"```{lang}")
            out.append(c["body"])
            out.append("```")
        else:
            out.append(c["body"])
        out.append("")
    return "\n".join(out)


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Generate a DocGraph context pack for a task.")
    p.add_argument("repo_root", type=Path)
    p.add_argument("db_path", type=Path)
    p.add_argument("task")
    p.add_argument("--max-tokens", type=int, default=8000)
    p.add_argument("--seed-limit", type=int, default=10)
    args = p.parse_args()
    print(build_pack(args.repo_root, args.db_path, args.task, args.max_tokens, args.seed_limit))
