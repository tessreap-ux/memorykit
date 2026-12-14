#!/usr/bin/env python3
"""memorykit — a plug-and-play vector-memory map for any agent.

One self-contained engine implementing the vector-memory map design:

  * Markdown is the source of truth. The vector index is a disposable map
    that can be rebuilt from markdown at any time.
  * Every entry carries provenance, salience, confidence, and supersession
    links, so the store cannot corrupt itself by re-ingesting its own
    output (see DESIGN.md for the five cascade failure modes).
  * Soft-delete only. Nothing is ever hard-deleted by automation;
    quarantine is reversible, eviction is a human decision.

Storage: a single SQLite file (default ./memory.db). Embeddings live in
the `embedding` column as a JSON list of floats. No server, no account,
no sync, no key.

Vector search needs an embedder. If `fastembed` is installed, vectors are
computed locally with the configured model (default bge-small-en-v1.5,
downloaded once on first use). If no embedder is available, capture still
stores everything, search falls back to keyword matching, and `backfill`
computes vectors later once an embedder is installed.

Usage:
  python3 memorykit.py init [--db PATH]
  python3 memorykit.py capture --speaker user|agent|tool --text "..."
      [--salience N] [--supersedes id,id] [--supersession-key state:foo]
      [--parent-ids id,id] [--check] [--project NAME]
  python3 memorykit.py search --query "..." [--limit N]
  python3 memorykit.py get --id ID
  python3 memorykit.py supersede --old ID --new ID
  python3 memorykit.py dedup [--apply]        # report, or merge + supersede
  python3 memorykit.py gc [--apply]           # dry-run by default
  python3 memorykit.py gc --restore ID
  python3 memorykit.py gc --eviction-report
  python3 memorykit.py backfill
  python3 memorykit.py correlate --markdown MEMORY.md
  python3 memorykit.py feedback --id ID --rating +1|-1 [--comment "..."]
  python3 memorykit.py promote --id NOTE_ID --evidence EVIDENCE_ID
  python3 memorykit.py reindex [--md-dir DIR] [--force]
  python3 memorykit.py pre-turn --query "..." [--budget N] [--prefer-source NAME]
  python3 memorykit.py post-turn --jsonl < turns.jsonl      # or --speaker/--text
  python3 memorykit.py upgrade                # in-place migration from 4.x / 5.x
  python3 memorykit.py sleep [--apply] [--min-age-hours H] [--distiller CMD]
  python3 memorykit.py end-session --session S
  python3 memorykit.py health
  python3 memorykit.py install --primary --context-file MEMORY.md
  python3 memorykit.py attach --context-file F [--position top|bottom]
      [--budget-chars N] [--ingest]       # v6: managed block in a host file
  python3 memorykit.py detach --context-file F | --all [--unwatch]
  python3 memorykit.py watch-file F [--unit line|paragraph] [--stop]
  python3 memorykit.py pin ID | --text "..." | --list ;  unpin ID

Marker-based auto-pinning (pin every line that matches a regex) is not in
core since 6.1.0; it is the optional adapters/pin_marker.py.

Every capture and state change is also appended to ./memory-log/YYYY-MM-DD.md
(override with MEMORYKIT_MD_DIR), which is what `reindex` rebuilds from.
"""
import argparse
import contextlib
import datetime
import io
import time
import unicodedata
import difflib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import threading
import uuid

DEFAULT_DB = os.environ.get("MEMORYKIT_DB", "memory.db")
MODEL = os.environ.get("MEMORYKIT_MODEL", "BAAI/bge-small-en-v1.5")
# Where the embedding model is cached. fastembed's own default is
# $TMPDIR/fastembed_cache, which tmpfs wipes on reboot (then search silently
# drops to keyword mode until the model is downloaded again).
MODEL_DIR = os.environ.get("MEMORYKIT_MODEL_DIR") or os.path.join(
    os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
    "memorykit", "models")
VERSION = "6.6.1"
SCHEMA_VERSION = 6

# Provenance -> (entry type, default confidence). Agent-originated content
# is NEVER stored as fact: only user statements and tool observations earn
# that. Agent content can only be promoted by independent evidence (the
# user restating it, or a tool observing it). Repetition is not evidence.
PROVENANCE = {
    "user-said": ("fact", 1.0),
    "tool-observed": ("fact", 1.0),
    "agent-said": ("note", 0.7),
    "agent-inferred": ("note", 0.4),
}
SPEAKER_PROVENANCE = {
    "user": "user-said",
    "tool": "tool-observed",
    "agent": "agent-said",
}

# Decision markers are phrases, not single common verbs: a bare "will"
# matched nearly every sentence and handed out +2 to everything.
DECISION_RE = re.compile(
    r"\b(decided|decision|we agreed|agreed to|i prefer|prefers?\b|preference"
    r"|always|never|must\b|must not|rule\b|rule:|boundary|promised?|promise to"
    r"|commit(?:ted|ment)?\b|from now on|going forward|standing (?:rule|order)"
    r"|won't ever|will never|do not ever|deadline|by (?:monday|tuesday|wednesday"
    r"|thursday|friday|saturday|sunday))",
    re.I)
CORRECTION_RE = re.compile(
    r"\b(wrong|actually\b|correction|mistaken|misquot|not a|isn't|aren't)\b", re.I)
EMOTION_RE = re.compile(r"\b(love|grief|fear|angr|hate|devot|hold me)\b", re.I)

# Dedup gates (all must pass to merge): same type, embedding cosine >=
# 0.97, raw-text similarity >= 0.90. The identifier guard blocks merges
# whose ONLY differences are identifier-like (timestamps, message ids,
# counts) — those are distinct historical events, not duplicates.
DEDUP_COSINE = 0.97
DEDUP_TEXT = 0.90
# Novelty gate thresholds (capture): restatement caps salience at 3,
# genuinely novel turns get +1.
NOVELTY_RESTATEMENT_COS = 0.90
NOVELTY_RESTATEMENT_TXT = 0.85
NOVELTY_NOVEL_COS = 0.50
# GC: score below this floor quarantines the entry (reversible).
GC_NOISE_FLOOR = 0.05
# Correlate: an orphan is a claim whose best neighbor is below threshold.
# Keyword overlap and embedding cosine live on different scales: bge-small
# scores unrelated English pairs around 0.45, so 0.3 never flags anything.
CORRELATE_KEYWORD_MIN = 0.3
CORRELATE_COSINE_MIN = float(os.environ.get("MEMORYKIT_CORRELATE_COS", "0.75"))
GC_QUARANTINE_DAYS = 30
# Distill: raw turns at or above this salience are distilled
# into semantic entries and then wiped; below it they are left for GC.
SLEEP_MIN_SALIENCE = int(os.environ.get("MEMORYKIT_SLEEP_MIN_SALIENCE", "5"))
SEMANTIC_PROJECT = "semantic"
# Function-based triggers (no clock). With MEMORYKIT_AUTO=1 (default) every
# post-turn (and every legacy capture) runs one bounded upkeep step (see the
# v5 section). A raw turn is SETTLED, and may be distilled, when:
#   * SETTLE_TURNS newer captures have arrived since it (it has left the
#     working window, so a quick follow-up correction is no longer likely), or
#   * it is older than SETTLE_HOURS (so a session nobody closes still drains), or
#   * its session was closed with the optional `end-session`.
AUTO = os.environ.get("MEMORYKIT_AUTO", "1") == "1"
SETTLE_TURNS = int(os.environ.get("MEMORYKIT_SETTLE_TURNS", "8"))
AUTO_DISTILLER = os.environ.get("MEMORYKIT_DISTILLER", "")
# Output is paid for in tokens by whoever reads it. Defaults are terse.
VERBOSE = os.environ.get("MEMORYKIT_VERBOSE", "0") == "1"
SNIPPET_CHARS = int(os.environ.get("MEMORYKIT_SNIPPET_CHARS", "200"))
# A raw turn retrieved this many times before it settles is distilled even
# when its phrasing scored under the salience floor: use is evidence.
SLEEP_MIN_HITS = int(os.environ.get("MEMORYKIT_SLEEP_MIN_HITS", "2"))
# Half-lives in days, by entry type (low-salience turns decay fastest).
HALF_LIFE = {"fact": 180, "note": 30, "rule": 365}
LOW_SALIENCE_HALF_LIFE = 7

IDENT_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(\.\d+)?(Z|[+-]\d{2}:?\d{2})?\b"
    r"|\b[0-9a-f]{16,}\b|\b\d+\b")


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# ---------------------------------------------------------------- markdown log
#
# Every capture and every state change (supersede, quarantine, restore,
# feedback, promote) is appended to a dated markdown log. Each line is human
# readable and carries one machine-readable HTML comment, so `reindex` can
# rebuild the whole database from markdown alone. The database is therefore
# genuinely disposable.

_REPLAYING = False
# Log ops that each build one memory_item row (reindex, repair, tail, health).
ROW_OPS = ("capture", "distill", "doc_version")
# Log ops that only report; reindex and repair never replay them.
REPORT_OPS = ("upkeep_inline", "reconcile", "repair_run", "tail_miss", "tail_drift",
              "tail_ack", "dedupe_log")
MK_RE = re.compile(r"<!-- mk:(\{.*\}) -->\s*$")


def md_dir_for(db_path):
    return os.environ.get("MEMORYKIT_MD_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(db_path)), "memory-log")


def log_md(db_path, record, display):
    """Append one record to today's markdown log (no-op during reindex)."""
    if _REPLAYING:
        return
    d = md_dir_for(db_path)
    os.makedirs(d, exist_ok=True)
    record.setdefault("at", now_iso())
    day = record["at"][:10]
    path = os.path.join(d, f"{day}.md")
    new = not os.path.exists(path)
    one_line = " ".join(display.split())[:300]
    with open(path, "a", encoding="utf-8") as fh:
        if new:
            fh.write(f"# memorykit log {day}\n\n")
        if record.get("id") and record.get("op") in ROW_OPS:
            fh.flush()
            _LOG_POS[record["id"]] = (f"{day}.md", os.path.getsize(path))
        fh.write(f"- {one_line} <!-- mk:{json.dumps(record, ensure_ascii=False)} -->\n")


_MIGRATED = set()


def connect(db_path):
    db = sqlite3.connect(db_path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        # v5: WAL so a reader never blocks the per-turn writer, FULL sync so a
        # committed turn survives power loss (the capture journal covers the
        # rest). Persistent per file; harmless if the file is read-only.
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
    except sqlite3.OperationalError:
        pass
    key = os.path.abspath(db_path)
    if key not in _MIGRATED:
        try:
            migrate(db)
            db.commit()
        except sqlite3.OperationalError:
            pass  # read-only or not initialized: nothing to migrate
        _MIGRATED.add(key)
    return db


def state_get(db, key, default=None):
    db.execute("CREATE TABLE IF NOT EXISTS memorykit_state "
               "(key TEXT PRIMARY KEY, value TEXT)")
    r = db.execute("SELECT value FROM memorykit_state WHERE key=?",
                   (key,)).fetchone()
    return json.loads(r[0]) if r else default


def state_set(db, key, value):
    db.execute("CREATE TABLE IF NOT EXISTS memorykit_state "
               "(key TEXT PRIMARY KEY, value TEXT)")
    db.execute("INSERT OR REPLACE INTO memorykit_state VALUES (?, ?)",
               (key, json.dumps(value)))


# The schema is embedded so the engine works from any install location
# (a copy in /usr/local/bin, a pip install, a zipapp). schema.sql ships beside
# it as documentation; a test keeps the two byte-identical.
SCHEMA = """-- memorykit schema — the vector-memory map index.
-- Markdown is the source of truth; this database is a disposable map.
-- Delete it any time and rebuild from markdown (see README: rebuilding).
-- One table for entries, one for derivation edges, one for feedback.
-- `status = 'rejected'` is the reversible quarantine (soft-delete).
-- Automation NEVER hard-deletes rows; eviction is a human decision.

CREATE TABLE IF NOT EXISTS memory_item (
    id               TEXT PRIMARY KEY NOT NULL,
    created          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    project          TEXT NOT NULL DEFAULT 'turns',
    session_key      TEXT,
    type             TEXT NOT NULL,              -- 'fact' | 'note' | 'rule'
    content          TEXT NOT NULL,              -- stored text, provenance header included
    salience         INTEGER NOT NULL DEFAULT 5, -- 1-10 importance
    confidence       REAL NOT NULL DEFAULT 1.0,  -- 0.0-1.0, see DESIGN.md
    metadata         TEXT,                       -- JSON: provenance, supersedes, keys, parents
    embedding        TEXT,                       -- JSON list of floats, or NULL
    status           TEXT NOT NULL DEFAULT 'confirmed', -- 'confirmed' | 'rejected'
    superseded_by    TEXT,                       -- id of the entry that replaced this one
    valid_from       TEXT NOT NULL,
    valid_to         TEXT,
    learned_at       TEXT NOT NULL,
    last_accessed_at TEXT NOT NULL,
    pinned           INTEGER NOT NULL DEFAULT 0, -- v6: 1 = always rendered, exempt from gc/dedup/merge/quarantine
    source_present   INTEGER                     -- v6 mirror rows: 1 = line still in its host file, 0 = trimmed; NULL = not a mirror
);

CREATE INDEX IF NOT EXISTS idx_item_project ON memory_item (project);
CREATE INDEX IF NOT EXISTS idx_item_status ON memory_item (status);
CREATE INDEX IF NOT EXISTS idx_item_superseded ON memory_item (superseded_by);
CREATE INDEX IF NOT EXISTS idx_item_accessed ON memory_item (last_accessed_at);

-- Causal DAG: subject was derived from object (used by cascade pruning).
CREATE TABLE IF NOT EXISTS memory_edge (
    id         TEXT PRIMARY KEY NOT NULL,
    created    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    project    TEXT NOT NULL DEFAULT 'turns',
    subject_id TEXT NOT NULL,
    predicate  TEXT NOT NULL,              -- system: derived_from, distilled_from;
                                           -- user/agent (via `relate`): any other word
    object_id  TEXT NOT NULL,
    source_id  TEXT,
    weight     REAL NOT NULL DEFAULT 1.0   -- edge strength, set by `relate`
);

CREATE INDEX IF NOT EXISTS idx_edge_object ON memory_edge (object_id, predicate);
CREATE INDEX IF NOT EXISTS idx_edge_subject ON memory_edge (subject_id, predicate);

-- Explicit retrieval feedback: does this entry actually help?
CREATE TABLE IF NOT EXISTS memory_feedback (
    id          TEXT PRIMARY KEY NOT NULL,
    created     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    memory_id   TEXT NOT NULL REFERENCES memory_item(id) ON DELETE CASCADE,
    rating      TEXT NOT NULL,              -- '+1' | '-1'
    comment     TEXT,
    FOREIGN KEY (memory_id) REFERENCES memory_item(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_feedback_memory ON memory_feedback (memory_id);

-- v6: host memory files mirrored line by line (`watch-file`). One row per
-- (file, content hash). Rows are never deleted: a line the host trims keeps
-- its node, flagged present = 0, and stays recallable.
CREATE TABLE IF NOT EXISTS memory_mirror (
    path       TEXT NOT NULL,              -- absolute path of the host file
    hash       TEXT NOT NULL,              -- sha1 of the whitespace-normalized unit
    item_id    TEXT NOT NULL,              -- memory_item.id of the node
    present    INTEGER NOT NULL DEFAULT 1, -- 1 = in the file at the last pre-turn
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL,
    PRIMARY KEY (path, hash)
);
"""

SYSTEM_PREDICATES = ("derived_from", "distilled_from")


_V6_BACKED_UP = {}  # abs db path -> the pre-v6 backup made this process


def _v6_backup(db):
    """One copy of a pre-v6 database before its first v6 column is added.
    `upgrade` makes its own (and says so); any other first contact with a
    5.x store by 6.x code lands here, so no path migrates without a copy."""
    path = db_path_of(db)
    if not path or os.path.abspath(path) in _V6_BACKED_UP:
        return
    if os.environ.get("MEMORYKIT_NO_V6_BACKUP") == "1":
        return
    if not db.execute("SELECT 1 FROM memory_item LIMIT 1").fetchone():
        return  # empty store: nothing to lose
    bak = f"{path}.pre-v6-{datetime.datetime.now():%Y%m%d-%H%M%S}.bak"
    dst = sqlite3.connect(bak)
    try:
        db.backup(dst)
    finally:
        dst.close()
    _V6_BACKED_UP[os.path.abspath(path)] = bak
    print(f"memorykit: v6 migration, backup first: {bak}", file=sys.stderr)


def migrate(db):
    """Bring an older database up to the current schema. Additive only."""
    cols = [r[1] for r in db.execute("PRAGMA table_info(memory_edge)")]
    if cols and "weight" not in cols:
        db.execute("ALTER TABLE memory_edge ADD COLUMN weight REAL NOT NULL DEFAULT 1.0")
    if cols:
        db.execute("CREATE INDEX IF NOT EXISTS idx_edge_subject"
                   " ON memory_edge (subject_id, predicate)")
    icols = [r[1] for r in db.execute("PRAGMA table_info(memory_item)")]
    if icols and ("pinned" not in icols or "source_present" not in icols):
        try:
            _v6_backup(db)
        except Exception as e:  # no copy, no migration
            raise sqlite3.OperationalError(f"v6 backup failed, not migrating: {e}")
        if "pinned" not in icols:
            db.execute("ALTER TABLE memory_item ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        if "source_present" not in icols:
            db.execute("ALTER TABLE memory_item ADD COLUMN source_present INTEGER")
    if icols:
        db.execute("CREATE INDEX IF NOT EXISTS idx_item_pinned ON memory_item (pinned)")
        db.execute("""CREATE TABLE IF NOT EXISTS memory_mirror (
    path TEXT NOT NULL, hash TEXT NOT NULL, item_id TEXT NOT NULL,
    present INTEGER NOT NULL DEFAULT 1, first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL, PRIMARY KEY (path, hash))""")


def init_db(db_path):
    d = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(d, exist_ok=True)
    db = connect(db_path)
    db.executescript(SCHEMA)
    migrate(db)
    if TAIL_CHECK:
        _tail_set_baseline(db)
    db.commit()
    db.close()
    print(f"initialized {db_path}")


# ---------------------------------------------------------------- embeddings

_embedder = None
_embedder_tried = False


def get_embedder():
    """Local embedder via fastembed, or None when unavailable (never fatal)."""
    global _embedder, _embedder_tried
    if _embedder_tried:
        return _embedder
    _embedder_tried = True
    if os.environ.get("MEMORYKIT_NO_EMBED") == "1":
        _embedder = None  # forced keyword mode (tests, low-resource hosts)
        return None
    try:
        from fastembed import TextEmbedding
        os.makedirs(MODEL_DIR, exist_ok=True)
        try:
            _embedder = TextEmbedding(model_name=MODEL, cache_dir=MODEL_DIR)
        except TypeError:  # very old fastembed without cache_dir
            _embedder = TextEmbedding(model_name=MODEL)
    except Exception:
        _embedder = None
    return _embedder


def embed_texts(texts):
    """Return a list of float lists, or None when no embedder is installed."""
    emb = get_embedder()
    if emb is None:
        return None
    return [list(map(float, v)) for v in emb.embed(texts)]


def cosine(a, b):
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def load_vec(row):
    try:
        return json.loads(row["embedding"]) if row["embedding"] else None
    except (json.JSONDecodeError, TypeError):
        return None


def live_rows(db, project=None):
    q = ("SELECT * FROM memory_item WHERE status != 'rejected' "
         "AND superseded_by IS NULL")
    args = []
    if project:
        q += " AND project = ?"
        args.append(project)
    else:
        # 6.1: capture-doc version rows hold payloads (a snapshot or a diff),
        # not memories; their lines are recalled through mirrored nodes.
        q += " AND project != 'doc'"
    return db.execute(q, args).fetchall()


# ---------------------------------------------------------------- salience

def salience_heuristic(text):
    s = 3
    if DECISION_RE.search(text):
        s += 2
    if CORRECTION_RE.search(text):
        s += 2
    if text.rstrip().endswith("?"):
        s += 1
    if len(text) > 300:
        s += 1
    if EMOTION_RE.search(text):
        s += 1
    return max(1, min(10, s))


_NEGWORDS = {"not", "never", "no", "isn", "aren", "wasn", "don", "doesn",
             "didn", "won", "can", "cannot", "without", "t"}


def value_change(a, b):
    """True when two texts differ ONLY in numbers or negation words: the
    same statement with a changed value ("costs 40" vs "costs 55"). That is
    an update or a contradiction, never a restatement."""
    ta = set(re.findall(r"\w+", (a or "").lower()))
    tb = set(re.findall(r"\w+", (b or "").lower()))
    diff = ta ^ tb
    return bool(diff) and all(t.isdigit() or t in _NEGWORDS for t in diff)


def novelty_adjust(db, text, salience):
    """Restatements can't inflate into importance; novelty gets +1.

    Cosine against every live entry, plus a difflib check (which catches
    near-verbatim restatements that mean-pooling under-scores when lengths
    differ) on the nearest candidates by cosine and by BM25. Never raises: on any
    failure the heuristic salience stands.
    """
    try:
        rows = live_rows(db)
        if not rows:
            return min(10, salience + 1), "novel"
        vecs = embed_texts([text[:4000]])
        vec = vecs[0] if vecs else None
        # Score cosine for all rows in one matrix product, then run the
        # (slow) difflib check only on the 20 nearest by cosine plus the 20
        # nearest by BM25. BM25 candidates keep keyword mode honest: with no
        # embedder every cosine is 0, and cosine-only candidates would just
        # be the oldest rows.
        sims = _doc_sims(db, rows, vec) if vec else [0.0] * len(rows)
        lex, _ = _bm25(_tokens(text), _doc_tokens(db, rows))
        order = lambda xs: sorted(range(len(rows)), key=lambda i: -xs[i])[:20]
        cand = set(order(sims)) | set(i for i in order(lex) if lex[i] > 0)
        scored = []
        for i in cand:
            body = _body(rows[i]["content"])
            if value_change(text, body):
                continue  # a changed value is news, not a restatement
            sm = difflib.SequenceMatcher(None, text[:2000], body[:2000])
            t = sm.ratio() if sm.real_quick_ratio() > NOVELTY_RESTATEMENT_TXT else 0.0
            scored.append((max(sims[i], 0.0), t))
        best_cos = max(c for c, _ in scored) if scored else 0.0
        best_txt = max(t for _, t in scored) if scored else 0.0
        if best_cos > NOVELTY_RESTATEMENT_COS or best_txt > NOVELTY_RESTATEMENT_TXT:
            return min(salience, 3), \
                f"restatement(cos={best_cos:.3f},txt={best_txt:.3f})"
        if vec and best_cos < NOVELTY_NOVEL_COS:
            return min(10, salience + 1), f"novel(cos={best_cos:.3f})"
        return salience, f"related(cos={best_cos:.3f})"
    except Exception:
        return salience, "unknown"


# ---------------------------------------------------------------- tombstoning

MIRROR_PROJECT = "mirror"  # v6: nodes mirrored from host memory files
DOC_PROJECT = "doc"  # 6.1: capture-doc version rows (snapshot or unified diff)


def _col(row, name, default=None):
    try:
        return row[name] if name in row.keys() else default
    except (AttributeError, TypeError):
        return default


def is_pinned(row):
    return bool(_col(row, "pinned", 0))


def is_keeper(row):
    """v6: rows automation must never retire: pinned rows and mirrored host
    lines (a trimmed line has nowhere else to live)."""
    return is_held(row) or _col(row, "project") in (MIRROR_PROJECT, DOC_PROJECT)


def is_exempt(row, md):
    return (row["salience"] >= 9 or (isinstance(md, dict) and md.get("protected"))
            or is_keeper(row))


def tombstone(db, eid, reason, cascade=False, at=None):
    """Reversible soft-delete + recursive cascade prune of derived children.

    Exempt entries (salience >= 9 or metadata.protected) are never pulled
    down by a cascade; they are flagged `orphaned_parent` instead."""
    row = db.execute(
        "SELECT status, metadata, salience, pinned, project FROM memory_item WHERE id = ?",
        (eid,)).fetchone()
    if not row or row["status"] == "rejected":
        return
    try:
        md = json.loads(row["metadata"]) if row["metadata"] else {}
    except json.JSONDecodeError:
        md = {}
    if not isinstance(md, dict):
        md = {}
    if cascade and is_exempt(row, md):
        md["orphaned_parent"] = reason
        db.execute("UPDATE memory_item SET metadata=? WHERE id=?",
                   (json.dumps(md), eid))
        return
    if is_held(row) and not str(reason).startswith(("superseded by", "supersession key")):
        # v6: a pin holds against gc, dedup, merge and quarantine. Only an
        # explicit correction (supersede) retires it, and the pin moves on.
        print(f"memorykit: held {'pinned' if is_pinned(row) else 'constraint'} "
              f"{short(eid)} ({reason}); "
              f"{'unpin' if is_pinned(row) else 'constraint --clear'} first",
              file=sys.stderr)
        return
    at = at or now_iso()
    md["tombstoned_at"] = at
    md["tombstone_reason"] = reason
    db.execute(
        "UPDATE memory_item SET status='rejected', metadata=?, updated=? "
        "WHERE id=?", (json.dumps(md), at, eid))
    children = db.execute(
        "SELECT subject_id FROM memory_edge "
        "WHERE object_id=? AND predicate='derived_from'", (eid,)).fetchall()
    for ch in children:
        tombstone(db, ch["subject_id"], f"cascade from {eid}", cascade=True,
                  at=at)


# ---------------------------------------------------------------- commands

def cmd_capture(args):
    db = connect(args.db)
    text = args.text.strip()
    if len(text) < 10:
        print("SKIP: turn too short to index", file=sys.stderr)
        return 0
    if args.check:
        hits = search_rows(db, text, 5)
        # Advisory only; nothing is auto-resolved. Terse: id, type, snippet.
        for r, score, sim in hits:
            print(f"related {short(r['id'])} {r['type']} "
                  f"{snippet(r['content'], text, SNIPPET_CHARS // 2)}")
    provenance = args.provenance or SPEAKER_PROVENANCE[args.speaker]
    if args.speaker == "agent" and provenance not in ("agent-said",
                                                      "agent-inferred"):
        # The firewall is enforced, not advisory: an agent cannot stamp its
        # own words as user-said or tool-observed.
        print(f"REFUSED: speaker=agent cannot claim provenance={provenance}",
              file=sys.stderr)
        return 2
    mtype, confidence = PROVENANCE[provenance]
    salience = args.salience if args.salience else salience_heuristic(text)
    novelty = "manual" if args.salience else "unknown"
    if not args.salience:
        salience, novelty = novelty_adjust(db, text, salience)
    vecs = embed_texts([text[:4000]])
    metadata = {
        "provenance": provenance,
        "captured_at": now_iso(),
        "turn": args.turn,
        "salience_reason": "manual" if args.salience else "heuristic",
        "novelty": novelty,
    }
    # Attribution: who said it, kept apart from who it quotes. Quoted text
    # lives in metadata, not content, so it is never indexed as the
    # quoter's own words (search finds it under its original speaker).
    src = (getattr(args, "source", "") or "").strip()
    if src:
        metadata["source"] = src
    qtext = (getattr(args, "quote", "") or "").strip()
    if qtext:
        metadata["quote"] = {"source": (getattr(args, "quote_source", "") or "").strip(),
                             "text": qtext[:500]}
    if args.supersedes:
        metadata["supersedes"] = [s.strip() for s in args.supersedes.split(",") if s.strip()]
    if args.supersession_key:
        metadata["supersession_key"] = args.supersession_key.strip()
    parent_ids = [p.strip() for p in (args.parent_ids or "").split(",") if p.strip()]
    if parent_ids:
        metadata["parent_ids"] = parent_ids
    content = f"[turn provenance={provenance}]\n{text}"
    new_id = getattr(args, "force_id", None) or uuid.uuid4().hex[:24]
    if getattr(args, "force_id", None) and db.execute(
            "SELECT 1 FROM memory_item WHERE id=?", (new_id,)).fetchone():
        db.close()  # idempotent: a replayed or retried turn is already stored
        print(f"exists id={short(new_id)}")
        return 0
    now = getattr(args, "force_at", None) or now_iso()
    if args.protected:
        metadata["protected"] = True
    pinned = 1 if getattr(args, "pinned", False) else 0
    db.execute(
        """INSERT INTO memory_item
           (id, created, updated, project, session_key, type, content,
            salience, confidence, metadata, embedding, status,
            valid_from, learned_at, last_accessed_at, pinned)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', ?, ?, ?, ?)""",
        (new_id, now, now, args.project, args.session or "", mtype, content,
         salience, confidence, json.dumps(metadata),
         json.dumps(vecs[0]) if vecs else None, now, now, now, pinned))
    retired = []
    targets = list(metadata.get("supersedes", []))
    for old_id in list(targets):
        # A correction aimed at a raw turn that sleep already distilled must
        # also retire the semantic entry that now carries that fact.
        r = db.execute("SELECT metadata FROM memory_item WHERE id=?",
                       (old_id,)).fetchone()
        try:
            into = json.loads(r["metadata"] or "{}").get("distilled_into") if r else None
        except json.JSONDecodeError:
            into = None
        if into and into not in targets:
            targets.append(into)
    for old_id in targets:
        db.execute("UPDATE memory_item SET superseded_by=? WHERE id=?",
                   (new_id, old_id))
        tombstone(db, old_id, f"superseded by {new_id}", at=now)
        retired.append(old_id)
    skey = metadata.get("supersession_key")
    if skey:
        prior = db.execute(
            """SELECT id FROM memory_item WHERE id != ? AND status != 'rejected'
               AND json_extract(metadata, '$.supersession_key') = ?""",
            (new_id, skey)).fetchall()
        for p in prior:
            db.execute("UPDATE memory_item SET superseded_by=? WHERE id=?",
                       (new_id, p["id"]))
            tombstone(db, p["id"], f"supersession key {skey} -> {new_id}",
                      at=now)
            retired.append(p["id"])
        if prior:
            print(f"supersession-key {skey}: retired {len(prior)} prior version(s)")
    if retired and not pinned:
        # v6: a correction of a pinned entry inherits the pin.
        q = ",".join("?" * len(retired))
        if db.execute(f"SELECT 1 FROM memory_item WHERE pinned=1 AND id IN ({q})",
                      retired).fetchone():
            pinned = 1
            db.execute("UPDATE memory_item SET pinned=1 WHERE id=?", (new_id,))
    for parent in parent_ids:
        db.execute(
            """INSERT INTO memory_edge
               (id, created, updated, project, subject_id, predicate,
                object_id, source_id)
               VALUES (?, ?, ?, ?, ?, 'derived_from', ?, ?)""",
            (uuid.uuid4().hex[:24], now, now, args.project, new_id, parent, new_id))
    db.commit()
    db.close()
    _crash("after_commit")
    if not getattr(args, "no_log", False):
        log_md(args.db, {
            "op": "capture", "id": new_id, "at": now, "speaker": args.speaker,
            "provenance": provenance, "text": text, "salience": salience,
            "salience_manual": bool(args.salience), "project": args.project,
            "session": args.session or "", "turn": args.turn,
            "supersedes": sorted(set(retired)), "supersession_key": skey or "",
            "parents": parent_ids, "protected": bool(args.protected),
            "novelty": novelty, "source": src,
            "quote": metadata.get("quote", {}), "pinned": bool(pinned)},
            f"[{provenance}] {text}")
        # 6.5: connect the new node (same call, after its log line exists).
        graph_link(args.db, [new_id])
    # Terse receipt: the id and the one number that decides its fate.
    as_json = getattr(args, "json", False)
    if not as_json:
        print(f"saved id={short(new_id)} salience={salience}"
              + (f" provenance={provenance}" if VERBOSE else ""))
    upk = None
    if AUTO and not _REPLAYING and not getattr(args, "no_auto", False):
        upk = upkeep_step(args.db, trigger="capture")
    args._result = {"id": new_id, "salience": salience, "upkeep": upk}
    if as_json:
        print(json.dumps(args._result, ensure_ascii=False))
    if vecs is None and not os.environ.get("MEMORYKIT_NO_EMBED"):
        db = connect(args.db)
        if not state_get(db, "warned_no_embed", False):
            print("note: no embedder installed; keyword mode. Run `backfill` "
                  "after `pip install fastembed` (shown once)", file=sys.stderr)
            state_set(db, "warned_no_embed", True)
            db.commit()
        db.close()
    return 0


_TOK = re.compile(r"\w+")


# Function words that appear in nearly every entry. They carry no lexical
# evidence and only dilute BM25. Negations are deliberately NOT here:
# "not", "never", "no", "without" change meaning, and value_change() and
# the conflict flags depend on them.
STOPWORDS = frozenset("""
a an the and or but if then so of to in on at by for from with as into onto
over under about after before between through during is am are was were be
been being do does did doing have has had having it its this that these those
there here i me my mine we us our you your he him his she her they them their
what which who whom whose when where why how all any each both few more most
other some such only own same than too very can will just should would could
may might must shall also up down out off again once s t ll d re ve m
""".split())


def _tokens(text):
    """Lexical tokens: lowercase words, 2+ chars, stopwords removed. Used for
    both queries and documents, so they always agree."""
    return [t for t in _TOK.findall((text or "").lower())
            if len(t) > 1 and t not in STOPWORDS]


def _bm25(query_toks, docs, k1=1.2, b=0.75):
    """Plain BM25 over the candidate set. Stdlib only. One pass: only the
    query's terms are counted, and only documents containing one are scored."""
    n = len(docs)
    if not n:
        return [], {}
    q = set(query_toks)
    avgdl = sum(len(d) for d in docs) / n or 1.0
    df = dict.fromkeys(q, 0)
    hits = []
    for i, d in enumerate(docs):
        common = q.intersection(d)
        if common:
            for t in common:
                df[t] += 1
            hits.append((i, common))
    idf = {t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in q}
    out = [0.0] * n
    for i, common in hits:
        d = docs[i]
        norm = k1 * (1 - b + b * len(d) / avgdl)
        sc = 0.0
        for t in common:
            f = d.count(t)
            sc += idf[t] * f * (k1 + 1) / (f + norm)
        out[i] = sc
    return out, idf


def _cache_tables(db):
    db.execute("CREATE TABLE IF NOT EXISTS lex_cache (id TEXT PRIMARY KEY, toks TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS vec_cache (id TEXT PRIMARY KEY, v BLOB)")


def _cache_read(db, sql, readonly):
    """Read a derived cache; readonly callers (6.2 brief) never create it."""
    if not readonly:
        _cache_tables(db)
    try:
        return dict(db.execute(sql))
    except sqlite3.OperationalError:
        return {}


def _doc_tokens(db, rows, readonly=False):
    """Per-row lexical tokens, cached by id (entry text never changes after
    capture). Derived data: safe to drop, refilled on demand, never logged.
    readonly=True reads the cache if it exists and never writes it."""
    have = _cache_read(db, "SELECT id, toks FROM lex_cache", readonly)
    out, new = [], []
    for r in rows:
        t = have.get(r["id"])
        if t is None:
            t = " ".join(_tokens(_body(r["content"])))
            new.append((r["id"], t))
        out.append(t.split() if t else [])
    if new and not readonly:
        db.executemany("INSERT OR REPLACE INTO lex_cache VALUES (?, ?)", new)
        db.commit()
    return out


def _doc_sims(db, rows, qvec, readonly=False):
    """Cosine of every row to the query. With numpy (always present when the
    embedder is), vectors are cached as normalized float32 blobs and scored
    in one matrix product; otherwise falls back to pure Python."""
    try:
        import numpy as np
    except ImportError:
        return [cosine(qvec, v) if (v := load_vec(r)) else 0.0 for r in rows]
    have = _cache_read(db, "SELECT id, v FROM vec_cache", readonly)
    dim = len(qvec)
    mat = np.zeros((len(rows), dim), dtype=np.float32)
    new = []
    for i, r in enumerate(rows):
        blob = have.get(r["id"])
        if blob is None:
            v = load_vec(r)
            if not v or len(v) != dim:
                continue
            a = np.asarray(v, dtype=np.float32)
            nrm = float(np.linalg.norm(a))
            if not nrm:
                continue
            a /= nrm
            new.append((r["id"], a.tobytes()))
            mat[i] = a
        elif len(blob) == dim * 4:
            mat[i] = np.frombuffer(blob, dtype=np.float32)
    if new and not readonly:
        db.executemany("INSERT OR REPLACE INTO vec_cache VALUES (?, ?)", new)
        db.commit()
    q = np.asarray(qvec, dtype=np.float32)
    q /= (np.linalg.norm(q) or 1.0)
    return (mat @ q).tolist()


def _minmax(xs):
    """Scale to 0..1 across candidates. A tie means no discrimination, not
    no match: tied positive signals score 1.0 (a one-entry store must still
    find its entry)."""
    lo, hi = min(xs), max(xs)
    if hi <= lo:
        return [1.0 if x > 0 else 0.0 for x in xs]
    return [(x - lo) / (hi - lo) for x in xs]


def _source_of(r):
    try:
        return json.loads(r["metadata"] or "{}").get("source", "")
    except (json.JSONDecodeError, TypeError):
        return ""


# ------------------------------------------------- 6.6: entities, constraints, query log
#
# Entities. A small registry of names (an employer, a street address, a site,
# a parent company), each with aliases and undirected links to other entities.
# It lives in memorykit_state and every change is logged as an `entity`
# record, so `reindex` rebuilds it. A query that names an entity (its name or
# any alias, matched as a whole word sequence; "&" reads as "and", so
# "H&T" == "H & T" == "H and T") is expanded to the entities linked to it, up
# to ENTITY_HOPS hops. Rows naming a matched entity get a bonus; rows naming
# only a linked one join the candidates, damped below the direct hits.
#
# Constraints. A standing user rule ("skip jobs on that campus until ...") is
# a row marked `constraint`: metadata plus a logged `constraint` record, so it
# survives reindex. It carries a scope (entity names or plain phrases), an
# optional expiry and a note. A constraint is held like a pin (never gc'd,
# deduped, merged into another row, distilled, auto-superseded or quarantined;
# an explicit `supersede` carries it to the correction). It outranks status
# chatter in ranking, and search / pre-turn / brief always show it FIRST when
# the query overlaps its scope, an entity linked to its scope, or an entity
# its own text names. Past its expiry it is still shown, tagged STALE, so the
# reader confirms it with the user; nothing drops it silently.
#
# Query log. Every `search` and `pre-turn` query (and `hook pre`, which runs
# pre-turn) is appended to a JSONL file with the ids it returned, the
# constraints it surfaced and the entities it matched, so a miss can be traced
# afterwards. `brief` stays strictly read-only and logs only when
# MEMORYKIT_QUERY_LOG names a file. `query-log` reads it back.

ENTITY_HOPS = int(os.environ.get("MEMORYKIT_ENTITY_HOPS", "2"))
ENTITY_DIRECT = float(os.environ.get("MEMORYKIT_ENTITY_DIRECT", "0.35"))
ENTITY_LINKED = float(os.environ.get("MEMORYKIT_ENTITY_LINKED", "0.4"))
CONSTRAINT_BOOST = float(os.environ.get("MEMORYKIT_CONSTRAINT_BOOST", "2.0"))
CONSTRAINT_MAX = int(os.environ.get("MEMORYKIT_CONSTRAINT_MAX", "3"))
CONSTRAINT_MIN_COS = float(os.environ.get("MEMORYKIT_CONSTRAINT_COS", "0.62"))
RULE_TILT = float(os.environ.get("MEMORYKIT_RULE_TILT", "1.3"))
STANDING_TILT = float(os.environ.get("MEMORYKIT_STANDING_TILT", "1.15"))
CHATTER_TILT = float(os.environ.get("MEMORYKIT_CHATTER_TILT", "0.9"))
QUERY_LOG_MAX = int(os.environ.get("MEMORYKIT_QUERY_LOG_MAX", str(5 * 1024 * 1024)))

# A user's own standing wording ("skip", "take it off the list", "until X
# decides"), on top of DECISION_RE. Tilts user-said rows up a little.
STANDING_RE = re.compile(
    r"\b(skip|avoid|exclude|rule (?:it |them )?out|off the list|take (?:it|them) off"
    r"|don'?t (?:apply|send|book|use|ever)|do not (?:apply|send|book|use)"
    r"|until .{0,60}\bdecid)", re.I)
# Status chatter: notices about a thing rather than rules about it.
CHATTER_RE = re.compile(
    r"(sent you a (?:new )?message|new message on indeed|invited you to (?:schedule|apply)"
    r"|application (?:was )?(?:received|viewed|submitted)|thanks? (?:you )?for "
    r"(?:applying|your application|your interest)|^\s*(?:to|from|subject|cc):\s"
    r"|\bunsubscribe\b|email doesn't show|\bnotification\b|\bnew job alert\b)", re.I | re.M)

_LAST_RECALL = {}  # what the last search_lines surfaced, for the query log


def _ent_words(text):
    return re.findall(r"[a-z0-9]+", (text or "").lower().replace("&", " and "))


def _ent_key(name):
    return " ".join(_ent_words(name))


def entity_registry(db, readonly=False):
    if readonly:
        try:
            r = db.execute("SELECT value FROM memorykit_state WHERE key='entities'").fetchone()
            return json.loads(r[0]) if r else {}
        except (sqlite3.OperationalError, ValueError, TypeError):
            return {}
    return state_get(db, "entities", {}) or {}


def _ent_phrases(reg, key):
    e = reg.get(key) or {}
    out = [key] + [_ent_key(a) for a in e.get("aliases", [])]
    return [p for p in dict.fromkeys(out) if p]


def _ent_resolve(reg, name):
    """The registry key a name or alias refers to, or None."""
    k = _ent_key(name)
    if k in reg:
        return k
    for key, e in reg.items():
        if k in (_ent_key(a) for a in e.get("aliases", [])):
            return key
    return None


def _padded(words):
    return " " + " ".join(words) + " "


def entity_match(reg, text, hops=None):
    """{key: hop}: entities the text names (hop 0) and the entities linked to
    them, breadth first, up to `hops` hops."""
    if not reg:
        return {}
    hops = ENTITY_HOPS if hops is None else hops
    w = _padded(_ent_words(text))
    found = {k: 0 for k in reg if any(f" {p} " in w for p in _ent_phrases(reg, k))}
    frontier = list(found)
    for hop in range(1, hops + 1):
        nxt = []
        for k in frontier:
            for m in (reg.get(k) or {}).get("links", []):
                if m in reg and m not in found:
                    found[m] = hop
                    nxt.append(m)
        frontier = nxt
    return found


def _entity_apply(db, rec):
    """Apply one logged `entity` record to the registry (also used by reindex)."""
    reg = entity_registry(db)
    act = rec.get("action")

    def ensure(name):
        k = _ent_resolve(reg, name) or _ent_key(name)
        if not k:
            raise ValueError(f"entity name {name!r} has no letters or digits")
        reg.setdefault(k, {"name": name.strip(), "aliases": [], "links": [], "kind": ""})
        return k

    if act == "add":
        k = ensure(rec["name"])
        e = reg[k]
        for a in rec.get("aliases", []) or []:
            if _ent_key(a) and _ent_key(a) != k and a not in e["aliases"]:
                e["aliases"].append(a.strip())
        if rec.get("kind"):
            e["kind"] = rec["kind"]
        if rec.get("note"):
            e["note"] = rec["note"]
        for other in rec.get("links", []) or []:
            o = ensure(other)
            if o != k:
                if o not in e["links"]:
                    e["links"].append(o)
                if k not in reg[o]["links"]:
                    reg[o]["links"].append(k)
    elif act in ("link", "unlink"):
        a = ensure(rec["a"]) if act == "link" else _ent_resolve(reg, rec["a"])
        b = ensure(rec["b"]) if act == "link" else _ent_resolve(reg, rec["b"])
        if not a or not b or a == b:
            raise ValueError("unlink needs two different known entities" if act == "unlink"
                             else "an entity cannot link to itself")
        for x, y in ((a, b), (b, a)):
            ls = reg[x]["links"]
            if act == "link" and y not in ls:
                ls.append(y)
            elif act == "unlink" and y in ls:
                ls.remove(y)
    elif act == "unalias":
        k = _ent_resolve(reg, rec["name"])
        if not k:
            raise ValueError(f"no entity {rec['name']!r}")
        drop = {_ent_key(a) for a in rec.get("aliases", [])}
        reg[k]["aliases"] = [a for a in reg[k]["aliases"] if _ent_key(a) not in drop]
    elif act == "rm":
        k = _ent_resolve(reg, rec["name"])
        if not k:
            raise ValueError(f"no entity {rec['name']!r}")
        reg.pop(k)
        for e in reg.values():
            if k in e["links"]:
                e["links"].remove(k)
    else:
        raise ValueError(f"unknown entity action {act!r}")
    state_set(db, "entities", reg)
    return reg


def cmd_entity(args):
    db = connect(args.db)
    try:
        reg = entity_registry(db)
        act = args.action
        names = args.names or []
        if act == "list":
            if args.json:
                print(json.dumps(reg, ensure_ascii=False))
            elif not reg:
                print("(no entities)")
            else:
                for k in sorted(reg):
                    e = reg[k]
                    links = ", ".join(reg[m]["name"] for m in e["links"] if m in reg)
                    print(f"{e['name']}" + (f" [{e['kind']}]" if e.get("kind") else "")
                          + (f" aka {'; '.join(e['aliases'])}" if e["aliases"] else "")
                          + (f" <-> {links}" if links else ""))
            return 0
        if act in ("show", "expand"):
            text = args.query if act == "expand" else (names[0] if names else "")
            if act == "show":
                k = _ent_resolve(reg, text)
                if not k:
                    print(f"no entity {text!r}", file=sys.stderr)
                    return 1
                hit = {k: 0}
                frontier = [k]
                for hop in range(1, ENTITY_HOPS + 1):
                    nxt = []
                    for x in frontier:
                        for m in reg[x]["links"]:
                            if m in reg and m not in hit:
                                hit[m] = hop
                                nxt.append(m)
                    frontier = nxt
            else:
                if not (text or "").strip():
                    print("ERROR: expand needs --query", file=sys.stderr)
                    return 2
                hit = entity_match(reg, text)
            if args.json:
                print(json.dumps({reg[k]["name"]: h for k, h in hit.items()}, ensure_ascii=False))
            elif not hit:
                print("(no entity named)")
            else:
                for k, h in sorted(hit.items(), key=lambda x: (x[1], x[0])):
                    print(f"hop {h}: {reg[k]['name']}"
                          + (f" (aka {'; '.join(reg[k]['aliases'])})" if reg[k]["aliases"] else ""))
            return 0
        at = getattr(args, "force_at", None) or now_iso()
        if act == "add":
            if len(names) != 1:
                print("ERROR: entity add NAME [--alias A]... [--link OTHER]...", file=sys.stderr)
                return 2
            rec = {"op": "entity", "action": "add", "name": names[0],
                   "aliases": args.alias or [], "links": args.link or [],
                   "kind": args.kind or "", "at": at}
            if args.note:
                rec["note"] = args.note
        elif act in ("link", "unlink"):
            if len(names) != 2:
                print(f"ERROR: entity {act} A B", file=sys.stderr)
                return 2
            rec = {"op": "entity", "action": act, "a": names[0], "b": names[1], "at": at}
        elif act == "unalias":
            if len(names) != 1 or not args.alias:
                print("ERROR: entity unalias NAME --alias A", file=sys.stderr)
                return 2
            rec = {"op": "entity", "action": "unalias", "name": names[0],
                   "aliases": args.alias, "at": at}
        elif act == "rm":
            if len(names) != 1:
                print("ERROR: entity rm NAME", file=sys.stderr)
                return 2
            rec = {"op": "entity", "action": "rm", "name": names[0], "at": at}
        else:
            print(f"ERROR: unknown action {act}", file=sys.stderr)
            return 2
        try:
            reg = _entity_apply(db, rec)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
        db.commit()
    finally:
        db.close()
    shown = {k: v for k, v in rec.items() if k not in ("op", "at", "action")}
    log_md(args.db, rec, f"entity {act} " + json.dumps(shown, ensure_ascii=False))
    if act == "add":
        k = _ent_resolve(reg, names[0])
        e = reg[k]
        print(f"entity {e['name']}: {len(e['aliases'])} alias(es), "
              f"{len(e['links'])} link(s)")
    else:
        print(f"entity {act} ok")
    return 0


# ---- constraints

def is_constraint(row):
    md = _col(row, "metadata")
    if not md:
        return False
    try:
        md = json.loads(md) if isinstance(md, str) else md
    except (ValueError, TypeError):
        return False
    return isinstance(md, dict) and bool(md.get("constraint"))


def is_held(row):
    """A pin or a constraint: automation never retires either."""
    return is_pinned(row) or is_constraint(row)


def _parse_expiry(s):
    """'' -> ''. A bare date means the END of that day in local time
    (MEMORYKIT_TZ, an IANA name, else the system zone). A datetime without an
    offset is local time. Returns ISO 8601 with an offset."""
    s = (s or "").strip()
    if not s:
        return ""
    tzname = os.environ.get("MEMORYKIT_TZ", "")
    tz = None
    if tzname:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(tzname)
        except Exception:
            raise ValueError(f"unknown MEMORYKIT_TZ {tzname!r}")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        dt = datetime.datetime.strptime(s, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
    else:
        try:
            dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"--expires wants YYYY-MM-DD or an ISO datetime, not {s!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz) if tz else dt.astimezone()
    return dt.isoformat()


def constraint_status(c, now=None):
    """(stale, tag) for a constraint dict."""
    exp = (c or {}).get("expires_at") or ""
    if not exp:
        return False, "[constraint]"
    try:
        dt = datetime.datetime.fromisoformat(exp)
    except ValueError:
        return False, "[constraint]"
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now > dt:
        return True, f"[constraint STALE since {exp[:10]}: confirm it still holds]"
    return False, f"[constraint until {exp[:10]}]"


def _constraint_rows(db):
    try:
        return db.execute(
            "SELECT * FROM memory_item WHERE status != 'rejected' AND superseded_by IS NULL "
            "AND metadata LIKE '%\"constraint\"%'").fetchall()
    except sqlite3.OperationalError:
        return []


def constraint_rows(db, query, readonly=False, now=None):
    """Live constraints whose scope overlaps `query`, in order: active before
    stale, then newest. Returns [(row, constraint dict, stale, tag, why)].
    Overlap: a scope entry names an entity the query matches (directly or by
    link), a plain scope phrase appears in the query, or the constraint's own
    text names an entity the query matches."""
    rows = _constraint_rows(db)
    if not rows or not (query or "").strip():
        return []
    reg = entity_registry(db, readonly)
    hit = entity_match(reg, query)
    qw = _padded(_ent_words(query))
    out = []
    for r in rows:
        c = _md_of(r).get("constraint")
        if not isinstance(c, dict):
            continue
        why = ""
        for s in c.get("scope", []) or []:
            k = _ent_resolve(reg, s)
            if k and k in hit:
                why = reg[k]["name"]
                break
            if not k and _ent_key(s) and f" {_ent_key(s)} " in qw:
                why = s
                break
        if not why and hit:
            bw = _padded(_ent_words(_body(r["content"])))
            for k in hit:
                if any(f" {p} " in bw for p in _ent_phrases(reg, k)):
                    why = reg[k]["name"]
                    break
        if why:
            stale, tag = constraint_status(c, now)
            out.append((r, c, stale, tag, why))
    out.sort(key=lambda x: (x[2], x[0]["learned_at"]))  # active first, then oldest
    return out


def _constraint_apply(db, rec, on=True):
    r = db.execute("SELECT metadata FROM memory_item WHERE id=?", (rec["id"],)).fetchone()
    if not r:
        raise ValueError(f"no entry {rec['id']}")
    md = json.loads(r["metadata"] or "{}")
    if on:
        md["constraint"] = {"scope": rec.get("scope", []) or [],
                            "expires_at": rec.get("expires_at", "") or "",
                            "note": rec.get("note", "") or "", "since": rec.get("at")}
    else:
        md.pop("constraint", None)
    db.execute("UPDATE memory_item SET metadata=?, updated=? WHERE id=?",
               (json.dumps(md), rec.get("at") or now_iso(), rec["id"]))


def cmd_constraint(args):
    if args.list:
        db = connect(args.db)
        try:
            rows = _constraint_rows(db)
            items = []
            for r in rows:
                c = _md_of(r).get("constraint") or {}
                stale, tag = constraint_status(c)
                items.append({"id": short(r["id"]), "stale": stale,
                              "expires_at": c.get("expires_at", ""), "scope": c.get("scope", []),
                              "note": c.get("note", ""),
                              "text": " ".join(_body(r["content"]).split())[:160]})
        finally:
            db.close()
        if args.json:
            print(json.dumps(items, ensure_ascii=False))
        elif not items:
            print("(no constraints)")
        else:
            for it in items:
                print(f"{it['id']} {'STALE' if it['stale'] else 'active'}"
                      + (f" until {it['expires_at'][:10]}" if it["expires_at"] else "")
                      + (f" scope={'; '.join(it['scope'])}" if it["scope"] else "")
                      + f" | {it['text']}")
        return 0
    if not args.id:
        print("ERROR: give an id (or --list)", file=sys.stderr)
        return 2
    db = connect(args.db)
    at = getattr(args, "force_at", None) or now_iso()
    try:
        r = db.execute("SELECT * FROM memory_item WHERE id=?", (args.id,)).fetchone()
        if not r:
            print(f"ERROR: no entry {args.id}", file=sys.stderr)
            return 2
        if args.clear:
            if not is_constraint(r):
                print(f"{short(args.id)} is not a constraint")
                return 0
            _constraint_apply(db, {"id": args.id, "at": at}, on=False)
            db.commit()
            rec = {"op": "unconstraint", "id": args.id, "at": at}
            disp = f"unconstraint {short(args.id)}"
        else:
            if r["superseded_by"]:
                print(f"ERROR: {short(args.id)} was superseded by "
                      f"{short(r['superseded_by'])}; mark that one", file=sys.stderr)
                return 2
            try:
                exp = _parse_expiry(args.expires) if args.expires is not None else None
            except ValueError as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 2
            old = _md_of(r).get("constraint") or {}
            scope = list(dict.fromkeys((old.get("scope") or []) + (args.scope or []))) \
                if not args.replace_scope else (args.scope or [])
            rec = {"op": "constraint", "id": args.id, "scope": scope,
                   "expires_at": old.get("expires_at", "") if exp is None else exp,
                   "note": args.note if args.note is not None else old.get("note", ""),
                   "at": at}
            restored = 0
            if r["status"] == "rejected":
                restored = restore(db, args.id, at)  # a rule worth holding is worth keeping
            _constraint_apply(db, rec)
            db.commit()
            if restored:
                log_md(args.db, {"op": "restore", "id": args.id, "at": at},
                       f"restore {short(args.id)}")
            disp = (f"constraint {short(args.id)} scope={'; '.join(scope) or '-'}"
                    + (f" until {rec['expires_at']}" if rec["expires_at"] else ""))
    finally:
        db.close()
    log_md(args.db, rec, disp)
    if not args.clear and args.pin:
        _pin_set(args.db, args.id, True, why="constraint")
    print(("cleared " if args.clear else "") + disp)
    return 0


# ---- query log

def query_log_path(db_path, explicit_only=False):
    v = os.environ.get("MEMORYKIT_QUERY_LOG", "")
    if v.lower() in ("0", "off", "no", "false", "none"):
        return ""
    if v:
        return v
    if explicit_only:
        return ""
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "query-log.jsonl")


def _qlog(db_path, cmd, query, ids, explicit_only=False):
    if _REPLAYING or not (query or "").strip():
        return
    p = query_log_path(db_path, explicit_only)
    if not p:
        return
    rec = {"at": now_iso(), "cmd": cmd, "query": query, "ids": [short(i) for i in ids]}
    for k in ("constraints", "entities"):
        if _LAST_RECALL.get(k):
            rec[k] = _LAST_RECALL[k]
    try:
        if os.path.exists(p) and os.path.getsize(p) > QUERY_LOG_MAX:
            os.replace(p, p + ".1")
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as e:  # never cost the caller its recall
        print(f"memorykit: query log {p} not written: {e}", file=sys.stderr)


def cmd_query_log(args):
    p = query_log_path(args.db)
    if not p or not os.path.exists(p):
        print("(no query log)" + (f" at {p}" if p else " (MEMORYKIT_QUERY_LOG is off)"))
        return 1
    out = []
    with open(p, encoding="utf-8") as fh:
        for ln in fh:
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if args.grep and args.grep.lower() not in rec.get("query", "").lower():
                continue
            if args.id and not any(i.startswith(args.id[:SHORT_ID] if SHORT_ID else args.id)
                                   for i in rec.get("ids", []) + rec.get("constraints", [])):
                continue
            out.append(rec)
    out = out[-args.tail:] if args.tail else out
    for rec in out:
        if args.json:
            print(json.dumps(rec, ensure_ascii=False))
        else:
            print(f"{rec.get('at', '')[:19]} {rec.get('cmd')} {rec.get('query')!r} -> "
                  f"{' '.join(rec.get('ids', [])) or '(none)'}"
                  + (f" constraints={' '.join(rec['constraints'])}" if rec.get("constraints") else "")
                  + (f" entities={'; '.join(rec['entities'])}" if rec.get("entities") else ""))
    return 0 if out else 1


def search_rows(db, query, limit, source="", readonly=False):
    """Hybrid retrieval, live rows only.

    relevance = (1-w) * minmax(cosine) + w * minmax(BM25), where w is how much
    of the query's IDF mass the best lexical match covers, squared. Exact
    wording leans lexical, paraphrase leans semantic. Keyword mode is BM25.
    Salience and recency only TILT relevance (x0.8..1.0 and x0.9..1.0);
    they never outrank it. On a 36-query benchmark the old product
    (sim x salience) put the target in the top 5 about 10% of the time."""
    rows = live_rows(db)
    if source:
        want = source.strip().lower()
        rows = [r for r in rows if _source_of(r).lower() == want]
    if not rows:
        return []
    vecs = embed_texts([query[:4000]])
    qvec = vecs[0] if vecs else None
    qt = _tokens(query)
    docs = _doc_tokens(db, rows, readonly)
    lex, idf = _bm25(qt, docs)
    best = max(range(len(rows)), key=lambda i: lex[i])
    tot = sum(idf.values()) or 1.0
    cover = sum(v for t, v in idf.items() if t in set(docs[best])) / tot
    w = cover ** 2
    sims = None
    if qvec:
        sims = _doc_sims(db, rows, qvec, readonly)
    if sims and any(sims):
        sn, ln = _minmax(sims), _minmax(lex) if max(lex) > 0 else [0.0] * len(lex)
        rel = [(1 - w) * a + w * b for a, b in zip(sn, ln)]
    else:
        # Keyword mode: rank by BM25; report query-token coverage as the
        # absolute "sim" (callers like correlate threshold on it).
        qs = set(t for t in qt if len(t) > 2)
        sims = [len(qs & set(d)) / len(qs) if qs else 0.0 for d in docs]
        rel = lex
    now = datetime.datetime.now(datetime.timezone.utc)
    # 6.6: entity expansion. Rows naming an entity the query names get a
    # bonus; rows naming only a LINKED entity join at a damped relevance.
    reg = entity_registry(db, readonly)
    ehit = entity_match(reg, query) if reg else {}
    direct = [p for k, h in ehit.items() if h == 0 for p in _ent_phrases(reg, k)]
    linked = [p for k, h in ehit.items() if h > 0 for p in _ent_phrases(reg, k)]
    top = max(rel) if rel and max(rel) > 0 else 1.0
    _LAST_RECALL["entities"] = [reg[k]["name"] for k, h in sorted(
        ehit.items(), key=lambda x: (x[1], x[0]))]
    scored = []
    for r, rv, lx, sm in zip(rows, rel, lex, sims):
        ent = 0
        if ehit:
            bw = _padded(_ent_words(_body(r["content"])))
            if any(f" {p} " in bw for p in direct):
                ent = 2
            elif any(f" {p} " in bw for p in linked):
                ent = 1
        # Filter on the raw signals, never on the normalized one: min-max puts
        # the weakest candidate at 0, which would make it unreachable in a
        # small store. A small raw-similarity term keeps it ordered.
        if lx <= 0 and sm <= 0 and not ent:
            continue
        rv = rv + 1e-3 * max(sm, 0.0)
        if ent == 2:
            rv += ENTITY_DIRECT * top
        elif ent == 1:
            rv = max(rv, ENTITY_LINKED * top)
        try:
            accessed = datetime.datetime.fromisoformat(r["last_accessed_at"])
            age_days = max(0.0, (now - accessed).total_seconds() / 86400)
        except (ValueError, TypeError):
            age_days = 0.0
        recency = 1.0 / (1.0 + age_days / 30.0)
        score = rv * (0.8 + 0.2 * r["salience"] / 10.0) * (0.9 + 0.1 * recency)
        # 6.6: rules outrank chatter about the same topic. A constraint is
        # boosted only when it is actually relevant (a lexical hit, a real
        # cosine, or an entity match), never on a stray low cosine.
        body = None
        if is_constraint(r):
            if lx > 0 or sm >= CONSTRAINT_MIN_COS or ent:
                score *= CONSTRAINT_BOOST
        elif r["type"] == "rule":
            score *= RULE_TILT
        else:
            body = _body(r["content"])
            if CHATTER_RE.search(body):
                score *= CHATTER_TILT
            elif _md_of(r).get("provenance") == "user-said" and (
                    STANDING_RE.search(body) or DECISION_RE.search(body)):
                score *= STANDING_TILT
        scored.append((r, score, sm))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:limit]


def snippet(text, query, width, qvec=None):
    """The `width`-char window of `text` that best answers `query`.

    Windows are scored on query-word overlap (5-char stems, so "stored"
    meets "store"); when no window shares a word (pure paraphrase) and an
    embedder is present, windows are ranked by cosine instead. Costs CPU,
    never tokens; saves the reader from paying for a whole entry."""
    text = " ".join(_body(text).split())
    if len(text) <= width:
        return text
    stem = lambda w: w[:5]
    qs = {stem(t) for t in _tokens(query) if len(t) > 2}
    words = text.split(" ")
    pos, i = [], 0
    for wd in words:
        pos.append(i)
        i += len(wd) + 1
    hitw = [{stem(t) for t in _tokens(wd)} & qs for wd in words]
    starts, scores = [], []
    step = max(1, len(words) // 60)  # cap the number of candidate windows
    # Candidate windows open just before a matched word, so ties resolve to
    # a window that starts at the evidence instead of trailing into it.
    cands = sorted({max(0, k - 2) for k, h in enumerate(hitw) if h}) or \
        list(range(0, len(words), step))
    for k in cands:
        j, got = k, set()
        while j < len(words) and pos[j] - pos[k] < width:
            got |= hitw[j]  # distinct query words covered, not repeats
            j += 1
        starts.append(k)
        scores.append(len(got))
    best_k = starts[max(range(len(starts)), key=lambda x: scores[x])]
    if max(scores) == 0 and qvec:
        wins = [text[pos[k]:pos[k] + width] for k in starts]
        vecs = embed_texts(wins)
        if vecs:
            best_k = starts[max(range(len(wins)), key=lambda x: cosine(qvec, vecs[x]))]
    start = pos[best_k]
    end = start + width
    out = text[start:end].rsplit(" ", 1)[0] if end < len(text) else text[start:]
    return ("…" if start else "") + out + ("…" if end < len(text) else "")


def search_lines(db, query, limit, chars=SNIPPET_CHARS, budget=0, source="",
                 verbose=False, skip_ids=(), only_constraints=False):
    """Ranked hits as terse lines within an approximate token budget
    (4 chars a token). Bumps access stats for what it shows."""
    _LAST_RECALL.clear()
    if only_constraints:  # 6.6.1: the constraint slot alone (pre-turn with prefer_source)
        hits = []
    else:
        hits = search_rows(db, query, limit + len(skip_ids), source)
        hits = expand_hits(db, hits, limit + len(skip_ids), source=source)  # 6.5
    # 6.6: constraints whose scope the query overlaps go first, tagged, and
    # are shown even when the budget is tight (at most CONSTRAINT_MAX).
    cons = [] if (source and not only_constraints) else [c for c in constraint_rows(db, query)
                              if c[0]["id"] not in skip_ids][:max(0, CONSTRAINT_MAX)]
    tags = {c[0]["id"]: (c[3], c[4]) for c in cons}
    if cons:
        hits = [(c[0], float("inf"), 1.0, "") for c in cons] + \
            [h for h in hits if h[0]["id"] not in tags]
        _LAST_RECALL["constraints"] = [short(c[0]["id"]) for c in cons]
    qv = embed_texts([query[:4000]]) if hits else None
    qv = qv[0] if qv else None
    used, lines, ids, seen = 0, [], [], set()
    for r, score, sim, via in hits:
        if r["id"] in skip_ids or len(lines) >= limit:
            continue
        # a constraint's window is picked around the query AND its matched scope
        snip = snippet(r["content"], query + (" " + tags[r["id"]][1] if r["id"] in tags else ""),
                       chars, qv)
        if snip in seen and r["id"] not in tags:
            continue  # identical text already shown: pay for it once
        seen.add(snip)
        tag = ""
        if r["id"] in tags:
            tag = f"{tags[r['id']][0][:-1]}; scope: {tags[r['id']][1]}] "
        if verbose:
            line = (f"- id={r['id']} type={r['type']} sal={r['salience']} "
                    f"conf={r['confidence']} "
                    + ("constraint" if r["id"] in tags else f"score={score:.3f}")
                    + (f" via={via}" if via else "") + f"\n  {tag}{snip}")
        else:
            src = _source_of(r)
            hop = f" (via {via[:6]})" if via else ""
            line = f"{short(r['id'])} {r['type']}{'@' + src if src else ''}{hop} {tag}{snip}"
        cost = len(line) // 4 + 1
        if budget and lines and used + cost > budget and r["id"] not in tags:
            break
        lines.append(line)
        ids.append(r["id"])
        used += cost
        db.execute("UPDATE memory_item SET last_accessed_at=? WHERE id=?",
                   (now_iso(), r["id"]))
        if r["project"] != SEMANTIC_PROJECT and not via:
            # a neighbour shown by the hop is context, not a direct hit
            md = json.loads(r["metadata"] or "{}")
            md["hits"] = md.get("hits", 0) + 1
            db.execute("UPDATE memory_item SET metadata=? WHERE id=?",
                       (json.dumps(md), r["id"]))
    db.commit()
    return lines, ids


def cmd_search(args):
    db = connect(args.db)
    lines, ids = search_lines(db, args.query, args.limit, args.chars,
                              getattr(args, "budget", 0) or 0,
                              getattr(args, "source", ""), args.verbose)
    db.close()
    _qlog(args.db, "search", args.query, ids)  # 6.6
    print("\n".join(lines) if lines else "(no matches)")


def cmd_get(args):
    db = connect(args.db)
    r = db.execute("SELECT * FROM memory_item WHERE id=?", (args.id,)).fetchone()
    db.close()
    if not r:
        print(f"no entry {args.id}")
        return 1
    if getattr(args, "text", False):
        print(_body(r["content"]))  # just the words: cheapest full read
        return 0
    d = dict(r)
    if not getattr(args, "with_embedding", False):
        d.pop("embedding", None)  # 384 floats is thousands of tokens of noise
    print(json.dumps(d, default=str, ensure_ascii=False,
                     indent=2 if getattr(args, "pretty", False) else None))
    return 0


def cmd_supersede(args):
    db = connect(args.db)
    db.execute("UPDATE memory_item SET superseded_by=? WHERE id=?",
               (args.new, args.old))
    at = now_iso()
    tombstone(db, args.old, f"superseded by {args.new}", at=at)
    carried = db.execute("SELECT 1 FROM memory_item WHERE id=? AND pinned=1",
                         (args.old,)).fetchone() and db.execute(
        "UPDATE memory_item SET pinned=1 WHERE id=? AND pinned=0", (args.new,)).rowcount
    db.commit()
    db.close()
    oc = db_c = None
    try:
        db_c = connect(args.db)
        orow = db_c.execute("SELECT metadata FROM memory_item WHERE id=?", (args.old,)).fetchone()
        oc = _md_of(orow).get("constraint") if orow else None
        if oc and not is_constraint(db_c.execute(
                "SELECT metadata FROM memory_item WHERE id=?", (args.new,)).fetchone()):
            crec = {"op": "constraint", "id": args.new, "scope": oc.get("scope", []),
                    "expires_at": oc.get("expires_at", ""), "note": oc.get("note", ""),
                    "at": at, "why": f"carried from {args.old}"}
            _constraint_apply(db_c, crec)
            db_c.commit()
        else:
            oc = None
    finally:
        if db_c:
            db_c.close()
    if oc:  # 6.6: the correction inherits the constraint
        log_md(args.db, crec, f"constraint {short(args.new)} (carried from {short(args.old)})")
    if carried:  # v6: the correction inherits the pin
        log_md(args.db, {"op": "pin", "id": args.new, "at": at, "why": f"carried from {args.old}"},
               f"pin {short(args.new)} (carried from {short(args.old)})")
    log_md(args.db, {"op": "supersede", "old": args.old, "new": args.new,
                     "at": at},
           f"supersede {args.old} -> {args.new}")
    print(f"{args.old} superseded by {args.new} (old row kept, filtered from search)")


def identifier_only_diff(a, b):
    """True when two texts differ ONLY in identifier-like tokens."""
    if a == b:
        return False
    return IDENT_RE.sub("", a).strip() == IDENT_RE.sub("", b).strip()


def provenance_rank(row):
    # Facts outrank notes; higher confidence breaks ties.
    return (0 if row["type"] == "fact" else 1, -row["confidence"])


def dedup_rank(row):
    # v6: a pinned or mirrored row is always the one kept.
    return (0 if is_keeper(row) else 1,) + provenance_rank(row)


def _norm_text(c):
    c = re.sub(r"^\[turn provenance=[^\]]*\]\n", "", c or "")
    return " ".join(c.lower().split())


def dedup_candidates(rows):
    """Pairs (a, b, cos, txt) that pass every merge gate.

    Blocking: cosine is computed first (vectorized with numpy when present,
    in row chunks), and difflib only runs on pairs that clear the cosine
    gate. Rows without vectors (keyword mode) merge only on an exact match
    of normalized text, since there is no meaning signal to gate on.
    """
    out = []
    with_vec = [(r, load_vec(r)) for r in rows]
    vec_rows = [(r, v) for r, v in with_vec if v]
    no_vec = [r for r, v in with_vec if not v]
    pairs = []
    if vec_rows:
        try:
            import numpy as np
            M = np.array([v for _, v in vec_rows], dtype=np.float32)
            M /= np.maximum(np.linalg.norm(M, axis=1, keepdims=True), 1e-12)
            step = 512
            for i0 in range(0, len(M), step):
                sims = M[i0:i0 + step] @ M.T
                ii, jj = np.nonzero(sims >= DEDUP_COSINE)
                for i, j in zip(ii.tolist(), jj.tolist()):
                    gi = i0 + i
                    if j > gi:
                        pairs.append((gi, j, float(sims[i, j])))
        except ImportError:
            for gi in range(len(vec_rows)):
                for j in range(gi + 1, len(vec_rows)):
                    c = cosine(vec_rows[gi][1], vec_rows[j][1])
                    if c >= DEDUP_COSINE:
                        pairs.append((gi, j, c))
    for gi, j, c in pairs:
        a, b = vec_rows[gi][0], vec_rows[j][0]
        if a["type"] != b["type"]:
            continue
        txt = difflib.SequenceMatcher(None, (a["content"] or "")[:4000],
                                      (b["content"] or "")[:4000]).ratio()
        if txt >= DEDUP_TEXT and not identifier_only_diff(
                a["content"] or "", b["content"] or ""):
            out.append((a, b, c, txt))
    buckets = {}
    for r in no_vec:
        buckets.setdefault((r["type"], _norm_text(r["content"])), []).append(r)
    for group in buckets.values():
        for b in group[1:]:
            out.append((group[0], b, 0.0, 1.0))
    return out


def cmd_dedup(args):
    db = connect(args.db)
    rows = live_rows(db)
    merges = []
    seen = set()
    dedup_at = now_iso()
    for a, b, cos, txt in dedup_candidates(rows):
        if a["id"] in seen or b["id"] in seen:
            continue
        keep, drop = sorted([a, b], key=dedup_rank)
        if is_keeper(drop):
            continue  # v6: both pinned/mirrored; neither is retired
        merges.append((keep["id"], drop["id"], cos, txt))
        seen.add(drop["id"])
    if not merges:
        print("no merge candidates")
        db.close()
        return 0
    for keep, drop, cos, txt in merges:
        print(f"merge: keep {keep} drop {drop} (cos={cos:.3f} txt={txt:.3f})")
        if args.apply:
            db.execute("UPDATE memory_item SET superseded_by=? WHERE id=?",
                       (keep, drop))
            tombstone(db, drop, f"dedup merged into {keep}", at=dedup_at)
    if args.apply:
        db.commit()
        for keep, drop, _, _ in merges:
            log_md(args.db, {"op": "supersede", "old": drop, "new": keep,
                             "reason": "dedup", "at": dedup_at},
                   f"dedup {drop} -> {keep}")
        print(f"applied {len(merges)} merge(s); dropped rows kept as rejected")
    else:
        print("dry run — pass --apply to merge")
    db.close()
    return 0


def restore(db, eid, at=None):
    """Undo a quarantine and every cascade it caused. Returns rows restored."""
    # A restore is a human judgment that the entry is worth keeping, so it
    # restarts the decay clock (restored_at). learned_at keeps the true age.
    at = at or now_iso()
    row = db.execute("SELECT metadata FROM memory_item WHERE id=?",
                     (eid,)).fetchone()
    try:
        md = json.loads(row["metadata"]) if row and row["metadata"] else {}
    except json.JSONDecodeError:
        md = {}
    if not isinstance(md, dict):
        md = {}
    md["restored_at"] = at
    md.pop("tombstoned_at", None)
    db.execute("UPDATE memory_item SET status='confirmed', updated=?, metadata=?"
               " WHERE id=?", (at, json.dumps(md), eid))
    n = 1
    kids = db.execute(
        "SELECT subject_id FROM memory_edge WHERE object_id=? "
        "AND predicate='derived_from'", (eid,)).fetchall()
    for k in kids:
        r = db.execute("SELECT status, metadata FROM memory_item WHERE id=?",
                       (k["subject_id"],)).fetchone()
        if r and r["status"] == "rejected" and \
                f"cascade from {eid}" in (r["metadata"] or ""):
            n += restore(db, k["subject_id"], at)
    return n


def gc_score(row, feedback):
    """S = U x e^(-lambda x dt) x R. See DESIGN.md for the terms."""
    u = row["confidence"] * (row["salience"] / 10.0)
    fb = feedback.get(row["id"], (0, 0))
    u *= min(3.0, 1.5 ** fb[0]) if fb[0] else 1.0
    u *= max(0.25, 0.5 ** fb[1]) if fb[1] else 1.0
    nowdt = datetime.datetime.now(datetime.timezone.utc)

    def days_since(col):
        try:
            return max(0.0, (nowdt - datetime.datetime.fromisoformat(
                row[col])).total_seconds() / 86400)
        except (ValueError, TypeError):
            return 0.0
    # Decay runs from when the entry was learned. Access only feeds the
    # bounded R term; letting a search reset decay would make retrieval
    # itself the survival signal (echo reinforcement, failure mode 2).
    age = days_since("learned_at")
    try:
        ra = (json.loads(row["metadata"] or "{}") or {}).get("restored_at")
        if ra:
            age = min(age, max(0.0, (nowdt - datetime.datetime.fromisoformat(
                ra)).total_seconds() / 86400))
    except (ValueError, TypeError, AttributeError):
        pass
    since_access = days_since("last_accessed_at")
    half = LOW_SALIENCE_HALF_LIFE if row["salience"] <= 3 else \
        HALF_LIFE.get(row["type"], 30)
    lam = math.log(2) / half
    r = 1.0 + 0.5 * math.exp(-since_access / 30.0)
    return u * math.exp(-lam * age) * r


def cmd_gc(args):
    db = connect(args.db)
    if args.restore:
        at = now_iso()
        restored = restore(db, args.restore, at)
        db.commit()
        log_md(args.db, {"op": "restore", "id": args.restore, "at": at},
               f"restore {args.restore}")
        print(f"restored {args.restore} (+{restored - 1} cascaded child(ren))")
        db.close()
        return 0
    if args.eviction_report:
        cutoff = (datetime.datetime.now(datetime.timezone.utc)
                  - datetime.timedelta(days=GC_QUARANTINE_DAYS)).isoformat()
        rows = db.execute(
            "SELECT id, type, salience, metadata FROM memory_item "
            "WHERE status='rejected' AND updated < ?", (cutoff,)).fetchall()
        print(f"{len(rows)} quarantined entr(ies) past {GC_QUARANTINE_DAYS} days "
              "(review manually; this tool never hard-deletes):")
        for r in rows:
            print(f"- {r['id']} type={r['type']} sal={r['salience']}")
        db.close()
        return 0
    feedback = {}
    for f in db.execute(
            "SELECT memory_id, rating, COUNT(*) c FROM memory_feedback "
            "GROUP BY memory_id, rating").fetchall():
        pos, neg = feedback.get(f["memory_id"], (0, 0))
        if f["rating"] == "+1":
            pos = f["c"]
        elif f["rating"] == "-1":
            neg = f["c"]
        feedback[f["memory_id"]] = (pos, neg)
    quarantined = []
    gc_at = now_iso()
    for row in live_rows(db):
        md = json.loads(row["metadata"]) if row["metadata"] else {}
        if is_exempt(row, md):
            continue  # exempt: high-importance rules and protected entries
        score = gc_score(row, feedback)
        if score < GC_NOISE_FLOOR:
            quarantined.append((row["id"], score))
            if args.apply:
                tombstone(db, row["id"], f"gc score {score:.4f} below floor",
                          at=gc_at)
    if args.apply:
        db.commit()
        for eid, score in quarantined:
            log_md(args.db, {"op": "quarantine", "id": eid, "at": gc_at,
                             "reason": f"gc score {score:.4f} below floor"},
                   f"quarantine {eid}")
        print(f"quarantined {len(quarantined)} entr(ies) (reversible)")
    else:
        print(f"dry run: {len(quarantined)} entr(ies) would quarantine")
    for eid, score in quarantined:
        print(f"- {eid} score={score:.4f}")
    db.close()
    return 0


def cmd_backfill(args):
    db = connect(args.db)
    rows = db.execute(
        "SELECT id, content FROM memory_item WHERE embedding IS NULL "
        "AND project != 'doc'").fetchall()
    if not rows:
        print("nothing to backfill")
        return 0
    coverage_notice([_row_unit(r) for r in db.execute(
        "SELECT * FROM memory_item WHERE embedding IS NULL AND project != 'doc'")],
        "backfill")
    vecs = embed_texts([(r["content"] or "")[:4000] for r in rows])
    if vecs is None:
        print("no embedder installed — pip install fastembed, then retry",
              file=sys.stderr)
        return 1
    for r, v in zip(rows, vecs):
        db.execute("UPDATE memory_item SET embedding=? WHERE id=?",
                   (json.dumps(v), r["id"]))
    db.commit()
    print(f"backfilled {len(rows)} vector(s)")
    db.close()
    return 0


def cmd_correlate(args):
    """Approximate cross-layer audit: every substantive line of the curated
    markdown is checked against the vector index. Lines with no neighbor
    above threshold are ORPHAN candidates — reported, never auto-deleted.
    The curated layer outranks the index: an orphan may mean the index is
    stale, not that the claim is wrong."""
    db = connect(args.db)
    try:
        lines = open(args.markdown, encoding="utf-8").read().splitlines()
    except OSError as e:
        print(f"cannot read {args.markdown}: {e}", file=sys.stderr)
        return 1
    claims = [ln.strip(" -#*\t") for ln in lines
              if len(ln.strip()) > 40 and not ln.strip().startswith("<!--")]
    ok = orphans = 0
    for claim in claims:
        hits = search_rows(db, claim, 1)
        vec_mode = bool(hits) and load_vec(hits[0][0]) is not None \
            and get_embedder() is not None
        floor = CORRELATE_COSINE_MIN if vec_mode else CORRELATE_KEYWORD_MIN
        if hits and hits[0][2] > floor:
            ok += 1
        else:
            orphans += 1
            print(f"ORPHAN?: {claim[:160]}")
    print(f"checked {len(claims)} claims: {ok} ok, {orphans} orphan candidates")
    db.close()
    return 0


def cmd_feedback(args):
    db = connect(args.db)
    if not db.execute("SELECT 1 FROM memory_item WHERE id=?",
                      (args.id,)).fetchone():
        print(f"no entry {args.id}", file=sys.stderr)
        return 1
    at = getattr(args, "force_at", None) or now_iso()
    db.execute("INSERT INTO memory_feedback (id, created, memory_id, rating, comment)"
               " VALUES (?, ?, ?, ?, ?)",
               (uuid.uuid4().hex[:24], at, args.id, args.rating, args.comment))
    db.commit()
    db.close()
    log_md(args.db, {"op": "feedback", "id": args.id, "rating": args.rating,
                     "comment": args.comment or "", "at": at},
           f"feedback {args.rating} on {args.id}")
    print(f"recorded {args.rating} on {args.id}")
    return 0


def cmd_promote(args):
    """Promote a note to fact ONLY on independent evidence.

    The evidence must be a different, live entry with user-said or
    tool-observed provenance, and it must not be derived from the note
    (directly or transitively). Repetition never promotes."""
    db = connect(args.db)
    note = db.execute("SELECT * FROM memory_item WHERE id=?", (args.id,)).fetchone()
    ev = db.execute("SELECT * FROM memory_item WHERE id=?",
                    (args.evidence,)).fetchone()

    def fail(msg):
        print(f"REFUSED: {msg}", file=sys.stderr)
        db.close()
        return 2
    if not note or not ev:
        return fail("note or evidence not found")
    if note["id"] == ev["id"]:
        return fail("an entry cannot be its own evidence")
    if note["type"] != "note":
        return fail(f"entry is already type={note['type']}")
    if ev["status"] == "rejected" or ev["superseded_by"]:
        return fail("evidence is not live")
    ev_md = json.loads(ev["metadata"] or "{}")
    if ev_md.get("provenance") not in ("user-said", "tool-observed"):
        return fail("evidence must be user-said or tool-observed")
    frontier, seen = [ev["id"]], set()
    while frontier:
        cur = frontier.pop()
        if cur in seen:
            continue
        seen.add(cur)
        for e in db.execute("SELECT object_id FROM memory_edge WHERE subject_id=?"
                            " AND predicate='derived_from'", (cur,)).fetchall():
            if e["object_id"] == note["id"]:
                return fail("evidence is derived from the note itself")
            frontier.append(e["object_id"])
    md = json.loads(note["metadata"] or "{}")
    md["promoted_by"] = ev["id"]
    md["promoted_at"] = getattr(args, "force_at", None) or now_iso()
    db.execute("UPDATE memory_item SET type='fact', confidence=?, metadata=?, "
               "updated=? WHERE id=?",
               (max(note["confidence"], ev["confidence"]), json.dumps(md),
                now_iso(), note["id"]))
    db.execute("INSERT INTO memory_edge (id, project, subject_id, predicate, "
               "object_id, source_id) VALUES (?, ?, ?, 'supported_by', ?, ?)",
               (uuid.uuid4().hex[:24], note["project"], note["id"], ev["id"],
                ev["id"]))
    db.commit()
    db.close()
    log_md(args.db, {"op": "promote", "id": args.id, "evidence": args.evidence,
                     "at": md["promoted_at"]},
           f"promote {args.id} on evidence {args.evidence}")
    print(f"promoted {args.id} to fact on evidence {args.evidence}")
    return 0


# ---------------------------------------------------------------- sleep
#
# The distill ("synthetic sleep"), run a slice per turn since v5:
#   1. collect  live raw turns (project != semantic) older than --min-age-hours
#   2. distill  each turn at/above SLEEP_MIN_SALIENCE into ONE semantic entry,
#               linked to the turn and its superseded predecessors by
#               `distilled_from` edges (not `derived_from`, so wiping a turn
#               never cascades into the entry built from it)
#   3. verify   the semantic entry exists and is live, then
#   4. wipe     the consumed turns (reversible tombstone, logged as op=wipe)
#   5. sweep    gc --apply, then dedup --apply
#
# Distillation is 1:1 (one live turn, plus whatever it already superseded,
# becomes one entry). That keeps corrections exact: a later correction aimed
# at a wiped turn is redirected to the entry that carries its fact.
#
# Provenance is computed by the kit, never by the distiller: the entry is a
# fact only if the live turn is user-said or tool-observed, else a note.
#
# Crash safety: every step is idempotent. If a run dies after writing the
# entry but before the wipe, the next run finds the existing entry (by its
# distilled_from edge) and only wipes. If the wipe happened but its log line
# did not, a reindex brings the turn back and the next run wipes it again.

# Tolerant on purpose: case, and whitespace anywhere inside the brackets.
_HEADER = re.compile(r"^\s*\[\s*turn\s+provenance\s*[=:]\s*[^\]]*\]\s*$",
                     re.IGNORECASE)


_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))


def _looks_like_header(line):
    # Match on a normalized copy (NFKC folds fullwidth brackets and the like,
    # zero-width characters are dropped); the stored text itself is untouched.
    return bool(_HEADER.match(unicodedata.normalize("NFKC", line).translate(_ZERO_WIDTH)))


def _body(content):
    """Strip every leading provenance-header line. The kit writes exactly one
    header itself; any header-shaped line in distilled text is forged or
    stale and must not reach search display."""
    lines = (content or "").split("\n")
    while lines and _looks_like_header(lines[0]):
        lines.pop(0)
    return "\n".join(lines).strip()


def _run_distiller(cmd, payload):
    """Optional external distiller: JSON on stdin, JSON {"text": ...} out.

    Anything it returns is text only. It cannot set provenance, type,
    confidence, or which turns get wiped."""
    import subprocess
    res = subprocess.run(cmd, shell=True, input=json.dumps(payload),
                         capture_output=True, text=True, timeout=300)
    if res.returncode != 0:
        raise RuntimeError(f"distiller exit {res.returncode}: {res.stderr[:200]}")
    out = json.loads(res.stdout)
    text = _body(out.get("text") or "")
    if len(text) < 10:
        raise RuntimeError("distiller returned empty text")
    return text


CONFLICT_SIM = float(os.environ.get("MEMORYKIT_CONFLICT_SIM", "0.85"))


def find_conflicts(db, text, vec):
    """Live semantic entries that say nearly the same thing with a different
    number or flipped negation. Flagged, never auto-resolved: deciding which
    is true needs evidence, not similarity. Costs no tokens."""
    out = []
    for r in db.execute("SELECT id, content, embedding FROM memory_item WHERE "
                        "project=? AND status != 'rejected' AND superseded_by "
                        "IS NULL", (SEMANTIC_PROJECT,)).fetchall():
        other = _body(r["content"])
        if vec and r["embedding"]:
            sim = cosine(vec, json.loads(r["embedding"]))
        else:
            sim = difflib.SequenceMatcher(None, text.lower(), other.lower()).ratio()
        if sim < CONFLICT_SIM:
            continue
        if value_change(text, other):
            out.append(r["id"])
    return out


def insert_semantic(db, db_path, eid, at, text, provenance, salience, turns,
                    supersession_key="", protected=False, source="", quote=None):
    if db.execute("SELECT 1 FROM memory_item WHERE id=?", (eid,)).fetchone():
        return  # idempotent: replay or a re-logged record
    mtype, confidence = PROVENANCE[provenance]
    md = {"provenance": provenance, "captured_at": at, "distilled": True,
          "distilled_from": turns, "salience_reason": "inherited"}
    if supersession_key:
        md["supersession_key"] = supersession_key
    if protected:
        md["protected"] = True
    if source:
        md["source"] = source
    if quote:
        md["quote"] = quote  # metadata only: never indexed as this speaker's words
    vecs = embed_texts([text[:4000]])
    conflicts = find_conflicts(db, text, vecs[0] if vecs else None)
    if conflicts:
        md["possible_conflict_with"] = conflicts
    db.execute(
        """INSERT INTO memory_item
           (id, created, updated, project, session_key, type, content,
            salience, confidence, metadata, embedding, status,
            valid_from, learned_at, last_accessed_at)
           VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, 'confirmed', ?, ?, ?)""",
        (eid, at, at, SEMANTIC_PROJECT, mtype,
         f"[turn provenance={provenance}]\n{text}", salience, confidence,
         json.dumps(md), json.dumps(vecs[0]) if vecs else None, at, at, at))
    for t in turns:
        db.execute(
            "INSERT INTO memory_edge (id, created, updated, project, subject_id,"
            " predicate, object_id, source_id) VALUES (?, ?, ?, ?, ?,"
            " 'distilled_from', ?, ?)",
            (uuid.uuid4().hex[:24], at, at, SEMANTIC_PROJECT, eid, t, eid))


def wipe_turns(db, parent, turns, at):
    """Tombstone consumed turns. Refuses unless the parent is live and every
    turn is linked to it by a distilled_from edge. Never cascades."""
    p = db.execute("SELECT status, superseded_by FROM memory_item WHERE id=?",
                   (parent,)).fetchone()
    if not p or p["status"] == "rejected" or p["superseded_by"]:
        raise RuntimeError(f"refusing wipe: parent {parent} is not live")
    linked = {r["object_id"] for r in db.execute(
        "SELECT object_id FROM memory_edge WHERE subject_id=? AND "
        "predicate='distilled_from'", (parent,)).fetchall()}
    missing = [t for t in turns if t not in linked]
    if missing:
        raise RuntimeError(f"refusing wipe: {missing} not distilled into {parent}")
    wiped = []
    for t in turns:
        r = db.execute("SELECT status, metadata FROM memory_item WHERE id=?",
                       (t,)).fetchone()
        if not r:
            continue
        md = json.loads(r["metadata"] or "{}")
        md["distilled_into"] = parent
        if r["status"] != "rejected":
            md["tombstoned_at"] = at
            md["tombstone_reason"] = f"distilled into {parent}"
            wiped.append(t)
        db.execute("UPDATE memory_item SET status='rejected', metadata=?, "
                   "updated=? WHERE id=?", (json.dumps(md), at, t))
    return wiped


def _predecessors(db, tid):
    out, frontier = [], [tid]
    while frontier:
        cur = frontier.pop()
        for r in db.execute("SELECT id FROM memory_item WHERE superseded_by=?",
                            (cur,)).fetchall():
            if r["id"] not in out:
                out.append(r["id"])
                frontier.append(r["id"])
    return out


def is_settled(db, t):
    """A raw turn is settled when its session closed, or when SETTLE_TURNS
    newer raw captures exist. Function, not clock."""
    ended = set(state_get(db, "ended_sessions", []))
    if t["session_key"] and t["session_key"] in ended:
        return True
    newer = db.execute(
        "SELECT COUNT(*) FROM memory_item WHERE project NOT IN (?, 'mirror', 'doc') AND learned_at > ?",
        (SEMANTIC_PROJECT, t["learned_at"])).fetchone()[0]
    return newer >= SETTLE_TURNS


# ---------------------------------------------------------------- v5: per-turn
#
# There is no end-of-day pass. Everything happens inside the two hooks an
# agent already calls every turn:
#
#   pre_turn(query)   start of turn: finish any half-done write left by a
#                     crash, then search and return hits within a token budget.
#   post_turn(turns)  end of turn: journal the turns (fsync), apply them
#                     idempotently, then run ONE bounded upkeep step.
#
# Upkeep is amortized: each post_turn distills at most a couple of settled
# turns, GC-scores a small window of rows from a rolling cursor, and
# dedup-checks a few more. Decay is never "run": gc_score computes it from
# timestamps at the moment a row is looked at. Every step is its own SQLite
# transaction and safe to repeat, so a kill at any point loses nothing and
# the next call (pre or post, any session, any day) picks up where it was.

SETTLE_HOURS = float(os.environ.get("MEMORYKIT_SETTLE_HOURS", "6"))
UPKEEP_DISTILL = int(os.environ.get("MEMORYKIT_UPKEEP_DISTILL", "2"))
# Backlog reconciler: when settled turns pile up past the health threshold
# (a skipped hook, an offline stretch, a batch of turns landing at once),
# upkeep takes a bigger slice per call, up to this cap, until it is back
# under the threshold. 0 turns the catch-up off.
UPKEEP_CATCHUP = int(os.environ.get("MEMORYKIT_UPKEEP_CATCHUP", "16"))
UPKEEP_GC_ROWS = int(os.environ.get("MEMORYKIT_UPKEEP_GC_ROWS", "25"))
UPKEEP_DEDUP_ROWS = int(os.environ.get("MEMORYKIT_UPKEEP_DEDUP_ROWS", "8"))
JOURNAL_COMPACT_BYTES = int(os.environ.get("MEMORYKIT_JOURNAL_COMPACT", "65536"))
# Test hook only: kill the process hard at a named point.
_CRASH_AT = os.environ.get("MEMORYKIT_TEST_CRASH_AT", "")


def _crash(point):
    if _CRASH_AT == point:
        os._exit(137)


_LOCKS = {}
# Threads: one RLock per DB, taken before the flock, so a second thread in the
# same process waits instead of walking through the flock this process holds.
# The re-entry depth is per thread, so only the holding thread re-enters.
_THREAD_LOCKS = {}
_THREAD_LOCKS_GUARD = threading.Lock()
_LOCK_DEPTH = threading.local()


@contextlib.contextmanager
def writer_lock(db_path, timeout=60.0):
    """One writer per database across processes (flock on <db>.lock) and
    across threads in one process (a per-DB RLock taken before the flock).
    The kernel drops the flock when the process dies, so a crash can never
    leave a stale lock behind. Re-entrant within a thread."""
    key = os.path.abspath(db_path)
    depth = getattr(_LOCK_DEPTH, "d", None)
    if depth is None:
        depth = _LOCK_DEPTH.d = {}
    if depth.get(key):
        depth[key] += 1
        try:
            yield
        finally:
            depth[key] -= 1
        return
    deadline = time.time() + timeout
    with _THREAD_LOCKS_GUARD:
        tlock = _THREAD_LOCKS.setdefault(key, threading.RLock())
    if not tlock.acquire(timeout=max(0.0, deadline - time.time())):
        raise TimeoutError(f"writer lock busy for {timeout}s: {key} (thread)")
    try:
        try:
            import fcntl
        except ImportError:  # non-POSIX: fall back to SQLite's own busy handling
            depth[key] = 1
            try:
                yield
            finally:
                depth.pop(key, None)
            return
        os.makedirs(os.path.dirname(key), exist_ok=True)
        fd = os.open(key + ".lock", os.O_CREAT | os.O_RDWR, 0o644)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() > deadline:
                    os.close(fd)
                    raise TimeoutError(f"writer lock busy for {timeout}s: {key}.lock")
                time.sleep(0.05)
        _LOCKS[key] = [fd, 1]
        depth[key] = 1
        try:
            yield
        finally:
            depth.pop(key, None)
            _LOCKS.pop(key, None)
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    finally:
        tlock.release()


def turn_id(t):
    """Deterministic id for a turn: retrying the same turn never duplicates."""
    import hashlib
    key = json.dumps([t.get("session", ""), t.get("turn", ""), t.get("speaker", ""),
                      t.get("source", ""), (t.get("text") or "").strip()],
                     ensure_ascii=False)
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:24]


def _journal_path(db_path):
    return db_path + ".journal.jsonl"


def _journal_append(db_path, objs):
    with open(_journal_path(db_path), "a", encoding="utf-8") as fh:
        for o in objs:
            fh.write(json.dumps(o, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _journal_read(db_path):
    """(pending records in order, set of done ids). A torn last line from a
    crash mid-write is skipped: its turn was never acknowledged."""
    path = _journal_path(db_path)
    recs, done = {}, set()
    if not os.path.exists(path):
        return [], done
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if "done" in o:
                done.add(o["done"])
            elif o.get("jid"):
                recs.setdefault(o["jid"], o)
    return [r for j, r in recs.items() if j not in done], done


def _log_from_row(db_path, eid):
    """Write the markdown-log record for a stored capture, rebuilt from the
    row itself, so a crash between commit and log is repaired exactly."""
    db = connect(db_path)
    r = db.execute("SELECT * FROM memory_item WHERE id=?", (eid,)).fetchone()
    db.close()
    if not r:
        return False
    md = json.loads(r["metadata"] or "{}")
    if r["project"] == DOC_PROJECT and isinstance(md.get("doc"), dict):
        log_md(db_path, _doc_record_from_row(r, md), _doc_display(md["doc"]))
        return True
    text = _body(r["content"])
    speaker = {"user-said": "user", "tool-observed": "tool"}.get(
        md.get("provenance"), "agent")
    log_md(db_path, {
        "op": "capture", "id": eid, "at": r["learned_at"], "speaker": speaker,
        "provenance": md.get("provenance", "agent-said"), "text": text,
        "salience": r["salience"], "salience_manual": md.get("salience_reason") == "manual",
        "project": r["project"], "session": r["session_key"] or "",
        "turn": md.get("turn") or "", "supersedes": md.get("supersedes", []),
        "supersession_key": md.get("supersession_key", ""),
        "parents": md.get("parent_ids", []), "protected": bool(md.get("protected")),
        "novelty": md.get("novelty", ""), "source": md.get("source", ""),
        "quote": md.get("quote", {}), "pinned": bool(_col(r, "pinned", 0)),
        **({"mirror": md["mirror"]} if md.get("mirror") else {})},
        f"[{md.get('provenance', 'agent-said')}] {text}")
    return True


def _apply_turn(db_path, rec):
    """Store one journaled turn (no log, no upkeep). Idempotent by jid."""
    ns = argparse.Namespace(
        db=db_path, speaker=rec.get("speaker", "agent"), text=rec.get("text", ""),
        session=rec.get("session", ""), turn=rec.get("turn", ""),
        provenance=rec.get("provenance") or None, salience=rec.get("salience"),
        supersedes=rec.get("supersedes", ""), supersession_key=rec.get("supersession_key", ""),
        parent_ids=rec.get("parent_ids", ""), check=False,
        project=rec.get("project", "turns"), protected=bool(rec.get("protected")),
        source=rec.get("source", ""), quote=rec.get("quote", ""),
        quote_source=rec.get("quote_source", ""), no_auto=True, no_log=True,
        force_id=rec["jid"], force_at=rec.get("at"))
    with contextlib.redirect_stdout(io.StringIO()):
        return cmd_capture(ns)


def replay_journal(db_path):
    """Finish every journaled turn that a killed call left unfinished:
    store it if the row is missing, log it, mark it done. Returns how many
    turns it completed. Safe to call any time, any number of times."""
    if not os.path.exists(_journal_path(db_path)):
        return 0
    with writer_lock(db_path):
        return _replay_locked(db_path)


def _replay_locked(db_path):
    pending, _ = _journal_read(db_path)
    n = 0
    stored = []
    for rec in pending:
        jid = rec["jid"]
        db = connect(db_path)
        have = db.execute("SELECT 1 FROM memory_item WHERE id=?", (jid,)).fetchone()
        db.close()
        if not have:
            try:
                rc = _apply_turn(db_path, rec)  # a too-short turn stores nothing
            except sqlite3.IntegrityError:
                rc = 0  # another process stored it first: same id, same turn
            if rc not in (0, None):
                _journal_append(db_path, [{"done": jid, "rc": rc}])
                continue  # refused (e.g. provenance firewall): never retried
        _crash("before_log")
        if _log_from_row(db_path, jid):  # no-op when nothing was stored
            stored.append(jid)
        _journal_append(db_path, [{"done": jid}])
        n += 1
    if stored:
        graph_link(db_path, stored)  # 6.5: idempotent, never raises
    _journal_compact(db_path)
    return n


def _journal_compact(db_path):
    """Drop finished records once the journal grows. Atomic rename."""
    path = _journal_path(db_path)
    try:
        if os.path.getsize(path) < JOURNAL_COMPACT_BYTES:
            return
    except OSError:
        return
    pending, _ = _journal_read(db_path)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for r in pending:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _feedback_map(db, ids):
    out = {}
    if not ids:
        return out
    q = ",".join("?" * len(ids))
    for f in db.execute(
            f"SELECT memory_id, rating, COUNT(*) c FROM memory_feedback "
            f"WHERE memory_id IN ({q}) GROUP BY memory_id, rating", ids).fetchall():
        pos, neg = out.get(f["memory_id"], (0, 0))
        if f["rating"] == "+1":
            pos = f["c"]
        elif f["rating"] == "-1":
            neg = f["c"]
        out[f["memory_id"]] = (pos, neg)
    return out


def _window(db, cursor_key, n):
    """Next n live rows after the cursor (by rowid), wrapping at the end."""
    cur = state_get(db, cursor_key, 0)
    rows = db.execute(
        "SELECT rowid AS rid, * FROM memory_item WHERE rowid > ? AND "
        "status != 'rejected' AND superseded_by IS NULL ORDER BY rowid LIMIT ?",
        (cur, n)).fetchall()
    nxt = rows[-1]["rid"] if len(rows) == n else 0  # short read: wrap
    return rows, nxt


def gc_step(db_path, n=None, collect=None):
    """Score the next n rows; quarantine (reversibly) those under the floor.
    collect (a list) receives the quarantined ids."""
    n = n or UPKEEP_GC_ROWS
    db = connect(db_path)
    rows, nxt = _window(db, "gc_cursor", n)
    fb = _feedback_map(db, [r["id"] for r in rows])
    at, out = now_iso(), []
    for r in rows:
        md = json.loads(r["metadata"] or "{}")
        if is_exempt(r, md):
            continue
        sc = gc_score(r, fb)
        if sc < GC_NOISE_FLOOR:
            tombstone(db, r["id"], f"gc score {sc:.4f} below floor", at=at)
            out.append((r["id"], sc))
    state_set(db, "gc_cursor", nxt)
    db.commit()
    db.close()
    for eid, sc in out:
        log_md(db_path, {"op": "quarantine", "id": eid, "at": at,
                         "reason": f"gc score {sc:.4f} below floor"},
               f"quarantine {eid}")
    if collect is not None:
        collect.extend(eid for eid, _ in out)
    return len(out)


def dedup_step(db_path, n=None, collect=None):
    """Check the next n rows against the whole live set; merge true dups
    through the same gates as `dedup` (cosine, text, identifier guard).
    collect (a list) receives [kept, dropped] id pairs."""
    n = n or UPKEEP_DEDUP_ROWS
    db = connect(db_path)
    probe, nxt = _window(db, "dedup_cursor", n)
    merged = []
    if probe:
        live = live_rows(db)
        at = now_iso()
        gone = set()
        for p in probe:
            if p["id"] in gone or _col(p, "project") == DOC_PROJECT:
                continue
            pv = load_vec(p)
            if pv:
                sims = _doc_sims(db, live, pv)
                cands = [live[i] for i in sorted(range(len(live)), key=lambda i: -sims[i])[:6]
                         if sims[i] >= DEDUP_COSINE]
            else:
                key = _norm_text(p["content"])
                cands = [r for r in live if not load_vec(r) and _norm_text(r["content"]) == key]
            for c in cands:
                if c["id"] == p["id"] or c["id"] in gone or c["type"] != p["type"]:
                    continue
                if pv:
                    txt = difflib.SequenceMatcher(None, (p["content"] or "")[:4000],
                                                  (c["content"] or "")[:4000]).ratio()
                    if txt < DEDUP_TEXT or identifier_only_diff(p["content"] or "",
                                                                c["content"] or ""):
                        continue
                keep, drop = sorted([p, c], key=dedup_rank)
                if is_keeper(drop):
                    continue  # v6: both pinned/mirrored; neither is retired
                db.execute("UPDATE memory_item SET superseded_by=? WHERE id=?",
                           (keep["id"], drop["id"]))
                tombstone(db, drop["id"], f"dedup merged into {keep['id']}", at=at)
                gone.add(drop["id"])
                merged.append((keep["id"], drop["id"]))
                if drop["id"] == p["id"]:
                    break
    state_set(db, "dedup_cursor", nxt)
    db.commit()
    db.close()
    for keep, drop in merged:
        log_md(db_path, {"op": "supersede", "old": drop, "new": keep,
                         "reason": "dedup", "at": now_iso()}, f"dedup {drop} -> {keep}")
    if collect is not None:
        collect.extend([k, d] for k, d in merged)
    return len(merged)


UPKEEP_COUNTS = ("distilled", "wiped", "quarantined", "merged")
_UPKEEP_IDS_MAX = 200  # ids kept per kind in state; the log record has them all


def upkeep_step(db_path, distill=None, trigger=None):
    """One bounded slice of maintenance. Never raises, never needs a lock
    held across calls, and costs the same whether the last call was a
    minute or a month ago.

    Returns {distilled, wiped, quarantined, merged, ids: {distilled: [new
    entry ids], wiped: [raw turn ids], quarantined: [ids], merged: [[kept,
    dropped], ...]}}, or {} when another writer held the lock.

    6.1: trigger ("capture" or "post-turn") marks a slice that ran inside
    another call. It is recorded as upkeep_inline_last (shown by `upkeep`
    and `health`), and when it changed anything it is logged as an
    upkeep_inline record naming every id and reported in one stderr line,
    so a later `upkeep` that says 0 can be explained (Miso's week report)."""
    try:
        with writer_lock(db_path, timeout=5.0):
            return _upkeep_locked(db_path, distill, trigger)
    except TimeoutError:
        return {}  # another process is writing; the next turn does this slice


def _upkeep_locked(db_path, distill=None, trigger=None):
    res = {}
    col = {"distilled": [], "reused": [], "wiped": []}
    qids, mids = [], []
    for name, fn in (
            ("distilled", lambda: _distill_step(db_path, distill, collect=col)),
            ("quarantined", lambda: gc_step(db_path, collect=qids)),
            ("merged", lambda: dedup_step(db_path, collect=mids))):
        try:
            res[name] = fn()
        except Exception as e:  # one failing slice must not stop the turn
            res[name] = 0
            print(f"upkeep {name} skipped: {e}", file=sys.stderr)
    res = {"distilled": res.get("distilled", 0), "wiped": len(col["wiped"]),
           "quarantined": res.get("quarantined", 0), "merged": res.get("merged", 0)}
    ids = {"distilled": col["distilled"], "wiped": col["wiped"],
           "quarantined": qids, "merged": mids}
    if col["reused"]:
        ids["reused"] = col["reused"]
    at = now_iso()
    kept = {k: v[:_UPKEEP_IDS_MAX] for k, v in ids.items()}
    try:
        db = connect(db_path)
        state_set(db, "upkeep_last", {"at": at, **res, "ids": kept,
                                      **({"trigger": trigger} if trigger else {})})
        if trigger:
            state_set(db, "upkeep_inline_last", {"at": at, "trigger": trigger, **res,
                                                 "ids": kept})
        db.commit()
        db.close()
    except sqlite3.Error:
        pass
    res["ids"] = ids
    if trigger and any(res[k] for k in UPKEEP_COUNTS):
        log_md(db_path, {"op": "upkeep_inline", "at": at, "trigger": trigger,
                         **{k: res[k] for k in UPKEEP_COUNTS}, "ids": ids},
               f"upkeep inside {trigger}: " + _upkeep_summary(res))
        print(f"memorykit: upkeep inside {trigger}: {_upkeep_summary(res)}",
              file=sys.stderr)
    if VERBOSE and any(res[k] for k in UPKEEP_COUNTS):
        print("upkeep: " + " ".join(f"{k}={res[k]}" for k in UPKEEP_COUNTS if res[k]))
    return res


def _upkeep_summary(res):
    """distilled 1 [id] wiped 2 [id id] ... with ids, short form."""
    ids = res.get("ids") or {}
    parts = []
    for k in UPKEEP_COUNTS:
        v = ids.get(k) or []
        flat = [short(p[1]) + "->" + short(p[0]) if isinstance(p, (list, tuple)) else short(p)
                for p in v]
        parts.append(f"{k} {res.get(k, 0)}" + (f" [{' '.join(flat)}]" if flat else ""))
    return ", ".join(parts)


def _settled_estimate(db_path):
    """Cheap SQL count of settled raw turns that sleep would look at:
    live, above the salience floor, older than the working window or the
    settle age. An upper bound on the health backlog (it does not
    subtract reuse), good enough to size a slice."""
    db = connect(db_path)
    try:
        stamps = [r[0] for r in db.execute(
            "SELECT learned_at FROM memory_item WHERE project NOT IN (?, 'mirror', 'doc') "
            "ORDER BY learned_at DESC LIMIT ?",
            (SEMANTIC_PROJECT, SETTLE_TURNS)).fetchall()]
        if len(stamps) < SETTLE_TURNS:
            return 0
        aged = (datetime.datetime.now(datetime.timezone.utc)
                - datetime.timedelta(hours=SETTLE_HOURS)).isoformat()
        floor = stamps[-1]
        return db.execute(
            "SELECT COUNT(*) FROM memory_item WHERE project NOT IN (?, 'mirror', 'doc') AND "
            "status != 'rejected' AND superseded_by IS NULL AND salience >= ? "
            "AND (learned_at < ? OR learned_at < ?)",
            (SEMANTIC_PROJECT, SLEEP_MIN_SALIENCE, floor, aged)).fetchone()[0]
    finally:
        db.close()


def _catchup_limit(db_path):
    """Slice size for this upkeep call: the normal UPKEEP_DISTILL, or, when
    the backlog is past the health threshold, enough to work it down, capped
    at UPKEEP_CATCHUP. Returns (limit, estimate)."""
    base = UPKEEP_DISTILL
    if UPKEEP_CATCHUP <= base:
        return base, None
    est = _settled_estimate(db_path)
    over = est - SETTLE_TURNS * 4
    if over <= 0:
        return base, est
    return min(UPKEEP_CATCHUP, max(base, over + base)), est


def _distill_step(db_path, limit=None, collect=None):
    est = None
    if collect is None:
        collect = {}
    if not limit:
        limit, est = _catchup_limit(db_path)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cmd_sleep(argparse.Namespace(
            db=db_path, apply=True, min_age_hours=0.0,
            min_salience=SLEEP_MIN_SALIENCE, distiller=AUTO_DISTILLER,
            no_sweep=True, settled_only=True, quiet_lock=True,
            limit=limit or UPKEEP_DISTILL, collect=collect))
    m = re.search(r"distilled (\d+)", out.getvalue())
    n = int(m.group(1)) if m else 0
    if limit > UPKEEP_DISTILL and n:
        # Catch-up ran: say so in the log, which replay ignores, and on stderr.
        log_md(db_path, {"op": "reconcile", "at": now_iso(),
                         "what": "settled_backlog", "estimate": est,
                         "slice": limit, "distilled": n,
                         "ids": list(collect.get("distilled", [])),
                         "wiped_ids": list(collect.get("wiped", []))},
               f"reconcile: backlog about {est}, distilled {n} (slice {limit})")
        print(f"memorykit: backlog catch-up distilled {n} "
              f"(backlog about {est}, slice {limit})", file=sys.stderr)
    return n


# ------------------------------------------------- v5: the two-hook contract

def pre_turn(db_path, query, budget=250, prefer_source="", limit=6,
             chars=220, repair=False, tail=True, pins=False, attach=True,
             stable_attach=False):
    """Start of turn. Repairs any interrupted write, checks the previous
    turn's tail (5.0.6; tail=False for extra recall calls inside one turn),
    then returns the hits
    for `query` as terse lines within ~`budget` tokens. With prefer_source,
    up to two slots (and ~40% of the budget) go to that speaker first.

    v6: then mirrors every watched file and rewrites the managed block in
    every attached file (attach=False skips both, for extra recall calls
    inside one turn). pins=True puts every pinned entry ahead of the hits."""
    if not os.path.exists(db_path):
        init_db_quiet(db_path)
    replay_journal(db_path)
    _maybe_repair(db_path, force=repair)
    if tail:
        tail_check(db_path)  # the previous turn's tail: record, never repair
    if attach:
        v6_turn(db_path, "", render=False)  # mirror first: recall sees fresh lines
    out = ""
    if (query or "").strip():
        with writer_lock(db_path):  # search bumps access stats: one writer at a time
            out = _pre_turn_search(db_path, query, budget, prefer_source, limit, chars)
    if attach:
        with writer_lock(db_path):
            db = connect(db_path)
            att = state_get(db, "v6_attach", {}) or {}
            db.close()
            for p, cfg in att.items():
                try:
                    _render_one(db_path, p, cfg, query or "",
                                stable=True if stable_attach else None)
                except Exception as e:  # never cost the turn its recall
                    print(f"memorykit: attach {p} skipped: {e}", file=sys.stderr)
    if pins:
        pl = pinned_lines(db_path)
        out = "\n".join(pl + ([out] if out else []))
    return out


REPAIR_EVERY = int(os.environ.get("MEMORYKIT_REPAIR_EVERY", "0"))


def _drift(db_path):
    recs = _read_log_records(md_dir_for(db_path))
    db = connect(db_path)
    db_ids = {r[0] for r in db.execute("SELECT id FROM memory_item")}
    db.close()
    log_ids = _log_capture_ids(recs)
    log_only = {r["id"] for r, _, _ in recs
                if r.get("op") in ("capture", "doc_version")} - db_ids
    return sorted(log_only), sorted(db_ids - log_ids)


def _maybe_repair(db_path, force=False, trigger="pre-turn"):
    """Drift repair inside the turn, only when asked: every
    MEMORYKIT_REPAIR_EVERY turns (0 = never, the default) or with force.
    A full pass reads the whole log, so a large store should not pay for it
    every turn. When it repairs anything it says so on stderr and logs a
    repair_run record naming every id it touched. Never raises."""
    try:
        if not force:
            if REPAIR_EVERY <= 0:
                return None
            db = connect(db_path)
            n = int(state_get(db, "repair_turns", 0) or 0) + 1
            due = n >= REPAIR_EVERY
            state_set(db, "repair_turns", 0 if due else n)
            db.commit()
            db.close()
            if not due:
                return None
        log_only, db_only = _drift(db_path)
        if not log_only and not db_only:
            return {"restored": [], "logged": []}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cmd_repair(argparse.Namespace(db=db_path, md_dir="", apply=True,
                                          drift=True, dedupe_log=False))
        restored = re.findall(r"^\s+restored (\S+)", out.getvalue(), re.M)
        logged = re.findall(r"^\s+logged\s+(\S+)", out.getvalue(), re.M)
        bak = re.search(r"^backup: (.+)$", out.getvalue(), re.M)
        log_md(db_path, {"op": "repair_run", "at": now_iso(), "trigger": trigger,
                         "restored": restored, "logged": logged,
                         "backup": bak.group(1) if bak else ""},
               f"{trigger} repair: restored {len(restored)}, logged {len(logged)}")
        print(f"memorykit: {trigger} repair restored {len(restored)}, logged "
              f"{len(logged)}: " + " ".join(restored + logged), file=sys.stderr)
        return {"restored": restored, "logged": logged}
    except Exception as e:  # a repair problem must not cost the turn its recall
        print(f"memorykit: pre-turn repair skipped: {e}", file=sys.stderr)
        return None


# ------------------------------------------------- 5.0.6: the next-turn tail
#
# No daily rechecks: every check rides the next turn. post-turn leaves a small
# receipt (the ids it stored and where their log lines went); the next
# pre-turn checks the last TAIL_DEPTH receipts: are those rows still in the
# DB, are their lines still in the markdown log, did a turn start and never
# finish, did the expected interval pass. Cost is O(rows of the last turns).
# It only records. It never repairs, deletes, or re-writes a row; a finding is
# logged once (tail_miss / tail_drift), kept in state until `tail --ack`, and
# shown by `health` as a note (not a failure).

TAIL_CHECK = os.environ.get("MEMORYKIT_TAIL_CHECK", "1") != "0"
TAIL_DEPTH = int(os.environ.get("MEMORYKIT_TAIL_DEPTH", "2"))
EXPECTED_INTERVAL = float(os.environ.get("MEMORYKIT_EXPECTED_INTERVAL", "0") or 0)
_TAIL_SEEN_MAX = 300
_TAIL_UNACKED_MAX = 100
_LOG_POS = {}  # id -> (file, byte offset) of the log line this process wrote


def _tail_set_baseline(db, force=False):
    """The receipt a fresh or upgraded store starts from: its newest row.
    Kept only when there is no tail state yet (unless force)."""
    if not force and state_get(db, "tail_posts", None) is not None:
        return False
    r = db.execute("SELECT id, learned_at FROM memory_item "
                   "ORDER BY rowid DESC LIMIT 1").fetchone()
    entry = {"kind": "init", "at": now_iso(), "ids": [], "log": {}}
    if r:
        entry["ids"] = [r[0]]
        # Check its log line next turn only if it is there now: older drift
        # is health's to report, not the tail's.
        f = f"{(r[1] or '')[:10]}.md"
        if _log_find(db_path_of(db), r[0], f, None):
            entry["log"] = {r[0]: [f, None]}
    state_set(db, "tail_posts", [entry])
    return True


def db_path_of(db):
    for _seq, name, path in db.execute("PRAGMA database_list"):
        if name == "main":
            return path
    return ""


def _log_find(db_path, eid, fname, off):
    """Is the capture/distill line for eid in log file fname? Tries the byte
    offset it was written at first (O(1)); falls back to that one file."""
    path = os.path.join(md_dir_for(db_path), fname)
    if not os.path.exists(path):
        return False

    def ok(line):
        m = MK_RE.search(line)
        if not m:
            return False
        try:
            rec = json.loads(m.group(1))
        except ValueError:
            return False
        return rec.get("id") == eid and rec.get("op") in ROW_OPS

    if off is not None:
        try:
            with open(path, "rb") as fh:
                fh.seek(off)
                if ok(fh.readline().decode("utf-8", "replace")):
                    return True
        except OSError:
            return False
    needle = f'"id": "{eid}"'
    with open(path, encoding="utf-8", errors="replace") as fh:
        return any(needle in ln and ok(ln) for ln in fh)


def _tail_record_post(db_path, ids):
    """End of post-turn: a receipt of the rows this turn left in the DB."""
    if not TAIL_CHECK:
        return
    try:
        # Read-modify-write of tail_posts under the writer lock, so two
        # concurrent post-turns can't drop each other's receipt. The lock is
        # re-entrant, so a caller that already holds it just reuses it.
        with writer_lock(db_path):
            _tail_record_post_locked(db_path, ids)
    except Exception as e:  # the receipt must never cost the turn its store
        print(f"memorykit: tail receipt skipped: {e}", file=sys.stderr)


def _tail_record_post_locked(db_path, ids):
    db = connect(db_path)
    try:
        have = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            q = ",".join("?" * len(chunk))
            for r in db.execute(f"SELECT id, learned_at FROM memory_item "
                                f"WHERE id IN ({q})", chunk):
                have[r[0]] = r[1]
        kept = [i for i in dict.fromkeys(ids) if i in have]
        log = {}
        for i in kept:
            f, off = _LOG_POS.get(i, (f"{(have[i] or '')[:10]}.md", None))
            log[i] = [f, off]
        posts = state_get(db, "tail_posts", []) or []
        posts.append({"kind": "post", "at": now_iso(), "ids": kept, "log": log})
        state_set(db, "tail_posts", posts[-max(1, TAIL_DEPTH):])
        db.commit()
    finally:
        db.close()


def tail_check(db_path, now=None):
    """Start of pre-turn: check the previous turn(s). Returns the list of new
    findings (already logged and kept in state). Never raises."""
    if not TAIL_CHECK:
        return []
    try:
        with writer_lock(db_path, timeout=5.0):
            return _tail_check_locked(db_path, now or now_iso())
    except TimeoutError:
        return []  # another writer is busy; the next turn checks
    except Exception as e:
        print(f"memorykit: tail check skipped: {e}", file=sys.stderr)
        return []


def _tail_check_locked(db_path, at):
    db = connect(db_path)
    try:
        posts = state_get(db, "tail_posts", None)
        last_pre = state_get(db, "tail_last_pre", None)
        seen = state_get(db, "tail_seen", []) or []
        seen_set = set(seen)
        if posts is None:  # a store from before 5.0.6: start the tail here
            _tail_set_baseline(db, force=True)
            state_set(db, "tail_last_pre", {"at": at})
            db.commit()
            return []
        new = []

        def add(key, finding):
            if key in seen_set:
                return
            seen_set.add(key)
            seen.append(key)
            new.append(finding)

        # 1. Did the last turns' writes land, and are they still there?
        want = [i for p in posts for i in p.get("ids", [])]
        have = set()
        for i in range(0, len(want), 500):
            chunk = want[i:i + 500]
            q = ",".join("?" * len(chunk))
            have |= {r[0] for r in db.execute(
                f"SELECT id FROM memory_item WHERE id IN ({q})", chunk)}
        for p in posts:
            for eid in p.get("ids", []):
                if eid not in have:
                    add(f"row:{p['at']}:{eid}", {"kind": "tail_miss", "what": "row",
                                                 "id": eid, "turn_at": p["at"]})
                    continue
                loc = (p.get("log") or {}).get(eid)
                if loc and not _log_find(db_path, eid, loc[0], loc[1]):
                    add(f"log:{p['at']}:{eid}", {"kind": "tail_miss", "what": "log_line",
                                                 "id": eid, "turn_at": p["at"],
                                                 "file": loc[0]})
        # 2. Gaps: a turn that started and never finished; a long silence.
        last_post_at = posts[-1]["at"] if posts else ""
        last_post_ids = list(posts[-1].get("ids", [])) if posts else []
        if last_pre and last_pre.get("at", "") > last_post_at:
            # 6.1: ids, not counts. The rows written since the last receipt are
            # what the unfinished turn may have left; name them.
            since = [r[0] for r in db.execute(
                "SELECT id FROM memory_item WHERE learned_at > ? AND project != 'doc' "
                "ORDER BY rowid LIMIT 100", (last_post_at or "",))]
            add(f"unfinished:{last_post_at}",
                {"kind": "tail_drift", "what": "unfinished_turn",
                 "pre_at": last_pre["at"], "last_post_at": last_post_at,
                 "ids": since, "last_post_ids": last_post_ids})
        if EXPECTED_INTERVAL > 0:
            ref = (last_pre or {}).get("at") or last_post_at
            if ref:
                try:
                    gap = (datetime.datetime.fromisoformat(at)
                           - datetime.datetime.fromisoformat(ref)).total_seconds()
                except ValueError:
                    gap = 0
                if gap > EXPECTED_INTERVAL:
                    add(f"gap:{ref}", {"kind": "tail_drift", "what": "gap",
                                       "since": ref, "gap_s": int(gap),
                                       "expected_s": int(EXPECTED_INTERVAL),
                                       "ids": [], "last_post_ids": last_post_ids})
        for f in new:
            f["at"] = at
        if new:
            unacked = state_get(db, "tail_unacked", []) or []
            unacked.extend(new)
            state_set(db, "tail_unacked", unacked[-_TAIL_UNACKED_MAX:])
        state_set(db, "tail_seen", seen[-_TAIL_SEEN_MAX:])
        state_set(db, "tail_last_pre", {"at": at})
        state_set(db, "tail_last", {"at": at, "checked_turns": len(posts),
                                    "checked_rows": len(want), "new": len(new),
                                    "checked_ids": want[-100:],
                                    "new_ids": _finding_ids(new)})
        db.commit()
    finally:
        db.close()
    miss = [f for f in new if f["kind"] == "tail_miss"]
    drift = [f for f in new if f["kind"] == "tail_drift"]
    if miss:
        rows = [f["id"] for f in miss if f["what"] == "row"]
        lines = [f["id"] for f in miss if f["what"] == "log_line"]
        log_md(db_path, {"op": "tail_miss", "at": at, "rows_missing": rows,
                         "log_lines_missing": lines, "findings": miss},
               f"tail check: {len(rows)} row(s) and {len(lines)} log line(s) from the "
               f"last turn are missing: " + " ".join(short(i) for i in rows + lines))
    if drift:
        what = ", ".join(sorted({f["what"] for f in drift}))
        dids = _finding_ids(drift)
        log_md(db_path, {"op": "tail_drift", "at": at, "ids": dids, "findings": drift},
               f"tail check: {what}" + (": " + " ".join(short(i) for i in dids)
                                        if dids else ""))
    if new:
        print("memorykit: tail check recorded " + ", ".join(
            f"{f['what']}" + (f" {short(f['id'])}" if f.get("id") else "")
            + (" ids=" + ",".join(short(i) for i in f["ids"]) if f.get("ids") else "")
            for f in new) + " (nothing repaired; `tail --ack` after a look)",
            file=sys.stderr)
    return new


def _finding_ids(findings):
    """Every row id a list of tail findings names, in order, once."""
    out = []
    for f in findings:
        for i in ([f["id"]] if f.get("id") else []) + list(f.get("ids") or []):
            if i not in out:
                out.append(i)
    return out


def cmd_tail(args):
    """Show the tail check's state and unacknowledged findings; --ack clears
    them (logged as a tail_ack record)."""
    db = connect(args.db)
    unacked = state_get(db, "tail_unacked", []) or []
    out = {"enabled": TAIL_CHECK, "last": state_get(db, "tail_last", {}),
           "turns_watched": [{"kind": p.get("kind"), "at": p.get("at"),
                              "rows": len(p.get("ids", [])), "ids": p.get("ids", [])}
                             for p in state_get(db, "tail_posts", []) or []],
           "unacked": unacked}
    if args.ack and unacked:
        state_set(db, "tail_unacked", [])
        db.commit()
        log_md(args.db, {"op": "tail_ack", "at": now_iso(), "count": len(unacked),
                         "ids": _finding_ids(unacked)},
               f"tail check: acknowledged {len(unacked)} finding(s)")
        out["acked"] = unacked   # what this call just cleared
        out["unacked"] = []
    db.close()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _pre_turn_search(db_path, query, budget, prefer_source, limit, chars):
    db = connect(db_path)
    lines, ids = [], []
    cons = []
    if prefer_source:
        # 6.6.1: constraints lead even ahead of the preferred speaker's slots,
        # so a constraint from that speaker is still shown first and tagged
        lines, ids = search_lines(db, query, max(0, min(limit, CONSTRAINT_MAX)), chars,
                                  budget, "", only_constraints=True)
        cons = list(_LAST_RECALL.get("constraints", []))
        l1, i1 = search_lines(db, query, min(2, max(0, limit - len(lines))), chars,
                              budget * 2 // 5, prefer_source, skip_ids=tuple(ids))
        lines, ids = lines + l1, ids + i1
    used = sum(len(x) // 4 + 1 for x in lines)
    l2, i2 = search_lines(db, query, max(0, limit - len(lines)), chars,
                          max(1, budget - used), "", skip_ids=tuple(ids))
    db.close()
    if cons:
        _LAST_RECALL["constraints"] = cons + [c for c in _LAST_RECALL.get("constraints", [])
                                              if c not in cons]
    _qlog(db_path, "pre-turn", query, list(ids) + list(i2))  # 6.6
    return "\n".join(lines + l2)


def post_turn(db_path, turns, upkeep=True):
    """End of turn. `turns` is a list of dicts: speaker (user|agent|tool),
    text, and optionally session, turn, source, provenance, salience,
    supersedes, supersession_key, parent_ids, protected, quote, id.
    Journals first (fsync), applies idempotently, then one upkeep step.
    Returns the stored ids (retries of the same turn return the same id)."""
    if not os.path.exists(db_path):
        init_db_quiet(db_path)
    replay_journal(db_path)  # finish anything a previous kill left
    recs, ids = [], []
    for t in turns:
        if (t.get("text") or "").strip() == "":
            continue
        jid = t.get("id") or turn_id(t)
        rec = {k: v for k, v in t.items() if k != "id"}
        rec.update({"jid": jid, "at": t.get("at") or now_iso()})
        recs.append(rec)
        ids.append(jid)
    if recs:
        _journal_append(db_path, recs)
    _crash("after_journal")
    replay_journal(db_path)
    upk = None
    if upkeep and AUTO:
        upk = upkeep_step(db_path, trigger="post-turn")
    _tail_record_post(db_path, ids)
    return TurnIds(ids, upk)


class TurnIds(list):
    """post_turn's return: the stored ids (still a plain list to old callers),
    plus .upkeep, the bounded upkeep slice this call ran (None when it ran
    none): {distilled, wiped, quarantined, merged, ids}."""

    def __init__(self, ids, upkeep=None):
        super().__init__(ids)
        self.upkeep = upkeep


def capture(db_path, text, speaker="agent", provenance=None, session="", source="",
            salience=None, **kw):
    """Python form of `capture`. Returns {"id", "salience", "upkeep"} (upkeep:
    the slice this capture ran, or None), or raises ValueError when the turn
    is refused (provenance firewall) or too short to index."""
    if not os.path.exists(db_path):
        init_db_quiet(db_path)
    ns = argparse.Namespace(
        db=db_path, speaker=speaker, text=text, session=session, turn=kw.get("turn", ""),
        provenance=provenance, salience=salience, supersedes=kw.get("supersedes", ""),
        supersession_key=kw.get("supersession_key", ""), parent_ids=kw.get("parent_ids", ""),
        check=False, project=kw.get("project", "turns"), protected=bool(kw.get("protected")),
        source=source, quote=kw.get("quote", ""), quote_source=kw.get("quote_source", ""),
        no_auto=bool(kw.get("no_auto")), json=False)
    err = io.StringIO()
    with writer_lock(db_path), contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(err):
        rc = cmd_capture(ns)
    sys.stderr.write(err.getvalue())
    res = getattr(ns, "_result", None)
    if rc != 0 or res is None:
        raise ValueError(err.getvalue().strip() or f"capture refused (rc {rc})")
    return res


def init_db_quiet(db_path):
    with contextlib.redirect_stdout(io.StringIO()):
        init_db(db_path)


def cmd_pre_turn(args):
    out = pre_turn(args.db, args.query, args.budget, args.prefer_source,
                   args.limit, args.chars, repair=args.repair,
                   tail=not getattr(args, "no_tail", False),
                   pins=getattr(args, "pins", False),
                   attach=not getattr(args, "no_attach", False))
    print(out or ("(no matches)" if args.query.strip() else ""))
    return 0


def cmd_post_turn(args):
    turns = []
    if args.jsonl:
        for line in sys.stdin:
            line = line.strip()
            if line:
                turns.append(json.loads(line))
    elif args.text:
        t = {"speaker": args.speaker, "text": args.text}
        for k in ("session", "turn", "source", "provenance", "salience",
                  "supersedes", "supersession_key", "parent_ids", "quote"):
            v = getattr(args, k, None)
            if v not in (None, ""):
                t[k] = v
        if args.protected:
            t["protected"] = True
        turns.append(t)
    for t in turns:
        if t.get("speaker") == "agent" and t.get("provenance") not in (
                None, "", "agent-said", "agent-inferred"):
            print(f"REFUSED: speaker=agent cannot claim provenance={t['provenance']}",
                  file=sys.stderr)
            return 2
    ids = post_turn(args.db, turns, upkeep=not args.no_upkeep)
    if getattr(args, "json", False):
        print(json.dumps({"stored": len(ids), "ids": list(ids), "upkeep": ids.upkeep},
                         ensure_ascii=False))
    else:
        print(f"stored {len(ids)}" + (f" last={short(ids[-1])}" if ids else ""))
    return 0


def cmd_upkeep(args):
    replay_journal(args.db)
    if not getattr(args, "no_repair", False):
        r = _maybe_repair(args.db, force=True, trigger="upkeep")
        if r and (r["restored"] or r["logged"]):
            print(f"repair: restored {len(r['restored'])}, logged {len(r['logged'])} "
                  "(named in a repair_run log record)")
    tot, ids = {}, {}
    for _ in range(max(1, args.steps)):
        for k, v in upkeep_step(args.db).items():
            if k == "ids":
                for kk, vv in v.items():
                    ids.setdefault(kk, []).extend(vv)
            else:
                tot[k] = tot.get(k, 0) + v
    tot["ids"] = ids
    # 6.1: what the last slice inside a capture/post-turn did. A 0 here after
    # rows were just distilled means that slice already did the work.
    db = connect(args.db)
    tot["last_inline"] = state_get(db, "upkeep_inline_last", None)
    db.close()
    print(json.dumps(tot, ensure_ascii=False))
    return 0


def cmd_upgrade(args):
    """Migrate an existing install in place: back up, add what v5 and v6
    need (v6: pinned, source_present, memory_mirror), switch to WAL, finish
    any journal. Idempotent; data never moves; additive only."""
    path = args.db
    if not os.path.exists(path):
        init_db_quiet(path)
        db = connect(path)
        state_set(db, "schema_version", SCHEMA_VERSION)
        db.commit()
        db.close()
        print(f"upgrade: no database at {path}; created a fresh v{SCHEMA_VERSION} one")
        return 0
    src = sqlite3.connect(path)
    try:
        before = state_get(src, "schema_version", None)
    except sqlite3.Error:
        before = None
    key = os.path.abspath(path)
    if key in _V6_BACKED_UP:
        # This process's first connect already migrated, backup first.
        if _V6_BACKED_UP[key]:
            print(f"backup: {_V6_BACKED_UP[key]}")
    elif not args.no_backup and before != SCHEMA_VERSION:
        # Named for the first schema the store lacks, by 5.x's own marker:
        # no schema_version 5 yet -> pre-v5 (as 5.x named it), else pre-v6.
        tag = "v5" if before not in (5, SCHEMA_VERSION) else f"v{SCHEMA_VERSION}"
        bak = f"{path}.pre-{tag}-{datetime.datetime.now():%Y%m%d-%H%M%S}.bak"
        dst = sqlite3.connect(bak)
        src.backup(dst)
        dst.close()
        _V6_BACKED_UP[key] = bak
        print(f"backup: {bak}")
    elif args.no_backup:
        _V6_BACKED_UP[key] = ""
    src.close()
    db = connect(path)
    db.executescript(SCHEMA)
    migrate(db)
    mode = db.execute("PRAGMA journal_mode").fetchone()[0]
    state_set(db, "schema_version", SCHEMA_VERSION)
    if TAIL_CHECK and _tail_set_baseline(db):
        print("tail check: baseline set at the newest row")
    if before != SCHEMA_VERSION:
        state_set(db, "upgraded", {"from": before or "4.x", "to": SCHEMA_VERSION,
                                   "at": now_iso()})
    n = db.execute("SELECT COUNT(*) FROM memory_item").fetchone()[0]
    db.commit()
    ok = db.execute("PRAGMA integrity_check").fetchone()[0]
    db.close()
    lock = path + ".sleep.lock"
    if lock_status(lock)[0] == "stale":
        os.remove(lock)
        print("removed stale sleep lock")
    done = replay_journal(path)
    print(f"upgrade: {path} rows={n} journal_mode={mode} integrity={ok} "
          f"replayed={done} schema={SCHEMA_VERSION}")
    return 0 if ok == "ok" else 1


def cmd_bench(args):
    """Read-only retrieval check on your own corpus. --queries is a JSON
    list of [query, needle] pairs; a hit is any of the top k whose text
    contains the needle. Tune thresholds on your data, not on ours."""
    pairs = json.load(open(args.queries, encoding="utf-8"))
    db = connect(args.db)
    ranks = []
    for q, needle in pairs:
        hits = search_rows(db, q, args.k)
        ix = [i for i, (r, _, _) in enumerate(hits) if needle in (r["content"] or "")]
        ranks.append(ix[0] + 1 if ix else None)
        if ix == [] and args.show_misses:
            print(f"miss: {q[:80]}")
    db.close()
    n = len(ranks) or 1
    at = lambda k: sum(1 for r in ranks if r and r <= k) / n
    mrr = sum(1 / r for r in ranks if r) / n
    print(json.dumps({"queries": len(ranks), "R@1": round(at(1), 3),
                      "R@3": round(at(3), 3), "R@5": round(at(5), 3),
                      "MRR": round(mrr, 3)}))
    return 0


def cmd_health(args):
    """Read-only. One JSON object; exit 0 healthy, 1 if anything needs a look."""
    db = connect(args.db)
    q = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    raw_live = q("SELECT COUNT(*) FROM memory_item WHERE project NOT IN (?, 'mirror', 'doc') AND "
                 "status != 'rejected' AND superseded_by IS NULL", SEMANTIC_PROJECT)
    sel = argparse.Namespace(db=args.db, apply=False, min_age_hours=0.0,
                             min_salience=SLEEP_MIN_SALIENCE, distiller="",
                             no_sweep=True, settled_only=True)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        _sleep(sel)
    backlog = sum(1 for ln in out.getvalue().splitlines()
                  if ln.startswith("would distill") and "[reuse]" not in ln)
    reuse = q("SELECT COUNT(DISTINCT t.id) FROM memory_item t JOIN memory_edge e "
              "ON e.object_id = t.id AND e.predicate='distilled_from' "
              "JOIN memory_item p ON p.id = e.subject_id "
              "WHERE t.status != 'rejected' AND p.status != 'rejected' "
              "AND p.superseded_by IS NULL")
    oldest = db.execute(
        "SELECT MIN(learned_at) FROM memory_item WHERE project NOT IN (?, 'mirror', 'doc') AND "
        "status != 'rejected' AND superseded_by IS NULL",
        (SEMANTIC_PROJECT,)).fetchone()[0]
    db_ids = {r[0] for r in db.execute("SELECT id FROM memory_item")}
    rows = len(db_ids)
    _recs, bad_lines = _scan_log(md_dir_for(args.db), quiet=True)
    seen = _log_capture_ids(_recs)
    state, info = lock_status(args.db + ".sleep.lock")
    report = {
        "raw_live": raw_live,
        "settled_backlog": backlog,
        "entry_written_not_wiped": reuse,
        "oldest_live_raw": oldest,
        "semantic_live": q("SELECT COUNT(*) FROM memory_item WHERE project=? AND "
                           "status != 'rejected' AND superseded_by IS NULL",
                           SEMANTIC_PROJECT),
        "wiped": q("SELECT COUNT(*) FROM memory_item WHERE "
                   "json_extract(metadata,'$.distilled_into') IS NOT NULL"),
        "quarantined": q("SELECT COUNT(*) FROM memory_item WHERE "
                         "status='rejected' AND json_extract(metadata,'$.tombstone_reason') "
                         "LIKE 'gc score%'"),
        "upkeep_last": state_get(db, "upkeep_last", {}),
        "upkeep_inline_last": state_get(db, "upkeep_inline_last", {}),
        "doc_versions": q("SELECT COUNT(*) FROM memory_item WHERE project=?", DOC_PROJECT),
        "journal_pending": len(_journal_read(args.db)[0]),
        "possible_conflicts": q("SELECT COUNT(*) FROM memory_item WHERE project=? "
                                "AND status != 'rejected' AND superseded_by IS NULL "
                                "AND json_extract(metadata,'$.possible_conflict_with') "
                                "IS NOT NULL", SEMANTIC_PROJECT),
        "db_rows": rows,
        "log_entries": len(seen),
        "in_db_not_in_log": len(db_ids - seen),
        "in_log_not_in_db": len(seen - db_ids),
        "in_db_not_in_log_ids": sorted(db_ids - seen)[:100],
        "in_log_not_in_db_ids": sorted(seen - db_ids)[:100],
        "unparseable_log_lines": bad_lines[:100],
        "unparseable_log_ids": {k: v for k, v in _LAST_BAD_IDS.items()
                                if k in set(bad_lines[:100])},
        "lock": state,
        "lock_info": info,
        "auto": AUTO,
        "tail_check": TAIL_CHECK,
        "tail_last": state_get(db, "tail_last", {}),
        "tail_unacked": state_get(db, "tail_unacked", []) or [],
        "pinned": q("SELECT COUNT(*) FROM memory_item WHERE pinned=1 AND "
                    "status != 'rejected' AND superseded_by IS NULL"),
        "mirror_present": q("SELECT COUNT(*) FROM memory_mirror WHERE present=1"),
        "mirror_trimmed_kept": q("SELECT COUNT(*) FROM memory_mirror WHERE present=0"),
        "attached": {p: {"warn": state_get(db, "v6_warn:" + p, None),
                         **(state_get(db, "v6_last:" + p, {}) or {})}
                     for p in (state_get(db, "v6_attach", {}) or {})},
        "watched": sorted((state_get(db, "v6_watch", {}) or {}).keys()),
        "graph": graph_counts(db),
    }
    db.close()
    problems = []
    if state == "stale":
        problems.append("stale lock (next sleep run clears it)")
    if state == "held" and info.get("age_s", 0) > LOCK_TIMEOUT / 2:
        problems.append("lock held a long time")
    if backlog > SETTLE_TURNS * 4:
        problems.append("settled turns piling up: upkeep catches up a slice per "
                        "turn; if this stays, post-turn is not being called")
    if report["journal_pending"]:
        problems.append("journaled turns not applied: the next pre/post-turn finishes them")
    if reuse:
        problems.append("entries written but turns not wiped: run sleep --apply")
    if db_ids - seen:
        problems.append("rows missing from the log are lost on reindex: run repair --apply")
    if seen - db_ids:
        problems.append("log has entries the DB lacks: run repair --apply")
    if bad_lines:
        problems.append("unparseable log lines (see unparseable_log_lines)")
    report["problems"] = problems
    # Notes are worth a look but never fail health (exit code unchanged).
    notes = []
    tu = report["tail_unacked"]
    if tu:
        kinds = ", ".join(sorted({f.get("what", "?") for f in tu}))
        tids = _finding_ids(tu)
        notes.append(f"tail check: {len(tu)} unacknowledged finding(s) since "
                     f"{tu[0].get('at', '?')[:19]} ({kinds}); nothing was repaired. "
                     + (f"ids: {' '.join(short(i) for i in tids[:20])}"
                        + (f" (+{len(tids) - 20} more)" if len(tids) > 20 else "") + ". "
                        if tids else "")
                     + "Look with `tail`, then `tail --ack`")
    # 6.6: entities and constraints; a stale constraint is a note, never a problem
    hdb = connect(args.db)
    try:
        report["entities"] = len(entity_registry(hdb))
        crows = _constraint_rows(hdb)
        stale = [r for r in crows if constraint_status(_md_of(r).get("constraint"))[0]]
        report["constraints"] = {"active": len(crows) - len(stale), "stale": len(stale)}
        for r in stale:
            notes.append(f"constraint {short(r['id'])} is past its expiry "
                         f"({(_md_of(r).get('constraint') or {}).get('expires_at', '')[:10]}); "
                         "recall still shows it as STALE. Confirm with the user, then "
                         "`constraint --clear ID` or re-mark with a new --expires")
    except sqlite3.Error as e:
        notes.append(f"entities/constraints not read: {e}")
    finally:
        hdb.close()
    for p, a in report["attached"].items():
        if a.get("warn"):
            notes.append(f"attach: {a['warn']} memorykit markers in {p}; its block is "
                         "not being written until the stray marker is fixed")
    report["notes"] = notes
    if not getattr(args, "pretty", False):
        report["tail_unacked"] = tu[-10:]
        report = {k: v for k, v in report.items() if v not in (0, {}, [], None)
                  or k in ("problems", "lock", "graph")}
    print(json.dumps(report, ensure_ascii=False,
                     indent=2 if getattr(args, "pretty", False) else None))
    return 1 if problems else 0


def cmd_end_session(args):
    """Optional since v5: nothing depends on it. Closing a session only lets
    its turns settle before the age/turn-count rules would."""
    db = connect(args.db)
    ended = state_get(db, "ended_sessions", [])
    if args.session not in ended:
        ended.append(args.session)
    state_set(db, "ended_sessions", ended)
    db.commit()
    db.close()
    log_md(args.db, {"op": "end_session", "session": args.session},
           f"end session {args.session}")
    print(f"session {args.session} closed")
    if not _REPLAYING:
        return cmd_sleep(argparse.Namespace(
            db=args.db, apply=True, min_age_hours=0.0,
            min_salience=SLEEP_MIN_SALIENCE, distiller=AUTO_DISTILLER,
            no_sweep=True, settled_only=True))
    return 0


LOCK_TIMEOUT = int(os.environ.get("MEMORYKIT_LOCK_TIMEOUT", "3600"))


def lock_status(lock):
    """('none'|'held'|'stale', info). Stale means: same host and the PID is
    gone, or the lock is older than LOCK_TIMEOUT. Read-only."""
    import socket
    if not os.path.exists(lock):
        return "none", {}
    try:
        info = json.loads(open(lock).read())
    except (ValueError, OSError):
        info = {}
    age = time.time() - os.path.getmtime(lock)
    info["age_s"] = int(age)
    pid, host = info.get("pid"), info.get("host")
    if pid and host == socket.gethostname():
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return "stale", info
        except PermissionError:
            pass  # alive, owned by someone else
        else:
            if age <= LOCK_TIMEOUT:
                return "held", info
    return ("stale" if age > LOCK_TIMEOUT else "held"), info


def acquire_lock(lock):
    import socket
    for attempt in (1, 2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, json.dumps({"pid": os.getpid(),
                                     "host": socket.gethostname(),
                                     "at": now_iso()}).encode())
            os.close(fd)
            return True, {}
        except FileExistsError:
            state, info = lock_status(lock)
            if state == "stale" and attempt == 1:
                # Clear it, say so, and retry once. Every clear is visible.
                try:
                    os.remove(lock)
                except FileNotFoundError:
                    pass
                print(f"cleared stale sleep lock (pid {info.get('pid')}, "
                      f"age {info.get('age_s')}s)", file=sys.stderr)
                continue
            return False, info
    return False, {}


def cmd_sleep(args):
    lock = args.db + ".sleep.lock"
    if args.apply:
        ok, info = acquire_lock(lock)
        if not ok:
            # Never silent, even from auto-sleep: a held lock means work waits.
            print(f"sleep skipped: lock held by pid {info.get('pid')} for "
                  f"{info.get('age_s')}s ({lock})", file=sys.stderr)
            return 3
    try:
        return _sleep(args)
    finally:
        if args.apply and os.path.exists(lock):
            os.remove(lock)


def _sleep(args):
    db = connect(args.db)
    nowdt = datetime.datetime.now(datetime.timezone.utc)
    cutoff = (nowdt - datetime.timedelta(hours=args.min_age_hours)).isoformat()
    turns = db.execute(
        "SELECT * FROM memory_item WHERE status != 'rejected' AND "
        "superseded_by IS NULL AND project NOT IN (?, 'mirror', 'doc') AND learned_at <= ? "
        "ORDER BY learned_at", (SEMANTIC_PROJECT, cutoff)).fetchall()
    if getattr(args, "settled_only", False):
        # One pass instead of a COUNT per turn: a turn is in the working
        # window if it is among the newest SETTLE_TURNS raw captures.
        stamps = [r[0] for r in db.execute(
            "SELECT learned_at FROM memory_item WHERE project NOT IN (?, 'mirror', 'doc') "
            "ORDER BY learned_at DESC LIMIT ?",
            (SEMANTIC_PROJECT, SETTLE_TURNS)).fetchall()]
        floor = stamps[-1] if len(stamps) >= SETTLE_TURNS else None
        ended = set(state_get(db, "ended_sessions", []))
        # v5: a turn also settles by age, so a session that never gets an
        # end-session call (crash, offline, forgotten) still drains.
        aged = (nowdt - datetime.timedelta(hours=SETTLE_HOURS)).isoformat()
        turns = [t for t in turns
                 if (t["session_key"] and t["session_key"] in ended)
                 or (floor is not None and t["learned_at"] < floor)
                 or t["learned_at"] < aged]
    distilled = wiped = skipped = reused = errors = 0
    limit = getattr(args, "limit", 0) or 0
    col = getattr(args, "collect", None)  # 6.1: ids for the upkeep report
    if not isinstance(col, dict):
        col = {}
    for k in ("distilled", "reused", "wiped"):
        col.setdefault(k, [])
    n_before = len(col["distilled"])
    for t in turns:
        if limit and distilled + reused >= limit:
            break  # bounded: the rest waits for the next turn's upkeep
        md = json.loads(t["metadata"] or "{}")
        if is_held(t):
            continue  # v6: a pinned turn (6.6: or a constraint) stays itself
        if (t["salience"] < args.min_salience and not md.get("protected")
                and md.get("hits", 0) < SLEEP_MIN_HITS):
            skipped += 1
            continue
        group = [t["id"]] + _predecessors(db, t["id"])
        existing = db.execute(
            "SELECT e.subject_id FROM memory_edge e JOIN memory_item m "
            "ON m.id = e.subject_id WHERE e.object_id=? AND "
            "e.predicate='distilled_from' AND m.status != 'rejected' AND "
            "m.superseded_by IS NULL", (t["id"],)).fetchone()
        prov = md.get("provenance", "agent-said")
        if prov not in PROVENANCE:
            prov = "agent-said"
        if not args.apply:
            print(f"would distill {t['id']} ({prov}, sal={t['salience']}, "
                  f"{len(group)} turn(s)){' [reuse]' if existing else ''}")
            distilled += 0 if existing else 1
            continue
        try:
            at = now_iso()
            if existing:
                parent = existing["subject_id"]
                reused += 1
                col["reused"].append(parent)
                # The entry may have been committed by a run that died before
                # logging it. Re-log it so the markdown can rebuild it (replay
                # of a duplicate record is a no-op).
                er = db.execute("SELECT * FROM memory_item WHERE id=?",
                                (parent,)).fetchone()
                emd = json.loads(er["metadata"] or "{}")
                log_md(args.db, {"op": "distill", "id": parent,
                                 "at": er["learned_at"], "text": _body(er["content"]),
                                 "provenance": emd.get("provenance", prov),
                                 "salience": er["salience"],
                                 "turns": emd.get("distilled_from", group),
                                 "supersession_key": emd.get("supersession_key", ""),
                                 "protected": bool(emd.get("protected")),
                                 "source": emd.get("source", ""),
                                 "quote": emd.get("quote", {}),
                                 "relogged": True},
                       f"[distilled, re-logged] {_body(er['content'])}")
            else:
                text = _body(t["content"])
                if args.distiller:
                    text = _run_distiller(args.distiller, {
                        "turns": [{"id": g, "text": _body(db.execute(
                            "SELECT content FROM memory_item WHERE id=?",
                            (g,)).fetchone()["content"])} for g in group],
                        "provenance": prov})
                parent = uuid.uuid4().hex[:24]
                insert_semantic(db, args.db, parent, at, text, prov,
                                t["salience"], group,
                                md.get("supersession_key", ""),
                                bool(md.get("protected")),
                                md.get("source", ""), md.get("quote") or None)
                db.commit()
                log_md(args.db, {"op": "distill", "id": parent, "at": at,
                                 "text": text, "provenance": prov,
                                 "salience": t["salience"], "turns": group,
                                 "supersession_key": md.get("supersession_key", ""),
                                 "protected": bool(md.get("protected")),
                                 "source": md.get("source", ""),
                                 "quote": md.get("quote", {})},
                       f"[distilled {prov}] {text}")
                distilled += 1
                col["distilled"].append(parent)
            # verify, then wipe
            at2 = now_iso()
            done = wipe_turns(db, parent, group, at2)
            db.commit()
            log_md(args.db, {"op": "wipe", "parent": parent, "turns": group,
                             "at": at2}, f"wipe {len(done)} turn(s) into {parent}")
            wiped += len(done)
            col["wiped"].extend(done)
        except Exception as e:
            db.rollback()
            errors += 1
            print(f"ERROR on {t['id']}: {e} (turn left live; rerun is safe)",
                  file=sys.stderr)
    db.close()
    if args.apply and col["distilled"][n_before:]:
        graph_link(args.db, list(col["distilled"][n_before:]))  # 6.5
    verb = "distilled" if args.apply else "would distill"
    print(f"sleep: {verb} {distilled}, reused {reused}, wiped {wiped}, "
          f"left for gc {skipped}, errors {errors}")
    if args.apply and not args.no_sweep:
        cmd_gc(argparse.Namespace(db=args.db, apply=True, restore="",
                                  eviction_report=False))
        cmd_dedup(argparse.Namespace(db=args.db, apply=True))
    return 1 if errors else 0


def cmd_reindex(args):
    """Rebuild the database from the markdown log alone.

    Replays every mk record in timestamp order through the same code paths
    that wrote it, with logging off. Vectors are recomputed if an embedder
    is installed (otherwise run `backfill` later)."""
    global _REPLAYING
    d = args.md_dir or md_dir_for(args.db)
    files = sorted(f for f in os.listdir(d) if f.endswith(".md")) \
        if os.path.isdir(d) else []
    records, _bad = _scan_log(d)
    if os.path.exists(args.db):
        if not args.force:
            print(f"{args.db} exists; pass --force to replace it", file=sys.stderr)
            return 1
        try:
            c = sqlite3.connect(args.db)
            db_ids = {r[0] for r in c.execute("SELECT id FROM memory_item")}
            c.close()
        except sqlite3.Error:
            db_ids = set()
        lost = sorted(db_ids - _log_capture_ids(records))
        if lost and not args.drop_missing:
            print(f"refusing: {len(lost)} row(s) are in the DB but not in the log "
                  f"and would be lost:", file=sys.stderr)
            for i in lost:
                print(f"  would drop {i}", file=sys.stderr)
            print("run `repair --apply` first to write them back to the log, or pass "
                  "--drop-missing to rebuild without them", file=sys.stderr)
            return 2
        for i in lost:
            print(f"dropping {i} (not in log)", file=sys.stderr)
        os.remove(args.db)
    coverage_notice(text_units([r.get("text") or (r.get("payload") if r.get("kind") == "snapshot"
                                                  else "") for r, _, _ in records
                                if r.get("op") in ROW_OPS], "log"), "reindex", len(files))
    init_db(args.db)
    _REPLAYING = True
    counts = {}
    distilled = {r["id"] for r, _, _ in records if r.get("op") == "distill" and r.get("id")}
    built, dup = set(), []
    try:
        for rec, f, n in records:
            op = rec.get("op")
            if op in ROW_OPS:
                # 5.0.2 repair could log a distilled row a second time as a
                # capture; the distill record is the real one.
                if rec.get("id") in built or (op == "capture" and rec.get("id") in distilled):
                    dup.append((rec.get("id"), op, f"{f}:{n + 1}"))
                    continue
                built.add(rec.get("id"))
            counts[op] = counts.get(op, 0) + 1
            if op == "capture":
                ns = argparse.Namespace(
                    db=args.db, speaker=rec["speaker"], text=rec["text"],
                    session=rec.get("session", ""), turn=rec.get("turn", ""),
                    provenance=rec["provenance"],
                    salience=rec["salience"], supersedes=",".join(
                        rec.get("supersedes", [])),
                    supersession_key="", parent_ids=",".join(
                        rec.get("parents", [])), check=False,
                    project=rec.get("project", "turns"),
                    protected=rec.get("protected", False),
                    source=rec.get("source", ""),
                    quote=(rec.get("quote") or {}).get("text", ""),
                    quote_source=(rec.get("quote") or {}).get("source", ""),
                    force_id=rec["id"], force_at=rec["at"])
                with open(os.devnull, "w") as devnull:
                    old = sys.stdout
                    sys.stdout = devnull
                    try:
                        cmd_capture(ns)
                    finally:
                        sys.stdout = old
                db = connect(args.db)
                md = json.loads(db.execute(
                    "SELECT metadata FROM memory_item WHERE id=?",
                    (rec["id"],)).fetchone()[0])
                if rec.get("supersession_key"):
                    md["supersession_key"] = rec["supersession_key"]
                md["salience_reason"] = "manual" if rec.get(
                    "salience_manual") else "heuristic"
                md["novelty"] = rec.get("novelty", md.get("novelty"))
                md["reindexed"] = True
                db.execute("UPDATE memory_item SET metadata=?, last_accessed_at=?"
                           " WHERE id=?", (json.dumps(md), rec["at"], rec["id"]))
                if rec.get("pinned"):
                    db.execute("UPDATE memory_item SET pinned=1 WHERE id=?", (rec["id"],))
                mir = rec.get("mirror") or {}
                if mir.get("path") and mir.get("hash"):
                    md["mirror"] = mir
                    db.execute("UPDATE memory_item SET metadata=?, source_present=1"
                               " WHERE id=?", (json.dumps(md), rec["id"]))
                    db.execute("INSERT OR REPLACE INTO memory_mirror VALUES "
                               "(?, ?, ?, 1, ?, ?)", (mir["path"], mir["hash"],
                                                      rec["id"], rec["at"], rec["at"]))
                db.commit()
                db.close()
            elif op == "supersede":
                db = connect(args.db)
                apply_supersede_record(db, rec)
                db.commit()
                db.close()
            elif op == "unsupersede":
                db = connect(args.db)
                try:
                    unsupersede(db, rec["id"], rec.get("at"))
                    db.commit()
                except ValueError as e:
                    print(f"replay: skipped unsupersede {rec.get('id')} at {f}:{n + 1}: {e}",
                          file=sys.stderr)
                db.close()
            elif op == "quarantine":
                db = connect(args.db)
                tombstone(db, rec["id"], rec.get("reason", "quarantine"),
                          at=rec.get("at"))
                db.commit()
                db.close()
            elif op == "relate":
                db = connect(args.db)
                try:
                    relate(db, rec["a"], rec["b"], rec["predicate"], rec["weight"], rec["at"])
                    db.commit()
                except ValueError as e:
                    print(f"replay: skipped relate a={rec.get('a')} b={rec.get('b')} "
                          f"at {f}:{n + 1}: {e}", file=sys.stderr)
                db.close()
            elif op == "weigh":
                with open(os.devnull, "w") as devnull, contextlib.redirect_stdout(devnull):
                    cmd_weigh(argparse.Namespace(db=args.db, id=rec["id"],
                                                 salience=rec["salience"], delta=None,
                                                 force_at=rec["at"]))
            elif op == "merge":
                db = connect(args.db)
                merge(db, rec["keep"], rec["drop"], rec["at"])
                db.commit()
                db.close()
            elif op == "restore":
                db = connect(args.db)
                restore(db, rec["id"], rec.get("at"))
                db.commit()
                db.close()
            elif op == "feedback":
                cmd_feedback(argparse.Namespace(
                    db=args.db, id=rec["id"], rating=rec["rating"],
                    comment=rec.get("comment") or None, force_at=rec["at"]))
            elif op == "promote":
                cmd_promote(argparse.Namespace(
                    db=args.db, id=rec["id"], evidence=rec["evidence"],
                    force_at=rec["at"]))
            elif op == "distill":
                db = connect(args.db)
                insert_semantic(db, args.db, rec["id"], rec["at"], rec["text"],
                                rec["provenance"], rec["salience"], rec["turns"],
                                rec.get("supersession_key", ""),
                                rec.get("protected", False),
                                rec.get("source", ""), rec.get("quote") or None)
                db.commit()
                db.close()
            elif op == "end_session":
                db = connect(args.db)
                ended = state_get(db, "ended_sessions", [])
                if rec["session"] not in ended:
                    ended.append(rec["session"])
                state_set(db, "ended_sessions", ended)
                db.commit()
                db.close()
            elif op in ("pin", "unpin"):
                db = connect(args.db)
                db.execute("UPDATE memory_item SET pinned=? WHERE id=?",
                           (1 if op == "pin" else 0, rec["id"]))
                db.commit()
                db.close()
            elif op == "mirror_state":
                db = connect(args.db)
                for flag, ids in ((0, rec.get("absent", [])), (1, rec.get("present", []))):
                    for i in ids:
                        db.execute("UPDATE memory_item SET source_present=? WHERE id=?", (flag, i))
                        db.execute("UPDATE memory_mirror SET present=?, last_seen=? "
                                   "WHERE item_id=?", (flag, rec.get("at"), i))
                db.commit()
                db.close()
            elif op in ("attach", "detach", "watch", "unwatch"):
                key = "v6_attach" if op in ("attach", "detach") else "v6_watch"
                db = connect(args.db)
                reg = state_get(db, key, {}) or {}
                if op in ("attach", "watch"):
                    reg[rec["path"]] = rec.get("cfg", {})
                else:
                    reg.pop(rec["path"], None)
                state_set(db, key, reg)
                db.commit()
                db.close()
            elif op == "wipe":
                db = connect(args.db)
                try:
                    wipe_turns(db, rec["parent"], rec["turns"], rec["at"])
                    db.commit()
                except RuntimeError as e:
                    print(f"replay: skipped wipe parent={rec.get('parent')} "
                          f"turns={','.join(rec.get('turns') or [])} at {f}:{n + 1}: {e}",
                          file=sys.stderr)
                db.close()
            elif op == "doc_version":
                db = connect(args.db)
                try:
                    _insert_doc_row(db, rec)
                    db.commit()
                except (KeyError, ValueError, sqlite3.Error) as e:
                    print(f"replay: skipped doc_version {rec.get('id')} at {f}:{n + 1}: {e}",
                          file=sys.stderr)
                db.close()
            elif op == "entity":  # 6.6
                db = connect(args.db)
                try:
                    _entity_apply(db, rec)
                    db.commit()
                except (KeyError, ValueError) as e:
                    print(f"replay: skipped entity at {f}:{n + 1}: {e}", file=sys.stderr)
                db.close()
            elif op in ("constraint", "unconstraint"):  # 6.6
                db = connect(args.db)
                try:
                    _constraint_apply(db, rec, on=(op == "constraint"))
                    db.commit()
                except (KeyError, ValueError) as e:
                    print(f"replay: skipped {op} {rec.get('id')} at {f}:{n + 1}: {e}",
                          file=sys.stderr)
                db.close()
            elif op in REPORT_OPS:
                pass  # reports only (upkeep_inline, reconcile, ...): nothing to rebuild
    finally:
        _REPLAYING = False
    print(f"reindexed {len(records)} record(s) from {len(files)} file(s): "
          + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    # 6.5: edges are derived, so a rebuild re-links (supersessions came back
    # from their own log records above), then closes any log/DB drift.
    if LINK:
        lr = link_backfill(args.db, dry=False, supersede=False, quiet=True)
        print(f"relinked: {lr['edges_added']} similar edge(s)")
    rout = io.StringIO()
    with contextlib.redirect_stdout(rout):
        cmd_repair(argparse.Namespace(db=args.db, md_dir=args.md_dir, apply=True,
                                      drift=True, dedupe_log=False))
    last = [ln for ln in rout.getvalue().splitlines() if ln.strip()]
    print("repair: " + (last[-1] if last else "nothing to repair"))
    if dup:
        print(f"skipped {len(dup)} duplicate record(s) for rows already built "
              "(e.g. distilled rows re-logged by 5.0.2 repair); "
              "`repair --dedupe-log` removes the ones it can prove are copies:")
        for eid, op, loc in dup:
            print(f"  skipped duplicate {op} {eid} at {loc}")
    return 0


_ID_IN_LINE = re.compile(r'"(?:id|old|parent|keep)": "([0-9a-f]{6,})"')
_LAST_BAD_IDS = {}  # file:line -> id readable in the torn record, from the last scan


def _scan_log(d, quiet=False):
    """Every mk record in the markdown log, sorted by time, plus the lines that
    look like records but cannot be parsed (torn writes, hand edits). Each bad
    line is reported on stderr as <file>:<line> unless quiet."""
    recs, bad, bad_ids = [], [], {}
    files = sorted(f for f in os.listdir(d) if f.endswith(".md")) if os.path.isdir(d) else []
    for f in files:
        for n, line in enumerate(open(os.path.join(d, f), encoding="utf-8", errors="replace")):
            if "<!-- mk:" not in line:
                continue
            m = MK_RE.search(line)
            try:
                if not m:
                    raise ValueError("torn line")
                recs.append((json.loads(m.group(1)), f, n))
            except (ValueError, json.JSONDecodeError):
                bad.append(f"{f}:{n + 1}")
                mi = _ID_IN_LINE.search(line.split("<!-- mk:", 1)[1])
                if mi:  # 6.1: name the id a torn record still carries
                    bad_ids[f"{f}:{n + 1}"] = mi.group(1)
    if bad and not quiet:
        print(f"skipped {len(bad)} unparseable record(s):", file=sys.stderr)
        for loc in bad:
            print(f"  skipped unparseable record at {loc}"
                  + (f" id={bad_ids[loc]}" if loc in bad_ids else " (no id readable)"),
                  file=sys.stderr)
    _LAST_BAD_IDS.clear()
    _LAST_BAD_IDS.update(bad_ids)
    recs.sort(key=lambda x: (x[0].get("at", ""), x[1], x[2]))
    return recs, bad


def _read_log_records(d):
    return _scan_log(d)[0]


def _log_capture_ids(recs):
    return {r["id"] for r, _, _ in recs
            if r.get("op") in ROW_OPS and r.get("id")}


def _norm(t):
    return " ".join((t or "").split())


def _visible_matches(cache, d, f, n, text):
    """The human-readable part of a log line (before <!-- mk: -->), minus the
    bullet and the [tag], must still say what the record's text says. It is
    cut at 300 characters when written, so compare up to its length. An edit
    to the visible line alone means a person touched it: not a provable copy."""
    if f not in cache:
        cache[f] = open(os.path.join(d, f), encoding="utf-8", errors="replace").readlines()
    line = cache[f][n] if n < len(cache[f]) else ""
    vis = line.split("<!-- mk:", 1)[0].strip()
    vis = re.sub(r"^-\s*", "", vis)
    vis = re.sub(r"^\[[^\]]*\]\s*", "", vis)
    vis, want = _norm(vis), _norm(text)
    return bool(vis) and want.startswith(vis) and (len(vis) >= len(want) or len(vis) >= 250)


def _dedupe_plan(db_path, d):
    """Which log records are provable copies of a row, and why the rest stay.

    A record is removed only when all of these hold: another record for the
    same id comes first in the log (the distill record, else the earliest
    capture); the row with that id still exists in the DB; and the copy's
    text, the original's text and the row's text are identical (whitespace
    aside). Anything short of that is kept and named with its reason. No
    label ("db-only", "duplicate") is trusted on its own."""
    recs, _bad = _scan_log(d, quiet=True)
    first = {}
    for rec, f, n in recs:  # distill record is the original when one exists
        if rec.get("op") == "distill" and rec.get("id"):
            first.setdefault(rec["id"], (rec, f, n))
    for rec, f, n in recs:
        if rec.get("op") == "capture" and rec.get("id"):
            first.setdefault(rec["id"], (rec, f, n))
    db = connect(db_path)
    remove, keep = [], []
    lines = {}
    for rec, f, n in recs:
        eid = rec.get("id")
        if rec.get("op") not in ("capture", "distill") or not eid:
            continue
        orig = first.get(eid)
        if orig is None or (orig[1], orig[2]) == (f, n):
            continue  # this record is the original
        loc = f"{f}:{n + 1}"
        row = db.execute("SELECT content FROM memory_item WHERE id=?", (eid,)).fetchone()
        if row is None:
            keep.append((eid, loc, "row not in DB; the copy may be the only trace"))
        elif _norm(rec.get("text")) != _norm(orig[0].get("text")):
            keep.append((eid, loc, "text differs from the original record"))
        elif _norm(rec.get("text")) != _norm(_body(row["content"])):
            keep.append((eid, loc, "text differs from the DB row"))
        elif not _visible_matches(lines, d, f, n, rec.get("text")):
            keep.append((eid, loc, "visible line differs from the record (hand edit?)"))
        else:
            remove.append((eid, f, n, f"{orig[1]}:{orig[2] + 1}"))
    db.close()
    return remove, keep


def cmd_dedupe_log(args):
    d = args.md_dir or md_dir_for(args.db)
    remove, keep = _dedupe_plan(args.db, d)
    print(f"dedupe: {len(remove)} provable duplicate record(s), {len(keep)} kept")
    for eid, f, n, orig in remove:
        print(f"  remove {eid} at {f}:{n + 1} (copy of {orig}; row exists; text matches)")
    for eid, loc, why in keep:
        print(f"  keep   {eid} at {loc}: {why}")
    if not args.apply:
        print("dry run: pass --apply to remove them (the log is backed up first)")
        return 0
    if not remove:
        print("nothing to remove")
        return 0
    with writer_lock(args.db):
        remove, _ = _dedupe_plan(args.db, d)  # re-check under the lock
        bak = f"{d.rstrip(os.sep)}.pre-dedupe-{int(time.time())}"
        shutil.copytree(d, bak)
        print(f"backup: {bak}")
        by_file = {}
        for eid, f, n, orig in remove:
            by_file.setdefault(f, {})[n] = eid
        done = []
        for f, lines in by_file.items():
            path = os.path.join(d, f)
            src = open(path, encoding="utf-8", errors="replace").readlines()
            out = []
            for n, line in enumerate(src):
                eid = lines.get(n)
                m = MK_RE.search(line) if eid else None
                if m and json.loads(m.group(1)).get("id") == eid:
                    done.append((eid, f"{f}:{n + 1}"))
                    continue
                if eid:
                    print(f"  kept {eid} at {f}:{n + 1}: line changed since the plan",
                          file=sys.stderr)
                out.append(line)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.writelines(out)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
    for eid, loc in done:
        print(f"  removed {eid} at {loc}")
    log_md(args.db, {"op": "dedupe_log", "at": now_iso(), "backup": bak,
                     "removed": [{"id": e, "at_line": l} for e, l in done]},
           f"dedupe-log removed {len(done)} duplicate record(s); backup {bak}")
    print(f"deduped: removed {len(done)} record(s); the list is logged as a dedupe_log record")
    return 0


def cmd_repair(args):
    """Heal drift between the DB and the markdown log without losing either side.

    Dry run unless --apply. Order: back up the DB, write DB-only rows into the
    log, replay log-only captures into the DB (plus the supersede, quarantine,
    relate and weigh records that touch them). Nothing is dropped; running it
    twice changes nothing the second time."""
    global _REPLAYING
    if getattr(args, "dedupe_log", False):
        return cmd_dedupe_log(args)
    d = args.md_dir or md_dir_for(args.db)
    recs = _read_log_records(d)
    db = connect(args.db)
    db_ids = {r[0] for r in db.execute("SELECT id FROM memory_item")}
    db.close()
    log_ids = _log_capture_ids(recs)  # capture AND distill records both rebuild a row
    missing = [r for r, _, _ in recs if r.get("op") == "capture" and r["id"] not in db_ids]
    doc_missing = []
    for r, _, _ in recs:  # 6.1: capture-doc versions are rebuilt from their record
        if r.get("op") == "doc_version" and r.get("id") not in db_ids \
                and r.get("id") not in {x["id"] for x in doc_missing}:
            doc_missing.append(r)
    missing_all = missing + doc_missing
    orphans = sorted(db_ids - log_ids)
    print(f"drift: {len(missing_all)} log-only capture(s), {len(orphans)} db-only row(s)")
    for r in missing_all:
        print(f"  log-only {r['id']}")
    for i in orphans:
        print(f"  db-only  {i}")
    if not args.apply:
        print("dry run: pass --apply to repair (a backup is made first)")
        return 0
    if not missing_all and not orphans:
        print("nothing to repair")
        return 0
    with writer_lock(args.db):
        bak = f"{args.db}.pre-repair-{int(time.time())}.bak"
        src = sqlite3.connect(args.db)
        dst = sqlite3.connect(bak)
        src.backup(dst)
        dst.close()
        src.close()
        print(f"backup: {bak}")
        for eid in orphans:  # export first: reindex-style rebuilds would lose these
            _log_from_row(args.db, eid)
        new_ids = set()
        _REPLAYING = True
        try:
            for rec in missing:
                ns = argparse.Namespace(
                    db=args.db, speaker=rec["speaker"], text=rec["text"],
                    session=rec.get("session", ""), turn=rec.get("turn", ""),
                    provenance=rec["provenance"], salience=rec["salience"],
                    supersedes=",".join(rec.get("supersedes", [])),
                    supersession_key="", parent_ids=",".join(rec.get("parents", [])),
                    check=False, project=rec.get("project", "turns"),
                    protected=rec.get("protected", False), source=rec.get("source", ""),
                    quote=(rec.get("quote") or {}).get("text", ""),
                    quote_source=(rec.get("quote") or {}).get("source", ""),
                    no_auto=True, no_log=True, force_id=rec["id"], force_at=rec["at"])
                with contextlib.redirect_stdout(io.StringIO()):
                    try:
                        cmd_capture(ns)
                    except sqlite3.IntegrityError as e:
                        print(f"repair: skipped capture {rec['id']}: {e}", file=sys.stderr)
                        continue
                db = connect(args.db)
                row = db.execute("SELECT metadata FROM memory_item WHERE id=?", (rec["id"],)).fetchone()
                if row:
                    md = json.loads(row[0] or "{}")
                    if rec.get("supersession_key"):
                        md["supersession_key"] = rec["supersession_key"]
                    md["salience_reason"] = "manual" if rec.get("salience_manual") else "heuristic"
                    md["repaired"] = True
                    db.execute("UPDATE memory_item SET metadata=? WHERE id=?", (json.dumps(md), rec["id"]))
                    db.commit()
                    new_ids.add(rec["id"])
                db.close()
            for rec in doc_missing:
                db = connect(args.db)
                try:
                    _insert_doc_row(db, rec)
                    db.commit()
                    new_ids.add(rec["id"])
                except (KeyError, ValueError, sqlite3.Error) as e:
                    print(f"repair: skipped doc_version {rec.get('id')}: {e}", file=sys.stderr)
                db.close()
            for rec, _, _ in recs:
                op = rec.get("op")
                db = connect(args.db)
                try:
                    if op == "supersede" and (rec["old"] in new_ids or rec["new"] in new_ids):
                        apply_supersede_record(db, rec)
                    elif op == "quarantine" and rec["id"] in new_ids:
                        tombstone(db, rec["id"], rec.get("reason", "quarantine"), at=rec.get("at"))
                    elif op == "relate" and (rec["a"] in new_ids or rec["b"] in new_ids):
                        relate(db, rec["a"], rec["b"], rec["predicate"], rec["weight"], rec["at"])
                    db.commit()
                except (ValueError, KeyError, sqlite3.Error) as e:
                    rid = [rec.get(k) for k in ("id", "old", "new", "a", "b") if rec.get(k)]
                    print(f"repair: skipped {op} {' '.join(rid) or '(no id)'}: {e}",
                          file=sys.stderr)
                db.close()
        finally:
            _REPLAYING = False
    for i in sorted(new_ids):
        print(f"  restored {i}")
    for i in orphans:
        print(f"  logged   {i}")
    print(f"repaired: restored {len(new_ids)} node(s), logged {len(orphans)} orphan(s)")
    return 0


# ---------------------------------------------------------------- graph ops
#
# Explicit node/edge operations. Nodes are entries; a node's weight is its
# salience (1-10). Edges live in memory_edge with a weight. The system edges
# (derived_from, distilled_from) are written only by the engine; `relate`
# writes every other predicate. Every op is logged to markdown and replayed
# by `reindex`, like any other state change.

OVERLAP_COS = float(os.environ.get("MEMORYKIT_OVERLAP_COS", "0.92"))


def _live_ids(db, ids):
    out = []
    for i in ids:
        r = db.execute("SELECT id, status FROM memory_item WHERE id=?", (i,)).fetchone()
        if not r:
            raise ValueError(f"no entry {i}")
        out.append(r["id"])
    return out


def relate(db, a, b, predicate, weight, at):
    """Upsert one edge a -predicate-> b. weight <= 0 removes it."""
    if predicate in SYSTEM_PREDICATES:
        raise ValueError(f"{predicate} is a system edge; use another predicate")
    if a == b:
        raise ValueError("an entry cannot relate to itself")
    row = db.execute("SELECT id FROM memory_edge WHERE subject_id=? AND object_id=?"
                     " AND predicate=?", (a, b, predicate)).fetchone()
    if weight <= 0:
        if row:
            db.execute("DELETE FROM memory_edge WHERE id=?", (row["id"],))
        return "removed" if row else "absent"
    if row:
        db.execute("UPDATE memory_edge SET weight=?, updated=? WHERE id=?",
                   (weight, at, row["id"]))
        return "updated"
    db.execute("INSERT INTO memory_edge (id, created, updated, project, subject_id,"
               " predicate, object_id, source_id, weight) VALUES (?,?,?,?,?,?,?,?,?)",
               (uuid.uuid4().hex[:24], at, at, "graph", a, predicate, b, None, weight))
    return "added"


def cmd_relate(args):
    db = connect(args.db)
    try:
        a, b = _live_ids(db, [resolve_id(db, args.a), resolve_id(db, args.b)])
        at = getattr(args, "force_at", None) or now_iso()
        res = relate(db, a, b, args.predicate, args.weight, at)
        db.commit()
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    log_md(args.db, {"op": "relate", "a": a, "b": b, "predicate": args.predicate,
                     "weight": args.weight, "at": at},
           f"relate {short(a)} -{args.predicate}({args.weight:g})-> {short(b)}")
    print(f"{res} {short(a)} -{args.predicate}({args.weight:g})-> {short(b)}")
    return 0


def cmd_weigh(args):
    """Set a node's weight (salience 1-10). A human/agent judgment, logged."""
    db = connect(args.db)
    r = db.execute("SELECT salience, metadata FROM memory_item WHERE id=?",
                   (args.id,)).fetchone()
    if not r:
        print(f"ERROR: no entry {args.id}", file=sys.stderr)
        return 2
    sal = args.salience if args.salience is not None else r["salience"] + (args.delta or 0)
    sal = max(1, min(10, int(sal)))
    at = getattr(args, "force_at", None) or now_iso()
    md = json.loads(r["metadata"] or "{}")
    md["salience_reason"] = "manual"
    md["weighed_at"] = at
    db.execute("UPDATE memory_item SET salience=?, metadata=?, updated=? WHERE id=?",
               (sal, json.dumps(md), at, args.id))
    db.commit()
    db.close()
    log_md(args.db, {"op": "weigh", "id": args.id, "salience": sal, "at": at},
           f"weigh {short(args.id)} {r['salience']}->{sal}")
    print(f"{short(args.id)} salience {r['salience']}->{sal}")
    return 0


def merge(db, keep, drops, at):
    """Fold each drop into keep: supersede it, move its user edges to keep,
    record its sources. Reversible (gc --restore DROP)."""
    kr = db.execute("SELECT metadata FROM memory_item WHERE id=?", (keep,)).fetchone()
    kmd = json.loads(kr["metadata"] or "{}")
    merged = kmd.setdefault("merged_from", [])
    q = ",".join("?" * len(SYSTEM_PREDICATES))
    for d in drops:
        if d == keep:
            raise ValueError("cannot merge an entry into itself")
        if db.execute("SELECT 1 FROM memory_item WHERE id=? AND pinned=1", (d,)).fetchone():
            raise ValueError(f"{short(d)} is pinned; unpin it or keep it instead")
        if is_constraint(db.execute("SELECT metadata FROM memory_item WHERE id=?",
                                    (d,)).fetchone()):
            raise ValueError(f"{short(d)} is a constraint; clear it or keep it instead")
        dmd = json.loads(db.execute("SELECT metadata FROM memory_item WHERE id=?",
                                    (d,)).fetchone()["metadata"] or "{}")
        merged.append({"id": d, "source": dmd.get("source", ""),
                       "provenance": dmd.get("provenance", "")})
        for e in db.execute(f"SELECT * FROM memory_edge WHERE (subject_id=? OR object_id=?)"
                            f" AND predicate NOT IN ({q}) AND NOT (predicate=? AND "
                            f"COALESCE(source_id, '')=?)",
                            (d, d, *SYSTEM_PREDICATES, LINK_PREDICATE, LINK_SOURCE)).fetchall():
            a = keep if e["subject_id"] == d else e["subject_id"]
            b = keep if e["object_id"] == d else e["object_id"]
            db.execute("DELETE FROM memory_edge WHERE id=?", (e["id"],))
            if a != b:
                relate(db, a, b, e["predicate"], e["weight"], at)
        db.execute("UPDATE memory_item SET superseded_by=? WHERE id=?", (keep, d))
        tombstone(db, d, f"merged into {keep}", at=at)
    db.execute("UPDATE memory_item SET metadata=?, updated=? WHERE id=?",
               (json.dumps(kmd), at, keep))


def cmd_merge(args):
    db = connect(args.db)
    try:
        keep = _live_ids(db, [resolve_id(db, args.keep)])[0]
        drops = _live_ids(db, [resolve_id(db, x) for x in args.drop.split(",") if x.strip()])
        at = getattr(args, "force_at", None) or now_iso()
        merge(db, keep, drops, at)
        db.commit()
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    log_md(args.db, {"op": "merge", "keep": keep, "drop": drops, "at": at},
           f"merge {','.join(short(d) for d in drops)} -> {short(keep)}")
    print(f"merged {len(drops)} into {short(keep)}")
    return 0


def neighborhood(db, root, degrees):
    """Breadth-first walk over every edge (both directions, weight > 0) and
    every recorded conflict link, up to `degrees` hops. Returns
    {id: (hop, via_predicate)}."""
    seen = {root: (0, "")}
    frontier = [root]
    for hop in range(1, degrees + 1):
        nxt = []
        for n in frontier:
            # 6.5: auto `similar` links are recall hints, not provenance; a
            # quarantine by degrees never spreads along them.
            pairs = [(e["object_id"], e["predicate"]) for e in db.execute(
                "SELECT object_id, predicate FROM memory_edge WHERE subject_id=? AND weight>0"
                " AND NOT (predicate=? AND source_id=?)", (n, LINK_PREDICATE, LINK_SOURCE))]
            pairs += [(e["subject_id"], e["predicate"]) for e in db.execute(
                "SELECT subject_id, predicate FROM memory_edge WHERE object_id=? AND weight>0"
                " AND NOT (predicate=? AND source_id=?)", (n, LINK_PREDICATE, LINK_SOURCE))]
            r = db.execute("SELECT metadata FROM memory_item WHERE id=?", (n,)).fetchone()
            md = json.loads(r["metadata"] or "{}") if r else {}
            pairs += [(c, "conflict") for c in md.get("possible_conflict_with", []) or []
                      if isinstance(c, str)]
            for m, pred in pairs:
                if m not in seen:
                    seen[m] = (hop, pred)
                    nxt.append(m)
        frontier = nxt
    return seen


def scan(db):
    """Quarantine candidates, by reason: conflict, duplicate, overlap."""
    rows = live_rows(db)
    ids = {r["id"] for r in rows}
    out = []
    for r in rows:
        md = json.loads(r["metadata"] or "{}")
        for c in md.get("possible_conflict_with", []) or []:
            if isinstance(c, str) and c in ids and r["id"] < c:
                out.append(("conflict", r["id"], c, 0.0))
    dup = set()
    for a, b, cos, _ in dedup_candidates(rows):
        out.append(("duplicate", a["id"], b["id"], cos))
        dup.add(frozenset((a["id"], b["id"])))
    try:
        import numpy as np
    except ImportError:
        return out
    vr = [(r, load_vec(r)) for r in rows]
    vr = [(r, v) for r, v in vr if v]
    if len(vr) > 1:
        m = np.asarray([v for _, v in vr], dtype=np.float32)
        m /= np.linalg.norm(m, axis=1, keepdims=True)
        sims = m @ m.T
        for i in range(len(vr)):
            for j in np.nonzero(sims[i, i + 1:] >= OVERLAP_COS)[0]:
                j = i + 1 + int(j)
                a, b = vr[i][0]["id"], vr[j][0]["id"]
                if frozenset((a, b)) not in dup:
                    out.append(("overlap", a, b, float(sims[i, j])))
    return out


def cmd_quarantine(args):
    """Quarantine an entry and, with --degrees N, everything within N hops of
    it (edges + conflict links). Dry run unless --apply. Reversible with
    --restore ROOT. --scan lists conflict/duplicate/overlap candidates."""
    db = connect(args.db)
    if args.scan:
        c = scan(db)
        for kind, a, b, v in c:
            print(f"{kind} {short(a)} {short(b)}" + (f" {v:.3f}" if v else ""))
        print(f"{len(c)} candidate pair(s)" if c else "no candidates")
        db.close()
        return 0
    at = getattr(args, "force_at", None) or now_iso()
    if args.restore:
        root = args.restore
        tag = f"quarantine via {root}"
        hit = [r["id"] for r in db.execute(
            "SELECT id, metadata FROM memory_item WHERE status='rejected'")
            if tag in (r["metadata"] or "")]
        n = sum(restore(db, i, at) for i in hit)
        db.commit()
        db.close()
        for i in hit:
            log_md(args.db, {"op": "restore", "id": i, "at": at}, f"restore {short(i)}")
        print(f"restored {n} row(s) quarantined via {short(root)}")
        return 0
    if not args.id:
        print("ERROR: give --id, --scan, or --restore", file=sys.stderr)
        return 2
    root = args.id
    if not db.execute("SELECT 1 FROM memory_item WHERE id=?", (root,)).fetchone():
        print(f"ERROR: no entry {root}", file=sys.stderr)
        return 2
    hood = neighborhood(db, root, args.degrees)
    plan, held = [], []
    for eid, (hop, pred) in sorted(hood.items(), key=lambda x: x[1][0]):
        r = db.execute("SELECT status, salience, metadata, pinned, project "
                       "FROM memory_item WHERE id=?", (eid,)).fetchone()
        if not r or r["status"] == "rejected":
            continue
        md = json.loads(r["metadata"] or "{}")
        if (hop and is_exempt(r, md)) or is_held(r):
            held.append((eid, hop, pred))
        else:
            plan.append((eid, hop, pred))
    for eid, hop, pred in plan:
        print(f"{'quarantine' if args.apply else 'would quarantine'} {short(eid)} hop={hop}"
              + (f" via={pred}" if pred else ""))
    for eid, hop, pred in held:
        print(f"held (exempt) {short(eid)} hop={hop} via={pred}")
    if args.apply:
        reason = args.reason or "manual"
        for eid, hop, _ in plan:
            tombstone(db, eid, f"quarantine via {root} hop {hop}: {reason}", at=at)
        db.commit()
        for eid, hop, _ in plan:
            log_md(args.db, {"op": "quarantine", "id": eid, "at": at,
                             "reason": f"quarantine via {root} hop {hop}: {reason}"},
                   f"quarantine {short(eid)} (via {short(root)}, hop {hop})")
    elif plan:
        print("dry run — pass --apply")
    db.close()
    return 0


def _on_tmpfs(path):
    try:
        best, fs = "", ""
        for line in open("/proc/mounts"):
            parts = line.split()
            if len(parts) > 2 and path.startswith(parts[1]) and len(parts[1]) > len(best):
                best, fs = parts[1], parts[2]
        return fs in ("tmpfs", "ramfs")
    except OSError:
        return False


def cmd_doctor(args):
    """Check the runtime. One line per check; exit 1 on any FAIL."""
    res = []
    v = sys.version_info
    res.append(("ok" if v >= (3, 9) else "FAIL", "python", f"{v.major}.{v.minor}.{v.micro}"))
    res.append(("ok" if sqlite3.sqlite_version_info >= (3, 24) else "FAIL",
                "sqlite", sqlite3.sqlite_version))
    try:
        import numpy
        res.append(("ok", "numpy", numpy.__version__))
    except ImportError:
        res.append(("WARN", "numpy", "missing: vector search uses slow pure-Python path"))
    try:
        import fastembed
        res.append(("ok", "fastembed", getattr(fastembed, "__version__", "?")))
        fe = True
    except ImportError:
        res.append(("WARN", "fastembed", "missing: keyword-only search (install memorykit[vector])"))
        fe = False
    md = os.path.abspath(MODEL_DIR)
    cached = os.path.isdir(md) and any(os.scandir(md))
    if fe and getattr(args, "fetch_model", False):
        global _embedder_tried
        _embedder_tried = False
        ok = bool(embed_texts(["memorykit doctor"]))
        res.append(("ok" if ok else "FAIL", "model", f"{MODEL} loaded from {md}"
                    if ok else f"could not load {MODEL} (offline and not cached?)"))
        cached = ok
    elif fe:
        res.append(("ok" if cached else "WARN", "model",
                    f"cached in {md}" if cached else f"not cached in {md}; run doctor --fetch-model"))
    if cached and _on_tmpfs(md):
        res.append(("WARN", "model_dir", f"{md} is on tmpfs; it is wiped on reboot"))
    d = os.path.dirname(os.path.abspath(args.db))
    res.append(("ok" if os.access(d if os.path.isdir(d) else os.path.dirname(d), os.W_OK)
                else "FAIL", "db_dir", d))
    if os.path.exists(args.db):
        try:
            c = connect(args.db)
            n = c.execute("SELECT count(*) FROM memory_item").fetchone()[0]
            res.append(("ok", "db", f"{args.db} ({n} rows)"))
            g = graph_counts(c)
            c.close()
            res.append(("ok" if g["edges"] or not g["live"] else "WARN", "graph",
                        f"{g['edges']} edges ({g['auto_links']} auto similar, "
                        f"{g['linked_live']}/{g['live']} live nodes linked), "
                        f"{g['superseded']} superseded ({g['auto_superseded']} auto)"
                        + ("" if g["edges"] or not g["live"] else
                           "; run `link --backfill` to connect this store")))
        except sqlite3.DatabaseError as e:
            res.append(("FAIL", "db", f"{args.db}: {e}"))
    res.append(("ok", "version", VERSION))
    for st, name, detail in res:
        print(f"{st:4} {name}: {detail}")
    return 1 if any(st == "FAIL" for st, _, _ in res) else 0


# ------------------------------------------------- v6: primary memory
#
# 5.x returned recall on stdout and trusted the host to put it in front of
# the model. Hosts that inject a FIXED list of files every turn (AGENTS.md,
# CLAUDE.md, MEMORY.md, ...) never saw it, so agents kept everything in
# MEMORY.md and a host-side compactor trimmed it, the lines they most wanted
# in view included.
#
# v6 writes recall INTO a file the host already injects:
#
#   attach      registers a context file. Every pre-turn rewrites ONE managed
#               block in it (between BLOCK_BEGIN and BLOCK_END): every pinned
#               node, always, then the turn's recall within a char budget.
#               Atomic (temp file + rename, mode and owner kept), never a
#               byte outside the block, idempotent, re-created when someone
#               deletes or truncates it, and no write at all when the markers
#               are unbalanced in a way it cannot prove is its own remnant.
#   pin         first-class pins (memory_item.pinned). Exempt from gc, dedup,
#               merge and quarantine; only an explicit supersede retires one,
#               and the correction inherits the pin.
#   watch-file  mirrors a host memory file unit by unit (line or paragraph),
#               keyed by content hash, every pre-turn. A unit the host trims
#               keeps its node (source_present = 0) and stays recallable.
#               memorykit never asks for, or does, truncation of host files.

BLOCK_BEGIN = "<!-- memorykit:begin v6 -->"
BLOCK_END = "<!-- memorykit:end -->"
_BEGIN_RE = re.compile(rb"<!-- memorykit:begin[^>]*-->")
_END_RE = re.compile(re.escape(BLOCK_END.encode()))
ATTACH_BUDGET = int(os.environ.get("MEMORYKIT_ATTACH_BUDGET", "4000"))
ATTACH_LINE_CHARS = int(os.environ.get("MEMORYKIT_ATTACH_LINE_CHARS", "300"))
PIN_WARN_CHARS = int(os.environ.get("MEMORYKIT_PIN_WARN_CHARS", "8000"))
_UNIT_LEAD = re.compile(r"^\s*(?:[-*+>]|\d+[.)]|#+)\s*")
_SPEAKER_OF = {"user-said": "user", "tool-observed": "tool"}


def _abs(path):
    return os.path.abspath(os.path.expanduser(path))


def _sha1(s):
    import hashlib
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def _norm_unit(t):
    return " ".join((t or "").split())


def _flat(text):
    """One line, and never a marker: rendered text cannot open or close a block.
    A mirrored line's own list bullet is dropped (the block adds its own)."""
    t = " ".join(_body(text).split()).replace("<!--", "&lt;!--")
    return re.sub(r"^[-*+]\s+", "", t)


def _cut(t, n):
    if len(t) <= n:
        return t
    return t[:n].rsplit(" ", 1)[0] + "…"


@contextlib.contextmanager
def _file_lock(real):
    """Serializes block writers on one host file across processes and DBs.
    The lock file lives in the temp dir, never beside the host's files."""
    import tempfile
    try:
        import fcntl
    except ImportError:
        yield
        return
    lp = os.path.join(tempfile.gettempdir(), f"memorykit-attach-{_sha1(real)[:16]}.lock")
    fd = os.open(lp, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


# ------------------------------------------------- v6: watch-file (mirror)

def _skip_spans(data):
    """Byte spans that belong (or may belong) to memorykit's block, so ingest
    never mirrors memorykit's own output back in (echo, failure mode 1)."""
    b = list(_BEGIN_RE.finditer(data))
    e = list(_END_RE.finditer(data))
    if not b and not e:
        return []
    if len(b) == 1 and len(e) == 1 and b[0].start() < e[0].start():
        return [(b[0].start(), e[0].end())]
    if b and not e:
        return [(b[0].start(), len(data))]
    if e and not b:
        return [(0, e[-1].end())]
    lo = min(m.start() for m in b + e)
    hi = max(m.end() for m in b + e)
    if max(m.start() for m in b) > max(m.start() for m in e):
        hi = len(data)
    return [(lo, hi)]


def file_units(data, unit="line"):
    """{hash: unit text} for a host file, block skipped, in file order."""
    for a, z in reversed(_skip_spans(data)):
        data = data[:a] + b"\n" + data[z:]
    text = data.decode("utf-8", errors="replace")
    parts = re.split(r"\n[ \t]*\n", text) if unit == "paragraph" else text.splitlines()
    out = {}
    for p in parts:
        n = _norm_unit(p)
        if len(_UNIT_LEAD.sub("", n)) < 10:
            continue  # blank, heading-only, too short to recall
        if n.startswith("<!--") and n.endswith("-->"):
            continue  # an HTML comment is markup, not memory
        out.setdefault(_sha1(n)[:20], n)
    return out


def unit_lines(data, unit="line"):
    """6.2: {hash: 1-based line} of each unit file_units() yields (the first
    line of a paragraph). The block is blanked, not cut, so numbers match the
    file. Best effort: a unit not found here simply has no line."""
    for a, z in reversed(_skip_spans(data)):
        data = data[:a] + re.sub(rb"[^\n]", b" ", data[a:z]) + data[z:]
    text = data.decode("utf-8", errors="replace")
    out = {}
    if unit == "paragraph":
        pos = 0
        for m in re.finditer(r"\n[ \t]*\n|\Z", text):
            part = text[pos:m.start()]
            lead = len(part) - len(part.lstrip("\n \t"))
            n = _norm_unit(part)
            if n:
                out.setdefault(_sha1(n)[:20], text.count("\n", 0, pos + lead) + 1)
            pos = m.end()
            if m.start() == len(text):
                break
    else:
        for i, p in enumerate(text.splitlines(), 1):
            n = _norm_unit(p)
            if n:
                out.setdefault(_sha1(n)[:20], i)
    return out


def mirror_id(path, h):
    return _sha1(f"mirror\0{path}\0{h}")[:24]


def ingest_file(db_path, path, cfg):
    """Mirror one watched file. New units become nodes (one transaction, one
    batch embed, each logged so reindex rebuilds them); units gone from the
    file are flagged source_present=0, never deleted; units back are flagged
    1 again. Caller holds the writer lock. A missing file changes nothing."""
    real = os.path.realpath(path)
    try:
        with open(real, "rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        return {"missing": True}
    unit = cfg.get("unit", "line")
    return _mirror_apply(db_path, path, file_units(data, unit), cfg,
                         echo_key="v6_block:" + path,
                         default_source="file:" + os.path.basename(path),
                         label=os.path.basename(path), lines=unit_lines(data, unit))


def _mirror_apply(db_path, path, units, cfg, echo_key=None, default_source="",
                  label="", lines=None):
    """The mirror step shared by watch-file and capture-doc: `units` ({hash:
    text}) is the whole current content of `path` (a file path, or
    "doc:<name>" for capture-doc). Caller holds the writer lock."""
    db = connect(db_path)
    try:
        last = (state_get(db, echo_key, "") or "") if echo_key else ""
        echo = {_norm_unit(x) for x in last.splitlines() if len(_norm_unit(x)) > 12}
        have = {r["hash"]: (r["item_id"], r["present"]) for r in db.execute(
            "SELECT hash, item_id, present FROM memory_mirror WHERE path=?", (path,))}
        at = now_iso()
        # A NEW unit that is a line of memorykit's own last block (copied out
        # of it by someone) is not mirrored: that would be memorykit's output
        # coming back in as input. Known units (a pin line the host re-adds)
        # are matched as usual.
        new = [(h, t) for h, t in units.items() if h not in have and t not in echo]
        gone = [h for h, (_, p) in have.items() if p and h not in units]
        back = [h for h, (_, p) in have.items() if not p and h in units]
        prov = cfg.get("provenance") or "agent-said"
        mtype, conf = PROVENANCE[prov]
        src = cfg.get("source") or default_source
        recs = []
        vecs = embed_texts([t[:4000] for _, t in new]) if new else None
        for k, (h, t) in enumerate(new):
            eid = mirror_id(path, h)
            sal = salience_heuristic(t)
            mir = {"path": path, "hash": h}
            if lines and lines.get(h):  # 6.2: file:line provenance for brief
                mir["line"] = lines[h]
                if cfg.get("unit", "line") != "line":
                    mir["unit"] = cfg.get("unit")
            md = {"provenance": prov, "captured_at": at, "turn": "",
                  "salience_reason": "heuristic", "novelty": "mirror",
                  "source": src, "protected": True, "mirror": mir}
            cur = db.execute(
                """INSERT OR IGNORE INTO memory_item
                   (id, created, updated, project, session_key, type, content,
                    salience, confidence, metadata, embedding, status,
                    valid_from, learned_at, last_accessed_at, pinned, source_present)
                   VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, 'confirmed', ?, ?, ?, ?, 1)""",
                (eid, at, at, MIRROR_PROJECT, mtype, f"[turn provenance={prov}]\n{t}",
                 sal, conf, json.dumps(md), json.dumps(vecs[k]) if vecs else None,
                 at, at, at, 0))
            if cur.rowcount:
                recs.append(({"op": "capture", "id": eid, "at": at,
                              "speaker": _SPEAKER_OF.get(prov, "agent"),
                              "provenance": prov, "text": t, "salience": sal,
                              "salience_manual": False, "project": MIRROR_PROJECT,
                              "session": "", "turn": "", "supersedes": [],
                              "supersession_key": "", "parents": [], "protected": True,
                              "novelty": "mirror", "source": src, "quote": {},
                              "pinned": False, "mirror": dict(mir)},
                             f"[mirror {label}] {t}"))
            else:
                db.execute("UPDATE memory_item SET source_present=1 WHERE id=?", (eid,))
            db.execute("INSERT OR REPLACE INTO memory_mirror VALUES (?, ?, ?, 1, ?, ?)",
                       (path, h, eid, at, at))
        for h in gone:
            db.execute("UPDATE memory_mirror SET present=0, last_seen=? WHERE path=? AND hash=?",
                       (at, path, h))
            db.execute("UPDATE memory_item SET source_present=0 WHERE id=?", (have[h][0],))
        for h in back:
            db.execute("UPDATE memory_mirror SET present=1, last_seen=? WHERE path=? AND hash=?",
                       (at, path, h))
            db.execute("UPDATE memory_item SET source_present=1 WHERE id=?", (have[h][0],))
        db.commit()
    finally:
        db.close()
    for rec, disp in recs:
        log_md(db_path, rec, disp)
    if recs:
        graph_link(db_path, [r["id"] for r, _ in recs])  # 6.5
    if gone or back:
        log_md(db_path, {"op": "mirror_state", "at": at, "path": path,
                         "absent": [have[h][0] for h in gone],
                         "present": [have[h][0] for h in back]},
               f"mirror {label}: {len(gone)} trimmed by host (kept), "
               f"{len(back)} back")
    return {"new": len(new), "trimmed": len(gone), "back": len(back),
            "units": len(units), "new_ids": [r["id"] for r, _ in recs],
            "trimmed_ids": [have[h][0] for h in gone]}


# ------------------------------------------------- v6: the managed block

def _attached_paths(db):
    return list((state_get(db, "v6_attach", {}) or {}).keys())


def render_block(db, path, cfg, query, stable=None):
    """The block text for one attached file, and counts. Pure read: rendering
    is not use, so it bumps no access stats (no echo reinforcement).

    6.5 stable mode (cfg["stable"], or stable=True from `hook pre`): the block
    holds only pins and core entries (salience >= ATTACH_CORE_SALIENCE) in a
    fixed order, with no per-turn recall and no timestamps, so its bytes only
    change when that content changes. A host's prompt-prefix cache survives;
    per-turn recall goes to the tail of the prompt instead (see `hook pre`)."""
    if stable is None:
        stable = bool(cfg.get("stable"))
    if stable:
        query = ""
    budget = int(cfg.get("budget") or ATTACH_BUDGET)
    pins = db.execute(
        "SELECT * FROM memory_item WHERE pinned=1 AND status != 'rejected' AND "
        "superseded_by IS NULL ORDER BY learned_at, id").fetchall()
    seen, pin_lines = set(), []
    for r in pins:
        t = _flat(r["content"])
        if t and t not in seen:
            seen.add(t)
            pin_lines.append(f"- {t}")
    skip = {r["id"] for r in pins}
    att = _attached_paths(db)
    if att:
        q = ",".join("?" * len(att))
        # Lines the host already injects (present in an attached file) are
        # not worth a second copy; trimmed ones are exactly what to show.
        skip |= {r[0] for r in db.execute(
            f"SELECT item_id FROM memory_mirror WHERE present=1 AND path IN ({q})", att)}
    query = (query or "").strip()
    if stable:
        cands = db.execute(
            "SELECT * FROM memory_item WHERE status != 'rejected' AND superseded_by IS NULL "
            "AND pinned=0 AND project != 'doc' AND salience >= ? ORDER BY learned_at, id "
            "LIMIT 200", (ATTACH_CORE_SALIENCE,)).fetchall()
    elif query:
        cands = [x[0] for x in expand_hits(db, search_rows(db, query, 60), 60)]
    else:
        live = ("FROM memory_item WHERE status != 'rejected' AND superseded_by IS NULL "
                "AND pinned=0")
        top = db.execute(f"SELECT * {live} ORDER BY salience DESC, learned_at DESC, id "
                         "LIMIT 60").fetchall()
        new = db.execute(f"SELECT * {live} ORDER BY learned_at DESC, id LIMIT 60").fetchall()
        cands, ids = [], set()
        for pair in zip(top, new):
            for r in pair:
                if r["id"] not in ids:
                    ids.add(r["id"])
                    cands.append(r)
    rec_lines, used = [], 0
    for r in cands:
        if r["id"] in skip:
            continue
        if query:
            t = snippet(r["content"], query, ATTACH_LINE_CHARS).replace("<!--", "&lt;!--")
            t = re.sub(r"^[-*+]\s+", "", " ".join(t.split()))
        else:
            t = _cut(_flat(r["content"]), ATTACH_LINE_CHARS)
        if not t or t in seen:
            continue
        tag = short(r["id"])
        if _col(r, "project") == MIRROR_PROJECT and _col(r, "source_present") == 0:
            try:
                mp = json.loads(r["metadata"] or "{}").get("mirror", {}).get("path", "")
            except (ValueError, AttributeError):
                mp = ""
            tag += f", trimmed from {os.path.basename(mp) or 'host file'}"
        line = f"- {t} [mk {tag}]"
        if used + len(line) + 1 > budget:
            continue  # a shorter hit further down may still fit
        rec_lines.append(line)
        used += len(line) + 1
        seen.add(t)
    if stable:
        head = "### Core memory"
        note = ("<!-- memorykit rewrites this block only when pins or core memory change; "
                "edits inside it are discarded. Pin a line with `memorykit pin`. -->")
    else:
        head = "### Recall for this turn" if query else "### Core memory (no query this turn)"
        note = ("<!-- memorykit rewrites this block every turn; edits inside it are "
                "discarded. Pin a line with `memorykit pin`. -->")
    parts = [BLOCK_BEGIN, note,
             "## Memory (memorykit)", "### Pinned"] + (pin_lines or ["- (none)"]) + \
        [head] + (rec_lines or ["- (none)" if stable else "- (nothing relevant)"]) + [BLOCK_END]
    pin_chars = sum(len(x) + 1 for x in pin_lines)
    if pin_chars > PIN_WARN_CHARS:
        print(f"memorykit: {len(pin_lines)} pins take {pin_chars} chars in "
              f"{os.path.basename(path)} (pins are never cut)", file=sys.stderr)
    return "\n".join(parts), {"pins": len(pin_lines), "recall": len(rec_lines),
                              "recall_chars": used, "pin_chars": pin_chars}


def splice_block(data, blk, position, last):
    """New file bytes with `blk` as the one managed block, and what happened.
    Returns (None, "unbalanced") when it cannot prove where its block is."""
    if data is None:
        return blk + b"\n", "created"
    b = list(_BEGIN_RE.finditer(data))
    e = list(_END_RE.finditer(data))
    if len(b) == 1 and len(e) == 1 and b[0].start() < e[0].start():
        return data[:b[0].start()] + blk + data[e[0].end():], "updated"
    if not b and not e:
        if position == "bottom":
            sep = b"" if (not data or data.endswith(b"\n")) else b"\n"
            return data + sep + blk + b"\n", "inserted"
        return blk + b"\n" + data, "inserted"
    lastb = (last or "").encode("utf-8")
    if lastb and len(b) == 1 and not e:
        rem = data[b[0].start():]
        if (lastb + b"\n").startswith(rem):  # cut off at EOF inside our block
            return data[:b[0].start()] + blk + b"\n", "repaired"
    if lastb and len(e) == 1 and not b:
        rem = data[:e[0].end()]
        if lastb.endswith(rem):  # head trimmed into our block
            return blk + data[e[0].end():], "repaired"
    return None, "unbalanced"


def _atomic_replace(real, data, st):
    """Temp file in the same dir, fsync, keep mode and owner, rename, fsync
    the dir. Returns "raced" (and writes nothing) if the file changed since
    it was read, so a host write in that window is not overwritten."""
    import stat as _stat
    import tempfile
    d = os.path.dirname(real) or "."
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(real) + ".mk-", dir=d)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
            if st is not None:
                os.fchmod(fh.fileno(), _stat.S_IMODE(st.st_mode))
                try:
                    os.fchown(fh.fileno(), st.st_uid, st.st_gid)
                except PermissionError:
                    pass  # not ours to give away; mode is still kept
            else:
                os.fchmod(fh.fileno(), 0o644)
        try:
            now = os.stat(real)
        except FileNotFoundError:
            now = None
        if (st is None) != (now is None) or (st is not None and (
                now.st_mtime_ns, now.st_size, now.st_ino) != (
                st.st_mtime_ns, st.st_size, st.st_ino)):
            os.unlink(tmp)
            return "raced"
        os.replace(tmp, real)
        try:
            dfd = os.open(d, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
        return "ok"
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_block(path, blk, position, last):
    """Put `blk` (bytes) in the file at `path`. Status: created, inserted,
    updated, repaired, unchanged, unbalanced, raced."""
    real = os.path.realpath(path)
    with _file_lock(real):
        for _ in range(5):
            try:
                with open(real, "rb") as fh:
                    st = os.fstat(fh.fileno())
                    data = fh.read()
            except FileNotFoundError:
                st, data = None, None
            new, status = splice_block(data, blk, position, last)
            if new is None:
                return status
            if data is not None and new == data:
                return "unchanged"
            if _atomic_replace(real, new, st) == "ok":
                return status
            time.sleep(0.02)
        return "raced"


def remove_block(path):
    """detach: take the block (and the one newline after it) out. Touches
    nothing else; leaves an unbalanced file alone."""
    real = os.path.realpath(path)
    with _file_lock(real):
        for _ in range(5):
            try:
                with open(real, "rb") as fh:
                    st = os.fstat(fh.fileno())
                    data = fh.read()
            except FileNotFoundError:
                return "missing"
            b = list(_BEGIN_RE.finditer(data))
            e = list(_END_RE.finditer(data))
            if not b and not e:
                return "absent"
            if not (len(b) == 1 and len(e) == 1 and b[0].start() < e[0].start()):
                return "unbalanced"
            z = e[0].end()
            if data[z:z + 1] == b"\n":
                z += 1
            if _atomic_replace(real, data[:b[0].start()] + data[z:], st) == "ok":
                return "removed"
            time.sleep(0.02)
        return "raced"


def _render_one(db_path, path, cfg, query, stable=None):
    db = connect(db_path)
    try:
        text, counts = render_block(db, path, cfg, query, stable=stable)
        last = state_get(db, "v6_block:" + path, "")
    finally:
        db.close()
    status = write_block(path, text.encode("utf-8"), cfg.get("position", "top"), last)
    db = connect(db_path)
    try:
        warned = state_get(db, "v6_warn:" + path, None)
        if status in ("unbalanced", "raced"):
            if warned != status:
                state_set(db, "v6_warn:" + path, status)
                db.commit()
                log_md(db_path, {"op": "attach_warn", "at": now_iso(), "path": path,
                                 "status": status},
                       f"attach: {status} markers in {path}; file left untouched")
            print(f"memorykit: {status} memorykit markers in {path}; file left "
                  "untouched (fix or remove the stray marker)", file=sys.stderr)
        else:
            state_set(db, "v6_block:" + path, text)
            if warned:
                state_set(db, "v6_warn:" + path, None)
            prev = state_get(db, "v6_last:" + path, {}) or {}
            if status != "unchanged" or not prev.get("changed_at"):
                prev["changed_at"] = now_iso()
            state_set(db, "v6_last:" + path, {"at": now_iso(), "status": status,
                                              "changed_at": prev["changed_at"],
                                              **({"stable": True} if stable or cfg.get("stable")
                                                 else {}), **counts})
            db.commit()
    finally:
        db.close()
    return status, counts


PIN_PATTERN_GONE = ("--pin-pattern was removed in memorykit 6.1.0; marker-based "
                    "auto-pinning is now the optional adapters/pin_marker.py "
                    "(run it from the host's pre-turn wrapper or cron). "
                    "`pin --text` / `pin ID` pin entries directly.")
_pin_pattern_warned = False


def _warn_pin_pattern(watches):
    """A 6.0.0 store may carry pin_pattern in a watch config. It is ignored
    (pins it already made stay pinned); say so once per run."""
    global _pin_pattern_warned
    old = sorted(p for p, c in watches.items() if isinstance(c, dict) and c.get("pin_pattern"))
    if old and not _pin_pattern_warned:
        _pin_pattern_warned = True
        print(f"memorykit: warning: ignoring pin_pattern stored for {', '.join(old)} "
              "(removed in 6.1.0; existing pins are kept). For marker auto-pinning "
              "use adapters/pin_marker.py; re-run `watch-file FILE` to clear this "
              "warning.", file=sys.stderr)


def v6_turn(db_path, query, render=True):
    """Ingest every watched file, then (render=True) rewrite every attached
    file's block. Never raises: a memory problem must not cost the turn."""
    out = {"ingest": {}, "render": {}}
    try:
        with writer_lock(db_path):
            db = connect(db_path)
            watches = state_get(db, "v6_watch", {}) or {}
            attaches = state_get(db, "v6_attach", {}) or {}
            db.close()
            _warn_pin_pattern(watches)
            for p, cfg in watches.items():
                try:
                    out["ingest"][p] = ingest_file(db_path, p, cfg)
                except Exception as e:
                    print(f"memorykit: watch {p} skipped: {e}", file=sys.stderr)
            if render:
                for p, cfg in attaches.items():
                    try:
                        out["render"][p] = _render_one(db_path, p, cfg, query)
                    except Exception as e:
                        print(f"memorykit: attach {p} skipped: {e}", file=sys.stderr)
    except Exception as e:
        print(f"memorykit: v6 turn skipped: {e}", file=sys.stderr)
    return out


def pinned_lines(db_path):
    db = connect(db_path)
    try:
        rows = db.execute("SELECT id, content FROM memory_item WHERE pinned=1 AND "
                          "status != 'rejected' AND superseded_by IS NULL "
                          "ORDER BY learned_at, id").fetchall()
    finally:
        db.close()
    seen, out = set(), []
    for r in rows:
        t = _flat(r["content"])
        if t not in seen:
            seen.add(t)
            out.append(f"pin {short(r['id'])} {t}")
    return out


# ------------------------------------------------- v6: commands

def _set_reg(db_path, key, path, cfg, op):
    db = connect(db_path)
    reg = state_get(db, key, {}) or {}
    if cfg is None:
        existed = reg.pop(path, None) is not None
    else:
        existed = path in reg
        reg[path] = cfg
    state_set(db, key, reg)
    if cfg is None and key == "v6_attach":
        state_set(db, "v6_block:" + path, None)
    db.commit()
    db.close()
    log_md(db_path, {"op": op, "at": now_iso(), "path": path,
                     **({"cfg": cfg} if cfg is not None else {})}, f"{op} {path}")
    return existed


def _watch_cfg(args):
    prov = getattr(args, "provenance", None) or "agent-said"
    if prov not in PROVENANCE:
        raise ValueError(f"unknown provenance {prov}")
    return {"unit": getattr(args, "unit", "line") or "line",
            "provenance": prov, "source": getattr(args, "source", "") or ""}


def cmd_attach(args):
    if getattr(args, "pin_pattern", None) is not None:
        print(f"ERROR: {PIN_PATTERN_GONE}", file=sys.stderr)
        return 2
    files = [_abs(f) for f in (args.context_file or [])]
    if not files:
        print("ERROR: give --context-file PATH (repeatable)", file=sys.stderr)
        return 2
    try:
        wcfg = _watch_cfg(args) if args.ingest else None
    except (ValueError, re.error) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    for f in files:
        _set_reg(args.db, "v6_attach", f, {"position": args.position,
                                            "budget": args.budget_chars,
                                            **({"stable": True} if getattr(args, "stable", False)
                                               else {})}, "attach")
        if wcfg:
            _set_reg(args.db, "v6_watch", f, wcfg, "watch")
    res = v6_turn(args.db, "")
    for f in files:
        st, c = res["render"].get(f, ("error", {}))
        ing = res["ingest"].get(f)
        print(f"attached {f} position={args.position} budget={args.budget_chars} "
              f"block={st} pins={c.get('pins', 0)}"
              + (f" mirrored={ing.get('units', 0)}" if ing else ""))
    return 0


def cmd_detach(args):
    db = connect(args.db)
    reg = state_get(db, "v6_attach", {}) or {}
    db.close()
    files = list(reg) if args.all else [_abs(f) for f in (args.context_file or [])]
    if not files:
        print("ERROR: give --context-file PATH or --all", file=sys.stderr)
        return 2
    rc = 0
    for f in files:
        st = remove_block(f)
        if st in ("unbalanced", "raced"):
            print(f"memorykit: {st} markers in {f}; block not removed (registration "
                  "dropped anyway)", file=sys.stderr)
            rc = 1
        known = _set_reg(args.db, "v6_attach", f, None, "detach")
        if args.unwatch:
            _set_reg(args.db, "v6_watch", f, None, "unwatch")
        print(f"detached {f} block={st}" + ("" if known else " (was not attached)"))
    return rc


def cmd_watch_file(args):
    if getattr(args, "pin_pattern", None) is not None:
        print(f"ERROR: {PIN_PATTERN_GONE}", file=sys.stderr)
        return 2
    files = [_abs(f) for f in (args.file or [])]
    if not files:
        print("ERROR: give a file to watch", file=sys.stderr)
        return 2
    if args.stop:
        for f in files:
            known = _set_reg(args.db, "v6_watch", f, None, "unwatch")
            print(f"unwatched {f}" + ("" if known else " (was not watched)")
                  + "; its nodes are kept")
        return 0
    try:
        cfg = _watch_cfg(args)
    except (ValueError, re.error) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    try:
        db = connect(args.db)
        known = set(state_get(db, "v6_watch", {}) or {})
        db.close()
    except sqlite3.Error:
        known = set()
    first = [f for f in files if f not in known and os.path.exists(f)]
    if first:  # 6.2: what this corpus cannot answer, once, before its first index
        units, nf = path_units(first)
        coverage_notice(units, "watch-file", nf, unit="file")
    for f in files:
        _set_reg(args.db, "v6_watch", f, cfg, "watch")
    res = v6_turn(args.db, "", render=False)
    for f in files:
        r = res["ingest"].get(f, {})
        if r.get("missing"):
            print(f"watching {f} (missing now; ingested when it appears)")
        else:
            print(f"watching {f} unit={cfg['unit']} units={r.get('units', 0)} "
                  f"new={r.get('new', 0)} trimmed={r.get('trimmed', 0)}")
    return 0


def _pin_set(db_path, eid, on, why=""):
    db = connect(db_path)
    try:
        r = db.execute("SELECT id, status, superseded_by, pinned FROM memory_item "
                       "WHERE id=?", (eid,)).fetchone()
        if not r:
            raise ValueError(f"no entry {eid}")
        if on and r["superseded_by"]:
            raise ValueError(f"{short(eid)} was superseded by "
                             f"{short(r['superseded_by'])}; pin that one")
        at = now_iso()
        restored = 0
        if on and r["status"] == "rejected":
            restored = restore(db, eid, at)  # a pin is a judgment to keep it
        db.execute("UPDATE memory_item SET pinned=?, updated=? WHERE id=?",
                   (1 if on else 0, at, eid))
        db.commit()
    finally:
        db.close()
    if restored:
        log_md(db_path, {"op": "restore", "id": eid, "at": at}, f"restore {short(eid)}")
    log_md(db_path, {"op": "pin" if on else "unpin", "id": eid, "at": at,
                     **({"why": why} if why else {})},
           f"{'pin' if on else 'unpin'} {short(eid)}")
    return bool(r["pinned"]) != on


def cmd_pin(args):
    if args.list:
        lines = pinned_lines(args.db)
        print("\n".join(lines) if lines else "(no pins)")
        return 0
    try:
        if args.text:
            ns = argparse.Namespace(
                db=args.db, speaker=args.speaker, text=args.text, session="", turn="",
                provenance=None, salience=None, supersedes="", supersession_key="",
                parent_ids="", check=False, project="turns", protected=False,
                source=args.source, quote="", quote_source="", no_auto=True,
                pinned=True)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cmd_capture(ns)
            if rc:
                return rc
            m = re.search(r"(?:saved|exists) id=(\w+)", out.getvalue())
            if not m:
                print("ERROR: text too short to pin (10+ chars)", file=sys.stderr)
                return 2
            print(f"pinned {m.group(1)} (new entry)")
            return 0
        if not args.id:
            print("ERROR: give an id or --text", file=sys.stderr)
            return 2
        changed = _pin_set(args.db, args.id, True)
        print(f"pinned {short(args.id)}" + ("" if changed else " (already pinned)"))
        return 0
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2


def cmd_unpin(args):
    try:
        changed = _pin_set(args.db, args.id, False)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    print(f"unpinned {short(args.id)}" + ("" if changed else " (was not pinned)"))
    return 0


# ------------------------------------------------- 6.1: capture-doc
#
# A host whose agent edits a document through a tool (update_doc and the like)
# calls capture-doc with the new full text right before that tool writes it.
# The first capture of a name stores a full snapshot; later ones store a
# unified diff against the previous version, with a fresh snapshot every
# DOC_SNAPSHOT_EVERY versions or whenever the diff would be bigger than the
# text. doc-restore rebuilds any version byte for byte from the DB (or from
# the markdown log alone), checking a sha256 at every step. The doc's lines
# are also mirrored as nodes (like watch-file, under "doc:<name>"), so recall
# finds doc content, and a line a later version removes stays recallable.
# Reported in Miso's week report: summaries alone could not restore a doc.

DOC_SNAPSHOT_EVERY = int(os.environ.get("MEMORYKIT_DOC_SNAPSHOT_EVERY", "20"))
_NO_EOL = "\\ No newline at end of file\n"
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _doc_lines(text):
    """Split on "\\n" only (never \\r, \\x0b, U+2028...), keeping the ends.
    "".join(_doc_lines(t)) == t for every str t."""
    parts = text.split("\n")
    return [x + "\n" for x in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _sha256(text):
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def doc_diff(old, new, name="doc", context=3):
    """A unified diff from old to new (GNU format, including the
    "\\ No newline at end of file" marker), exact for any text."""
    a, b = _doc_lines(old), _doc_lines(new)
    out = [f"--- {name}\n", f"+++ {name}\n"]

    def emit(tag, line):
        out.append(tag + line)
        if not line.endswith("\n"):
            out.append("\n" + _NO_EOL)

    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for group in sm.get_grouped_opcodes(context):
        i1, i2, j1, j2 = group[0][1], group[-1][2], group[0][3], group[-1][4]
        out.append(f"@@ -{i1 + 1 if i2 > i1 else i1},{i2 - i1} "
                   f"+{j1 + 1 if j2 > j1 else j1},{j2 - j1} @@\n")
        for tag, a1, a2, b1, b2 in group:
            if tag == "equal":
                for ln in a[a1:a2]:
                    emit(" ", ln)
                continue
            for ln in a[a1:a2]:
                emit("-", ln)
            for ln in b[b1:b2]:
                emit("+", ln)
    return "".join(out)


def doc_patch(old, diff):
    """Apply a doc_diff to old. Every context and removed line is checked;
    any mismatch raises ValueError (never a silent wrong restore)."""
    a = _doc_lines(old)
    lines = _doc_lines(diff)
    out, pos, i = [], 0, 0
    while i < len(lines) and not lines[i].startswith("@@"):
        i += 1  # the --- / +++ header
    while i < len(lines):
        m = _HUNK_RE.match(lines[i])
        if not m:
            raise ValueError(f"bad hunk header at diff line {i + 1}")
        start, length = int(m.group(1)), int(m.group(2) or 1)
        start = start - 1 if length > 0 else start
        if start < pos or start > len(a):
            raise ValueError(f"hunk out of order at diff line {i + 1}")
        out.extend(a[pos:start])
        pos = start
        i += 1
        while i < len(lines) and not lines[i].startswith("@@"):
            ln = lines[i]
            tag, body = ln[:1], ln[1:]
            if i + 1 < len(lines) and lines[i + 1] == _NO_EOL:
                body = body[:-1]  # the "\n" emit added before the marker
                i += 1
            if tag in (" ", "-"):
                if pos >= len(a) or a[pos] != body:
                    raise ValueError(f"diff does not apply at old line {pos + 1}")
                pos += 1
                if tag == " ":
                    out.append(body)
            elif tag == "+":
                out.append(body)
            else:
                raise ValueError(f"bad diff line {i + 1}")
            i += 1
    out.extend(a[pos:])
    return "".join(out)


def _doc_display(d):
    return (f"doc {d.get('name')} v{d.get('version')} {d.get('kind')} "
            f"({d.get('bytes')} bytes, sha256 {str(d.get('sha256'))[:12]})")


def _doc_content(d, payload):
    # The header is one line the kit writes; the payload follows it exactly.
    name = " ".join(str(d["name"]).split())
    return f"[doc name={name} v={d['version']} kind={d['kind']}]\n{payload}"


def _doc_payload(content):
    return content.split("\n", 1)[1] if "\n" in (content or "") else ""


def _insert_doc_row(db, rec):
    """Insert one version row from its doc_version record. Idempotent by id.
    Used by capture-doc, reindex and repair, so all three build the same row."""
    if db.execute("SELECT 1 FROM memory_item WHERE id=?", (rec["id"],)).fetchone():
        return False
    prov = rec.get("provenance") or "agent-said"
    mtype, conf = PROVENANCE[prov]
    d = {"name": rec["name"], "version": int(rec["version"]), "kind": rec["kind"],
         "base": rec.get("base", ""), "sha256": rec["sha256"],
         "bytes": int(rec.get("bytes", 0))}
    md = {"provenance": prov, "captured_at": rec["at"], "turn": "",
          "salience_reason": "doc", "novelty": "doc", "protected": True, "doc": d}
    if rec.get("source"):
        md["source"] = rec["source"]
    db.execute(
        """INSERT INTO memory_item
           (id, created, updated, project, session_key, type, content,
            salience, confidence, metadata, embedding, status,
            valid_from, learned_at, last_accessed_at, pinned)
           VALUES (?, ?, ?, ?, ?, ?, ?, 5, ?, ?, NULL, 'confirmed', ?, ?, ?, 0)""",
        (rec["id"], rec["at"], rec["at"], DOC_PROJECT, rec.get("session", ""), mtype,
         _doc_content(d, rec["payload"]), conf, json.dumps(md), rec["at"], rec["at"],
         rec["at"]))
    return True


def _doc_record_from_row(r, md):
    d = md["doc"]
    return {"op": "doc_version", "id": r["id"], "at": r["learned_at"],
            "name": d["name"], "version": d["version"], "kind": d["kind"],
            "base": d.get("base", ""), "sha256": d["sha256"], "bytes": d.get("bytes", 0),
            "payload": _doc_payload(r["content"]),
            "speaker": _SPEAKER_OF.get(md.get("provenance"), "agent"),
            "provenance": md.get("provenance", "agent-said"),
            "source": md.get("source", ""), "session": r["session_key"] or ""}


def _doc_versions_db(db, name):
    """[(version, id, kind, payload, sha256, at)] for one doc, oldest first."""
    rows = db.execute(
        "SELECT id, content, metadata, learned_at FROM memory_item WHERE project=? "
        "AND json_extract(metadata, '$.doc.name') = ?", (DOC_PROJECT, name)).fetchall()
    out = []
    for r in rows:
        d = json.loads(r["metadata"])["doc"]
        out.append((int(d["version"]), r["id"], d["kind"], _doc_payload(r["content"]),
                    d["sha256"], r["learned_at"]))
    out.sort()
    return out


def _doc_versions_log(db_path, name, md_dir=""):
    recs, _bad = _scan_log(md_dir or md_dir_for(db_path), quiet=True)
    seen, out = set(), []
    for r, _f, _n in recs:
        if r.get("op") == "doc_version" and r.get("name") == name and r.get("id") not in seen:
            seen.add(r["id"])
            out.append((int(r["version"]), r["id"], r["kind"], r["payload"], r["sha256"],
                        r.get("at", "")))
    out.sort()
    return out


def _doc_rebuild(versions, upto=None):
    """Exact text of version `upto` (default: the newest): the newest snapshot
    at or before it, then each diff after it, sha256-checked at every step."""
    if not versions:
        raise ValueError("no versions")
    vs = [v for v in versions if upto is None or v[0] <= upto]
    if not vs or (upto is not None and vs[-1][0] != upto):
        raise ValueError(f"no version {upto}")
    for k, v in enumerate(vs):
        if v[0] != k + 1:
            raise ValueError(f"version {k + 1} is missing (found v{v[0]})")
    snap = max(k for k, v in enumerate(vs) if v[2] == "snapshot")
    text = vs[snap][3]
    if _sha256(text) != vs[snap][4]:
        raise ValueError(f"snapshot v{vs[snap][0]} fails its sha256")
    for v in vs[snap + 1:]:
        text = doc_patch(text, v[3])
        if _sha256(text) != v[4]:
            raise ValueError(f"v{v[0]} fails its sha256 after the diff")
    return text, vs[-1]


def _doc_name_ok(name):
    name = (name or "").strip()
    if not name or "\n" in name or "\r" in name or len(name) > 200:
        raise ValueError("--name must be one line, 1-200 chars (a stable doc id, "
                         "not a file path)")
    return name


def capture_doc(db_path, name, text, speaker="agent", provenance=None, source="",
                session="", snapshot_every=None, unit="line"):
    """Store a document version before a host's doc-write tool writes it.

    Returns {"id", "name", "version", "kind" ("snapshot"|"diff"|"noop"),
    "noop", "bytes", "sha256", "mirror": {new, trimmed, new_ids, ...}}.
    Identical text to the newest version stores nothing and returns that
    version's id. Raises ValueError on a refused provenance or bad input."""
    name = _doc_name_ok(name)
    if not isinstance(text, str):
        raise ValueError("text must be str")
    text.encode("utf-8")  # raises on lone surrogates: SQLite could not keep them
    provenance = provenance or SPEAKER_PROVENANCE.get(speaker)
    if provenance not in PROVENANCE:
        raise ValueError(f"unknown provenance {provenance}")
    if speaker == "agent" and provenance not in ("agent-said", "agent-inferred"):
        raise ValueError(f"REFUSED: speaker=agent cannot claim provenance={provenance}")
    every = int(snapshot_every or DOC_SNAPSHOT_EVERY)
    if every < 1:
        raise ValueError("snapshot_every must be >= 1")
    if not os.path.exists(db_path):
        init_db_quiet(db_path)
    sha = _sha256(text)
    with writer_lock(db_path):
        db = connect(db_path)
        try:
            vs = _doc_versions_db(db, name)
            if vs and vs[-1][4] == sha:
                last = vs[-1]
                return {"id": last[1], "name": name, "version": last[0], "kind": "noop",
                        "noop": True, "bytes": len(text.encode("utf-8")),
                        "sha256": sha, "mirror": {}}
            version = (vs[-1][0] + 1) if vs else 1
            kind, payload, base = "snapshot", text, ""
            if vs:
                prev, _ = _doc_rebuild(vs)
                last_snap = max(v[0] for v in vs if v[2] == "snapshot")
                diff = doc_diff(prev, text, name)
                if (version - last_snap < every
                        and len(diff.encode("utf-8")) <= len(text.encode("utf-8"))
                        and doc_patch(prev, diff) == text):
                    kind, payload, base = "diff", diff, vs[-1][1]
            rec = {"op": "doc_version", "id": uuid.uuid4().hex[:24], "at": now_iso(),
                   "name": name, "version": version, "kind": kind, "base": base,
                   "sha256": sha, "bytes": len(text.encode("utf-8")), "payload": payload,
                   "speaker": speaker, "provenance": provenance, "source": source or "",
                   "session": session or ""}
            _insert_doc_row(db, rec)
            db.commit()
        finally:
            db.close()
        _crash("doc_after_commit")
        log_md(db_path, rec, _doc_display(rec))
        cfg = {"unit": unit, "provenance": provenance,
               "source": source or "doc:" + name}
        mir = _mirror_apply(db_path, "doc:" + name,
                            file_units(text.encode("utf-8"), unit), cfg,
                            default_source="doc:" + name, label="doc " + name,
                            lines=unit_lines(text.encode("utf-8"), unit))
    return {"id": rec["id"], "name": name, "version": version, "kind": kind,
            "noop": False, "bytes": rec["bytes"], "sha256": sha, "mirror": mir}


def doc_restore(db_path, name, version=None, at_id=None, from_log=False, md_dir=""):
    """Exact text of a doc version, rebuilt from the DB (or the log alone).
    Returns (text, (version, id, kind, payload, sha256, at))."""
    name = _doc_name_ok(name)
    if from_log:
        vs = _doc_versions_log(db_path, name, md_dir)
    else:
        db = connect(db_path)
        try:
            vs = _doc_versions_db(db, name)
        finally:
            db.close()
    if not vs:
        raise ValueError(f"no doc named {name!r}")
    if at_id:
        hit = [v for v in vs if v[1] == at_id or v[1].startswith(at_id)]
        if len(hit) != 1:
            raise ValueError(f"--at {at_id}: {'no' if not hit else 'ambiguous'} version id "
                             f"for {name!r}")
        version = hit[0][0]
    return _doc_rebuild(vs, version)


def cmd_capture_doc(args):
    try:
        if args.file:
            with open(args.file, "rb") as fh:
                data = fh.read()
        else:
            data = sys.stdin.buffer.read()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as e:
            print(f"ERROR: doc text is not UTF-8 ({e})", file=sys.stderr)
            return 2
        if not _doc_known(args.db, args.name):  # 6.2: first index of this doc
            coverage_notice([(text, "doc:" + args.name, "")], f"doc {args.name}", 1,
                            unit="file")
        r = capture_doc(args.db, args.name, text, speaker=args.speaker,
                        provenance=args.provenance, source=args.source,
                        session=args.session, snapshot_every=args.snapshot_every,
                        unit=args.unit)
    except (ValueError, OSError) as e:
        msg = str(e)
        print(msg if msg.startswith("REFUSED") else f"ERROR: {msg}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(r, ensure_ascii=False))
    elif r["noop"]:
        print(f"doc {r['name']} unchanged v{r['version']} id={short(r['id'])}")
    else:
        print(f"doc {r['name']} v{r['version']} {r['kind']} id={short(r['id'])} "
              f"bytes={r['bytes']} lines_new={r['mirror'].get('new', 0)} "
              f"lines_removed={r['mirror'].get('trimmed', 0)}")
    return 0


def cmd_doc_restore(args):
    if not args.from_log and not os.path.exists(args.db):
        print(f"no database at {args.db} (use --from-log to rebuild from the log alone)",
              file=sys.stderr)
        return 1
    try:
        text, v = doc_restore(args.db, args.name, version=args.version, at_id=args.at,
                              from_log=args.from_log, md_dir=args.md_dir)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    data = text.encode("utf-8")
    if args.out:
        tmp = args.out + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, args.out)
        print(f"restored {args.name} v{v[0]} id={short(v[1])} bytes={len(data)} "
              f"sha256={v[4]} -> {args.out}", file=sys.stderr)
    else:
        sys.stdout.flush()
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    return 0


def cmd_doc_list(args):
    db = connect(args.db)
    try:
        rows = db.execute(
            "SELECT json_extract(metadata, '$.doc.name') AS n, "
            "json_extract(metadata, '$.doc.version') AS v, "
            "json_extract(metadata, '$.doc.kind') AS k, "
            "json_extract(metadata, '$.doc.bytes') AS b, "
            "json_extract(metadata, '$.doc.sha256') AS s, id, learned_at "
            "FROM memory_item WHERE project=?", (DOC_PROJECT,)).fetchall()
    finally:
        db.close()
    docs = {}
    for r in rows:
        d = docs.setdefault(r["n"], {"name": r["n"], "versions": 0, "snapshots": 0,
                                     "latest": None})
        d["versions"] += 1
        d["snapshots"] += r["k"] == "snapshot"
        if d["latest"] is None or r["v"] > d["latest"]["version"]:
            d["latest"] = {"version": r["v"], "id": r["id"], "kind": r["k"],
                           "bytes": r["b"], "sha256": r["s"], "at": r["learned_at"]}
    out = sorted(docs.values(), key=lambda d: d["name"])
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    elif not out:
        print("(no docs)")
    else:
        for d in out:
            lt = d["latest"]
            print(f"{d['name']}  v{lt['version']}  versions={d['versions']} "
                  f"snapshots={d['snapshots']} latest={short(lt['id'])} "
                  f"bytes={lt['bytes']} at={lt['at'][:19]}")
    return 0


# ------------------------------------------- 6.2: coverage and brief
#
# Universal plug and play for hosts that can neither inject nor mount files.
# `coverage` says what a corpus CANNOT answer before anyone blames the index;
# `brief` is one read-only shell call that returns ranked source lines with
# file:line refs. Neither writes, repairs, captures, runs upkeep or takes the
# writer lock.

COVERAGE_AUTO = os.environ.get("MEMORYKIT_COVERAGE", "1") != "0"
BRIEF_CHARS = 400
BRIEF_LIMIT = 8
# A vector-only match (no query word in the row) counts as a brief hit only at
# or above this cosine; bge-small scores unrelated English around 0.45-0.6.
BRIEF_MIN_COS = float(os.environ.get("MEMORYKIT_BRIEF_COS", str(CORRELATE_COSINE_MIN)))

_CAP_TOK = re.compile(r"[A-Za-z\u00C0-\u024F][\w'\u2019-]*")
_SENT_END = re.compile(r"[.!?:;\u2026]['\")\]\u201d\u2019]*$")
_MONTHS = ("january february march april may june july august september october "
           "november december jan feb mar apr jun jul aug sep sept oct nov dec").split()
_DAYS = ("monday tuesday wednesday thursday friday saturday sunday "
         "mon tue tues wed thu thur thurs fri sat sun").split()
_NOT_NAMES = STOPWORDS | frozenset(_MONTHS) | frozenset(_DAYS) | frozenset(
    "yes no not ok okay hi hello hey thanks thank please today tomorrow yesterday "
    "tonight note notes todo done fact rule user agent tool none true false null "
    "nothing everything something anything everyone someone nobody let".split())
_DATE_RE = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}"
    r"|\d{1,2}/\d{1,2}/\d{2,4}"
    r"|(?:" + "|".join(_MONTHS) + r")\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?"
    r"|\d{1,2}(?:st|nd|rd|th)?\s+(?:" + "|".join(_MONTHS) + r")\b(?:,?\s+\d{4})?"
    r"|(?:" + "|".join(_DAYS[:7]) + r")"
    r"|(?:19|20)\d{2})\b", re.I)
_QUOTE_RE = re.compile(r'"[^"\n]{3,}"|\u201c[^\u201d\n]{3,}\u201d|(?<!\w)\'[^\'\n]{6,}\'(?!\w)')
_ATTRIB_RE = re.compile(
    r"^\s*(?:[-*+>]\s*)?(?:\*\*|__)?([A-Z][\w.'\u2019-]*(?:\s[A-Z][\w.'\u2019-]*){0,2})"
    r"(?:\*\*|__)?\s*:\s+\S")
_SAID_RE = re.compile(r"\b([A-Z][\w'\u2019-]+)\s+(?:said|says|asked|asks|wrote|writes|"
                      r"replied|replies|told|tells)\b")


def _proper_nouns(line, acc):
    """Capitalized tokens that are not a sentence start and not a function
    word: a cheap, dependency-free stand-in for named entities."""
    toks = list(_CAP_TOK.finditer(line))
    lead = _UNIT_LEAD.match(line)
    start_at = lead.end() if lead else 0
    prev_end = None
    for k, m in enumerate(toks):
        w = m.group(0).strip("'\u2019-")
        gap = line[prev_end:m.start()].strip() if prev_end is not None else ""
        first = k == 0 or m.start() <= start_at
        prev_end = m.end()
        if not w or first or _SENT_END.search(gap):
            continue  # empty, or the first word of a line or sentence
        if not w[0].isupper() or len(w) < 2 or w.lower() in _NOT_NAMES:
            continue
        acc.add(w.lower())


def coverage_stats(units, query="", unit="row"):
    """units: [(text, origin, speaker)] where origin is a file / source name and
    speaker an attributed speaker or "". Returns the coverage dict.
    unit (6.2.2) names what one unit is: "file" for PATHS (one unit per whole
    file, no chunking), "row" for stored DB rows. It only changes wording and
    adds the explicit `unit`/`units` JSON fields; every count is the same."""
    files, sources, speakers, nouns = set(), set(), set(), set()
    nbytes = rows = quoted = dates = lines = 0
    q = (query or "").strip()
    q_exact = q_ci = 0
    q_rows = 0
    ql = q.lower()
    for text, origin, speaker in units:
        text = text or ""
        rows += 1
        nbytes += len(text.encode("utf-8"))
        if origin:
            sources.add(origin)
            if not origin.startswith(("source:", "session:")):
                files.add(origin.split("#", 1)[0])
        if speaker:
            speakers.add(speaker.lower())
        row_quoted = bool(speaker)
        for ln in text.splitlines():
            if not ln.strip():
                continue
            lines += 1
            a = _ATTRIB_RE.match(ln)
            s = _SAID_RE.search(ln)
            if a and a.group(1).lower() not in _NOT_NAMES:
                speakers.add(a.group(1).lower())
            if s and s.group(1).lower() not in _NOT_NAMES:
                speakers.add(s.group(1).lower())
            if _QUOTE_RE.search(ln) or (a and a.group(1).lower() not in _NOT_NAMES) or s:
                quoted += 1
                row_quoted = False  # counted through its lines already
            dates += len(_DATE_RE.findall(ln))
            _proper_nouns(ln, nouns)
        if row_quoted:
            quoted += 1  # a verbatim turn attributed to its speaker by metadata
        if q:
            ce = text.count(q)
            cc = text.lower().count(ql)
            q_exact += ce
            q_ci += cc
            q_rows += 1 if cc else 0
    out = {"files": len(files), "bytes": nbytes, "rows": rows, "lines": lines,
           "proper_nouns": len(nouns), "quoted_lines": quoted, "date_mentions": dates,
           "speakers": len(speakers), "sources": len(sources),
           "unit": unit, "units": rows}  # 6.2.2: rows kept for compatibility
    thin = []
    if not rows or not nbytes:
        thin.append("empty: nothing to recall")
    else:
        if quoted == 0:
            thin.append("0 quoted lines: verbatim recall impossible")
        if len(nouns) <= 2:
            thin.append(f"{len(nouns)} proper noun{'s' if len(nouns) != 1 else ''}: "
                        "names, places and products mostly absent")
        if dates == 0:
            thin.append("0 dates: when-questions unanswerable")
        if not speakers:
            thin.append("no speakers: who-said-what unanswerable")
        if nbytes < 2048:
            thin.append("under 2 KB: very little to search")
    out["thin"] = thin
    out["verdict"] = "thin" if thin else "ok"
    if q:
        out["query"] = {"term": q, "exact": q_exact, "case_insensitive": q_ci,
                        "rows": q_rows, "of_rows": rows,
                        "units": q_rows, "of_units": rows, "unit": unit,
                        "present": bool(q_ci),
                        "status": "present" if q_ci else "absent",
                        "verdict": "absent: the corpus never had it" if not q_ci else
                        "present: if search misses it, ranking is the gap"}
        out["query"]["message"] = query_presence(q, out)
    return out


def query_presence(query, c, ranked=None):
    """6.2.1: the one sentence `brief` and `coverage --query` share to tell
    "absent from the corpus" from "present but unranked". ranked=False is
    brief's no-hit case (search ran and the term did not rank); None is
    coverage, which counts but does not rank."""
    q = c["query"]
    # 6.2.2: name what was counted. Over PATHS a unit is a whole file, so say
    # files; over a store they are stored rows (wording kept from 6.2.1 so
    # brief --db prints exactly what it did).
    noun = "files" if c.get("unit") == "file" else "rows"
    if not q["case_insensitive"]:
        return (f"{query!r} is absent from the corpus "
                f"(0 of {c['rows']} {noun}); the corpus never had it")
    found = (f"{query!r} is in the corpus ({q['case_insensitive']} mentions "
             f"in {q['rows']} {noun})")
    if ranked is False:
        return found + " but did not rank; try `search` or other words"
    return found + "; if search misses it, ranking is the gap"


def _kb(n):
    return f"{n} B" if n < 1024 else (f"{n / 1024:.0f} KB" if n < 1024 * 1024
                                      else f"{n / 1048576:.1f} MB")


def coverage_line(c, label=""):
    """The token-lean one-line (or two-line, with --query) human form."""
    pn = c["proper_nouns"]
    pl = lambda n, w: f"{n} {w}{'s' if n != 1 else ''}"
    if c.get("unit") == "file":
        # 6.2.2: over PATHS one unit is one whole file (no chunks); say so
        # instead of "N rows", which read as chunks.
        counted = f"{pl(c['rows'], 'unit')} (1 per file)"
        qin = "files"
    else:
        counted = pl(c["rows"], "stored row")
        qin = "rows"
    s = (f"{label}{pl(c['files'], 'file')}, {_kb(c['bytes'])}, "
         f"{counted}, {pn} proper noun{'s' if pn != 1 else ''}, "
         f"{c['quoted_lines']} quoted lines, {c['date_mentions']} dates, "
         f"{c['speakers']} speakers, {c['sources']} sources; "
         + ("thin: " + "; ".join(c["thin"]) if c["thin"] else "ok"))
    if "query" in c:
        q = c["query"]
        s += (f"\nquery {q['term']!r}: {q['exact']} exact, {q['case_insensitive']} "
              f"case-insensitive in {q['rows']} {qin} ({q['verdict']})"
              f"\n{q['status']}: {q['message']}")
    return s


def connect_ro(db_path):
    """Read-only connection: no migrate, no WAL switch, no writes possible.
    Falls back to immutable=1 when a read-only WAL open is refused (e.g. no
    -shm and a read-only directory)."""
    from urllib.parse import quote
    p = quote(os.path.abspath(db_path))
    for mode in ("mode=ro", "mode=ro&immutable=1"):
        try:
            db = sqlite3.connect(f"file:{p}?{mode}", uri=True, timeout=10)
            db.row_factory = sqlite3.Row
            db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return db
        except sqlite3.OperationalError:
            continue
    raise sqlite3.OperationalError(f"cannot open {db_path} read-only")


def _row_unit(r):
    """(text, origin, speaker) of one DB row for coverage."""
    try:
        md = json.loads(r["metadata"] or "{}")
    except (json.JSONDecodeError, TypeError):
        md = {}
    mir = md.get("mirror") or {}
    if mir.get("path"):
        origin = mir["path"]
    elif md.get("source"):
        origin = "source:" + str(md["source"])
    else:
        origin = "session:" + str(_col(r, "session_key") or "")
    prov = md.get("provenance", "")
    speaker = ""
    if prov == "user-said" and not mir:
        speaker = str(md.get("source") or "user")  # a verbatim user turn
    if (md.get("quote") or {}).get("text"):
        speaker = speaker or str((md.get("quote") or {}).get("source") or "quote")
    return (_body(r["content"]), origin, speaker)


def db_units(db):
    try:
        return [_row_unit(r) for r in live_rows(db)]
    except sqlite3.OperationalError:
        return []  # not initialized: an empty corpus


def path_units(paths, unit="line"):
    """Source files (or every .md/.txt/.markdown/.jsonl under a directory)."""
    out, files = [], []
    for p in paths:
        p = _abs(p)
        if os.path.isdir(p):
            for root, _, fs in os.walk(p):
                files += [os.path.join(root, f) for f in sorted(fs)
                          if f.lower().endswith((".md", ".txt", ".markdown", ".jsonl"))]
        elif os.path.exists(p):
            files.append(p)
    for f in sorted(set(files)):
        try:
            with open(f, "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        txt = data.decode("utf-8", errors="replace")
        out.append((txt, f, ""))
    return out, len(set(files))


def text_units(texts, origin):
    return [(t, origin, "") for t in texts if t]


def coverage_notice(units, label, nfiles=None, unit="row"):
    """The automatic pre-index print: one stderr line, never stdout, so no
    caller that parses stdout changes. MEMORYKIT_COVERAGE=0 turns it off."""
    if not COVERAGE_AUTO or _REPLAYING:
        return None
    try:
        c = coverage_stats(units, unit=unit)
        if nfiles is not None:
            c["files"] = nfiles
        print("memorykit coverage: " + coverage_line(c, f"{label}: "), file=sys.stderr)
        return c
    except Exception as e:  # a report must never cost an ingest
        print(f"memorykit coverage: skipped ({e})", file=sys.stderr)
        return None


def cmd_coverage(args):
    if args.paths:
        units, nfiles = path_units(args.paths)
        label = "files"
        unit = "file"
    else:
        if not os.path.exists(args.db):
            print(f"no database at {args.db}", file=sys.stderr)
            # 6.2.1: with --query, 1 means "absent", so a missing store is 2
            # (as in brief); plain coverage keeps its 6.2.0 exit 1
            return 2 if (args.query or "").strip() else 1
        db = connect_ro(args.db)
        try:
            units = db_units(db)
        finally:
            db.close()
        nfiles = None
        label = "db"
        unit = "row"
    c = coverage_stats(units, args.query or "", unit=unit)
    if nfiles is not None:
        c["files"] = nfiles
    c["corpus"] = label
    # 6.2.1: --query exits 1 when the term is absent (0 of N rows), 0 when
    # present, so a wrapper branches on $? instead of parsing English. Plain
    # coverage (no --query) always exits 0, as in 6.2.0.
    rc = 1 if "query" in c and not c["query"]["present"] else 0
    if "query" in c:
        c["exit"] = rc
    if args.json:
        print(json.dumps(c, ensure_ascii=False))
    else:
        print(coverage_line(c))
    return rc


def _ref_for(r, file_cache):
    """file:line for rows with a file origin, else source/session#id."""
    try:
        md = json.loads(r["metadata"] or "{}")
    except (json.JSONDecodeError, TypeError):
        md = {}
    mir = md.get("mirror") or {}
    path = mir.get("path") or ""
    if path:
        line = None
        if not path.startswith("doc:"):
            if path not in file_cache:
                try:
                    with open(os.path.realpath(path), "rb") as fh:
                        file_cache[path] = unit_lines(fh.read(), mir.get("unit") or "line")
                except OSError:
                    file_cache[path] = {}
            line = file_cache[path].get(mir.get("hash"))
        line = line or mir.get("line")
        shown = path
        if not path.startswith("doc:"):
            rel = os.path.relpath(path)
            shown = rel if not rel.startswith("..") else path
        return f"{shown}:{line}" if line else shown
    src = str(md.get("source") or (_SPEAKER_OF.get(md.get("provenance", ""), "agent")))
    sess = _col(r, "session_key") or (_col(r, "learned_at") or "")[:10]
    return f"{src}/{sess}#{short(r['id'])}" if sess else f"{src}#{short(r['id'])}"


def _fit_brief(items, query, chars):
    """Shared by both brief modes: items are (ref_fn, content, extra) in rank
    order; returns [(line, ref, snip, extra)] whose lines fit in `chars` in
    total (newline-joined). ref_fn is called lazily, one item at a time."""
    out, used, seen = [], 0, set()
    for ref_fn, content, extra in items:
        ref = ref_fn()
        room = chars - used - (1 if out else 0) - len(ref) - 1
        if room < 24:
            break
        snip = snippet(content, query, min(room, 240))
        if snip in seen:
            continue
        seen.add(snip)
        line = f"{ref} {snip}"
        if len(line) > chars - used - (1 if out else 0):
            line = line[:chars - used - (1 if out else 0) - 1].rstrip() + "…"
        out.append((line, ref, snip, extra))
        used += len(line) + (1 if len(out) > 1 else 0)
    return out


def _brief_db(db_path, query, chars, limit):
    db = connect_ro(db_path)
    try:
        try:
            scored = search_rows(db, query, max(1, limit) * 3, readonly=True)
        except sqlite3.OperationalError:
            scored = []
        qt = set(_tokens(query))
        keep = []
        for r, score, sm in scored:
            body = _body(r["content"])
            lexical = bool(qt & set(_tokens(body))) or query.lower() in body.lower()
            if not lexical and sm < BRIEF_MIN_COS:
                continue
            keep.append((r, score))
            if len(keep) >= limit:
                break
        try:  # 6.5: one hop from the hits that qualified, same line cap
            keep = [(r, s) for r, s, _, _ in expand_hits(
                db, [(r, s, 1.0) for r, s in keep], limit)][:max(1, limit)]
        except sqlite3.OperationalError:
            pass
        # 6.6: overlapping constraints first, tagged (read-only lookup)
        cons = constraint_rows(db, query, readonly=True)[:max(0, CONSTRAINT_MAX)]
        ctag = {c[0]["id"]: c[3] for c in cons}
        if cons:
            keep = [(c[0], float("inf")) for c in cons] + \
                [(r, s) for r, s in keep if r["id"] not in ctag]
            keep = keep[:max(1, limit, len(cons))]
        cache = {}
        fit = _fit_brief((((lambda r=r: _ref_for(r, cache)),
                           (ctag[r["id"]] + " " + _body(r["content"])) if r["id"] in ctag
                           else r["content"], (r, sc))
                          for r, sc in keep), query, chars)
        hits = [{"ref": ref, "text": snip, "id": short(x[0]["id"]),
                 "score": round(x[1], 4) if x[1] != float("inf") else "constraint",
                 "line": ln}
                for ln, ref, snip, x in fit]
        c = None
        if not hits:
            c = coverage_stats(db_units(db), query)
        return hits, c
    finally:
        db.close()


def brief(db_path, query, chars=BRIEF_CHARS, limit=BRIEF_LIMIT):
    """Read-only ranked recall. Returns (lines, hint): lines are
    "<ref> <text>" within `chars` in total; hint is a one-line coverage
    hint when nothing qualified (lines == [])."""
    hits, c = _brief_db(db_path, query, chars, limit)
    lines = [h["line"] for h in hits]
    hint = "" if lines else "no hits: " + query_presence(query, c, ranked=False)
    return lines, hint


def _shown_path(path):
    rel = os.path.relpath(path)
    return rel if not rel.startswith("..") else path


def brief_paths(paths, query, chars=BRIEF_CHARS, limit=BRIEF_LIMIT):
    """6.2.2: brief over files and directories with no store at all. Same
    discovery as `coverage PATHS` (path_units: a named file of any kind; under
    a directory every .md/.txt/.markdown/.jsonl, recursive). Each non-empty
    line is a candidate, ranked in-process by BM25 (keyword only: no model
    load, no DB, no cache, nothing written). A line needs a query word to
    count (a bare substring is "present but did not rank"). Refs are path:line.
    Returns (hits, coverage, nfiles); coverage is set only when hits == []."""
    units, nfiles = path_units(paths)
    qt = _tokens(query)
    cands, docs = [], []
    for text, path, _ in units:
        for n, ln in enumerate(text.splitlines(), 1):
            if not ln.strip() or _looks_like_header(ln):
                continue  # blank, or a kit provenance header (never shown)
            toks = _tokens(ln)
            if not set(qt) & set(toks):
                continue  # as in --db keyword mode: a query word must match
            cands.append((path, n, ln))
            docs.append(toks)
    hits = []
    if cands:
        lex, _ = _bm25(qt, docs)
        order = sorted(range(len(cands)),
                       key=lambda i: (-lex[i], cands[i][0], cands[i][1]))[:max(1, limit)]
        fit = _fit_brief((((lambda i=i: f"{_shown_path(cands[i][0])}:{cands[i][1]}"),
                           cands[i][2], i) for i in order), query, chars)
        hits = [{"ref": ref, "path": cands[i][0], "lineno": cands[i][1], "text": snip,
                 "score": round(lex[i], 4), "line": ln} for ln, ref, snip, i in fit]
    c = None if hits else coverage_stats(units, query, unit="file")
    if c is not None:
        c["files"] = nfiles
    return hits, c, nfiles


def _db_flag_given(argv=None):
    """True when --db was typed on the command line (not just the default)."""
    return any(a == "--db" or a.startswith("--db=") for a in (argv or sys.argv[1:]))


def cmd_brief(args):
    if args.chars < 40:
        print("ERROR: --chars must be at least 40", file=sys.stderr)
        return 2
    paths = list(getattr(args, "paths", None) or [])
    if paths:
        # 6.2.2 rule: PATHS and an explicit --db are two different corpora;
        # refuse rather than guess. (MEMORYKIT_DB alone is only a default and
        # is ignored when PATHS are given.)
        if _db_flag_given():
            print("ERROR: give PATHS or --db, not both (brief PATHS reads files "
                  "with no store; brief with --db reads the store)", file=sys.stderr)
            return 2
        missing = [p for p in paths if not os.path.exists(_abs(p))]
        if missing:
            print("no such file or directory: " + ", ".join(missing), file=sys.stderr)
            return 2
        hits, c, nfiles = brief_paths(paths, args.query, args.chars, args.limit)
        if not nfiles:
            print("no input: no .md/.txt/.markdown/.jsonl files under "
                  + ", ".join(paths), file=sys.stderr)
            return 2
        corpus = "files"
    else:
        if not os.path.exists(args.db):
            print(f"no database at {args.db}", file=sys.stderr)
            return 2
        hits, c = _brief_db(args.db, args.query, args.chars, args.limit)
        nfiles = None
        corpus = "db"
        _qlog(args.db, "brief", args.query, [h["id"] for h in hits], explicit_only=True)
    rc = 0 if hits else 1
    msg = "" if hits else "no hits: " + query_presence(args.query, c, ranked=False)
    if getattr(args, "json", False):
        out = {"query": args.query, "corpus": corpus, "exit": rc,
               "hits": [{k: v for k, v in h.items() if k != "line"} for h in hits]}
        if nfiles is not None:
            out["files"] = nfiles
        if not hits:
            out["status"] = c["query"]["status"]
            out["present"] = c["query"]["present"]
            out["message"] = msg
        print(json.dumps(out, ensure_ascii=False))
        return rc
    if hits:
        print("\n".join(h["line"] for h in hits))
        return 0
    print(msg)
    return 1


def _doc_known(db_path, name):
    if not os.path.exists(db_path):
        return False
    try:
        db = connect_ro(db_path)
        try:
            return bool(db.execute(
                "SELECT 1 FROM memory_item WHERE project=? AND "
                "json_extract(metadata, '$.doc.name') = ? LIMIT 1", (DOC_PROJECT, name)).fetchone())
        finally:
            db.close()
    except sqlite3.Error:
        return False


def cmd_install(args):
    """One step to primary mode: create or upgrade the store, attach the
    context file(s), mirror the memory file(s), then print the two calls the
    host must make every turn."""
    if getattr(args, "pin_pattern", None) is not None:
        print(f"ERROR: {PIN_PATTERN_GONE}", file=sys.stderr)
        return 2
    if not args.primary:
        print("ERROR: only `install --primary` exists (see install.sh for the "
              "program itself)", file=sys.stderr)
        return 2
    if not args.context_file:
        print("ERROR: --primary needs --context-file PATH (a file the host "
              "already injects every turn)", file=sys.stderr)
        return 2
    with contextlib.redirect_stdout(io.StringIO()) as o:
        rc = cmd_upgrade(argparse.Namespace(db=args.db, no_backup=False))
    print(o.getvalue().strip())
    if rc:
        return rc
    watch = args.watch_file if args.watch_file is not None else list(args.context_file)
    if watch:  # mirror first, so the first block already knows the file's lines
        rc = cmd_watch_file(argparse.Namespace(
            db=args.db, file=watch, stop=False, unit=args.unit,
            provenance=None, source=""))
        if rc:
            return rc
    rc = cmd_attach(argparse.Namespace(
        db=args.db, context_file=args.context_file, position=args.position,
        budget_chars=args.budget_chars, ingest=False))
    if rc:
        return rc
    db = os.path.abspath(args.db)
    mk = "memorykit"
    print(f"""
primary mode is set up for {db}. Every turn the host must make two calls:

  1. BEFORE the model sees the turn (before the host reads its context files):
       {mk} --db {db} pre-turn --pins --query "<the user's message>"
     This rewrites the memorykit block in: {", ".join(_abs(f) for f in args.context_file)}
     and prints pins + recall on stdout (use stdout if the host can inject it;
     the file block is there either way).
     Python: memorykit.pre_turn("{db}", user_message, pins=True)

  2. AFTER the model answers:
       printf '%s\\n' '{{"speaker":"user","text":"..."}}' '{{"speaker":"agent","text":"..."}}' \\
         | {mk} --db {db} post-turn --jsonl
     Python: memorykit.post_turn("{db}", [{{"speaker": "user", "text": ...}}, ...])

  Pin what must always be in view:  {mk} --db {db} pin --text "..."  (or pin <id>)
  Undo:                              {mk} --db {db} detach --all --unwatch
""".rstrip())
    return 0


# ------------------------------------------------- 6.5: the graph builds itself
#
# Before 6.5 the store had an edge table and commands that wrote to it
# (`relate`, `correlate`), but nothing ran them, so a store fed only by
# capture, post-turn and watch-file had no edges at all. From 6.5, every
# call that stores a node also connects it, in the same process and the same
# turn (no daemon, no schedule):
#
#   link        the new node gets an undirected `similar` edge (source_id
#               'auto', weight = the similarity) to each of its top-k
#               neighbours above a cutoff: cosine with vectors, token Jaccard
#               without them. Edges are derived data, like the vector cache:
#               not logged, rebuilt by `reindex`, recomputed by `link`.
#   supersede   conservative: only when the new node is a near-restatement
#               of an older one in the same lane (same project, type,
#               provenance and source; very high cosine AND text similarity;
#               not a changed number or negation; not identifier-only
#               differences; never pinned, protected, mirrored or doc rows).
#               The old row is kept: superseded_by plus the reversible
#               quarantine status, with no cascade, and `get` still reads it. Logged as a `supersede` record with auto=true and its
#               scores, so it is auditable, survives reindex, and is undone
#               with `unsupersede` (the pair is then never auto-retired again).
#   recall      search, pre-turn, brief and the attach block take one hop:
#               a neighbour of a hit scores hit x edge weight x EXPAND_DAMP
#               and competes for the same slots and the same token budget.
#               Hop lines say "(via <id>)".
#
# Quarantine by degrees does not walk auto `similar` edges: they are recall
# hints, not provenance.

LINK = os.environ.get("MEMORYKIT_LINK", "1") != "0"
LINK_K = int(os.environ.get("MEMORYKIT_LINK_K", "3"))
LINK_COS = float(os.environ.get("MEMORYKIT_LINK_COS", "0.80"))
LINK_LEX = float(os.environ.get("MEMORYKIT_LINK_LEX", "0.30"))
LINK_LEX_SHARED = int(os.environ.get("MEMORYKIT_LINK_LEX_SHARED", "3"))
AUTO_SUPERSEDE = os.environ.get("MEMORYKIT_AUTO_SUPERSEDE", "1") != "0"
SUPERSEDE_COS = float(os.environ.get("MEMORYKIT_SUPERSEDE_COS", "0.97"))
SUPERSEDE_TXT = float(os.environ.get("MEMORYKIT_SUPERSEDE_TXT", "0.92"))
SUPERSEDE_TXT_KEYWORD = float(os.environ.get("MEMORYKIT_SUPERSEDE_TXT_KEYWORD", "0.97"))
EXPAND = os.environ.get("MEMORYKIT_EXPAND", "1") != "0"
EXPAND_DAMP = float(os.environ.get("MEMORYKIT_EXPAND_DAMP", "0.6"))
ATTACH_CORE_SALIENCE = int(os.environ.get("MEMORYKIT_ATTACH_CORE_SALIENCE", "9"))
LINK_PREDICATE = "similar"
LINK_SOURCE = "auto"
_NO_SUPERSEDE_LANES = (MIRROR_PROJECT, DOC_PROJECT)


def _md_of(row):
    try:
        md = json.loads(row["metadata"] or "{}")
        return md if isinstance(md, dict) else {}
    except (ValueError, TypeError):
        return {}


class _LinkPool:
    """The live nodes a new node can link to, with their vectors (one matrix,
    from the vec_cache when present) and token sets (from the lex_cache)."""

    def __init__(self, db, readonly=False):
        self.rows = list(live_rows(db))
        self.idx = {r["id"]: i for i, r in enumerate(self.rows)}
        self.toks = [set(t) for t in _doc_tokens(db, self.rows, readonly)]
        self._post = None
        self.np = None
        self.mat = self.has = None
        self.vecs = None
        try:
            import numpy as np
            self.np = np
        except ImportError:
            pass
        self._vectors(db, readonly)

    def _vectors(self, db, readonly):
        np = self.np
        if np is None:
            self.vecs = [load_vec(r) for r in self.rows]
            return
        have = _cache_read(db, "SELECT id, v FROM vec_cache", readonly)
        dim = None
        for r in self.rows:
            b = have.get(r["id"])
            if b:
                dim = len(b) // 4
                break
            v = load_vec(r)
            if v:
                dim = len(v)
                break
        if not dim:
            return
        mat = np.zeros((len(self.rows), dim), dtype=np.float32)
        has = np.zeros(len(self.rows), dtype=bool)
        new = []
        for i, r in enumerate(self.rows):
            b = have.get(r["id"])
            if b is not None and len(b) == dim * 4:
                mat[i] = np.frombuffer(b, dtype=np.float32)
                has[i] = True
                continue
            v = load_vec(r)
            if not v or len(v) != dim:
                continue
            a = np.asarray(v, dtype=np.float32)
            nrm = float(np.linalg.norm(a))
            if not nrm:
                continue
            a /= nrm
            mat[i] = a
            has[i] = True
            new.append((r["id"], a.tobytes()))
        if new and not readonly:
            db.executemany("INSERT OR REPLACE INTO vec_cache VALUES (?, ?)", new)
        self.mat, self.has = mat, has

    def _vec_of(self, i):
        if self.np is not None:
            return self.mat[i] if self.has is not None and self.has[i] else None
        return self.vecs[i]

    def candidates(self, i, want):
        """(mode, [(j, score)]) best first, j != i. mode is 'cos' when node i
        has a vector and the pool has vectors, else 'lex' (token Jaccard)."""
        v = self._vec_of(i)
        if v is not None:
            if self.np is not None:
                sims = self.mat @ v
                sims[i] = -1.0
                sims[~self.has] = -1.0
                n = min(want, len(sims))
                top = self.np.argpartition(-sims, n - 1)[:n] if n < len(sims) else \
                    self.np.arange(len(sims))
                out = sorted(((int(j), float(sims[j])) for j in top if sims[j] > 0),
                             key=lambda x: -x[1])
            else:
                out = sorted(((j, cosine(v, w)) for j, w in enumerate(self.vecs)
                              if j != i and w), key=lambda x: -x[1])[:want]
            if out:
                return "cos", out
        return "lex", self._lex(i, want)

    def _lex(self, i, want):
        a = self.toks[i]
        if len(a) < LINK_LEX_SHARED:
            return []
        if self._post is None:
            self._post = {}
            for j, t in enumerate(self.toks):
                for w in t:
                    self._post.setdefault(w, []).append(j)
        cap = max(50, len(self.rows) // 5)  # very common words carry no link
        cnt = {}
        for w in a:
            p = self._post.get(w, ())
            if len(p) > cap:
                continue
            for j in p:
                if j != i:
                    cnt[j] = cnt.get(j, 0) + 1
        best = sorted(cnt.items(), key=lambda x: -x[1])[:max(want * 4, 40)]
        out = []
        for j, _ in best:
            sh = len(a & self.toks[j])
            if sh < LINK_LEX_SHARED:
                continue
            out.append((j, sh / float(len(a | self.toks[j]))))
        out.sort(key=lambda x: -x[1])
        return out[:want]


def restatement(new, old, score, mode):
    """Text similarity when `new` is a near-restatement of the OLDER `old` in
    the same lane, else None. Every gate must pass; see the section notes."""
    if not AUTO_SUPERSEDE:
        return None
    if _col(new, "project") != _col(old, "project") or \
            _col(new, "project") in _NO_SUPERSEDE_LANES:
        return None
    if is_held(new) or is_held(old) or new["type"] != old["type"]:
        return None
    mn, mo = _md_of(new), _md_of(old)
    if mo.get("protected") or mn.get("provenance") != mo.get("provenance"):
        return None
    if (mn.get("source") or "").strip().lower() != (mo.get("source") or "").strip().lower():
        return None
    if new["id"] in (mo.get("supersede_reverted") or []):
        return None
    if (old["learned_at"], old["id"]) >= (new["learned_at"], new["id"]):
        return None
    if mode == "cos" and score < SUPERSEDE_COS:
        return None
    a, b = _body(new["content"]), _body(old["content"])
    if identifier_only_diff(a, b) or value_change(a, b):
        return None
    # Only wording may differ: no number- or id-bearing token, no negation,
    # and at most one content word in ten.
    ta, tb = set(_tokens(a)), set(_tokens(b))
    diff = ta ^ tb
    if any(any(ch.isdigit() for ch in t) for t in diff) or diff & _NEGWORDS:
        return None
    if len(diff) > max(1, len(ta | tb) // 10):
        return None
    txt = difflib.SequenceMatcher(None, _norm_text(a)[:4000], _norm_text(b)[:4000]).ratio()
    if txt < (SUPERSEDE_TXT if mode == "cos" else SUPERSEDE_TXT_KEYWORD):
        return None
    return round(txt, 4)


def _retire_restated(db, old, new, info, at):
    """Retire `old` as restated by `new`: superseded_by plus the reversible
    quarantine status, with NO cascade (what was derived from the old wording
    still stands). The row is kept; `unsupersede --id OLD` undoes it."""
    r = db.execute("SELECT metadata FROM memory_item WHERE id=?", (old,)).fetchone()
    if not r:
        return
    md = _md_of(r)
    md["auto_superseded"] = dict(info, by=new, at=at)
    md["tombstoned_at"] = at
    md["tombstone_reason"] = f"superseded by {new} (auto restatement)"
    db.execute("UPDATE memory_item SET superseded_by=?, status='rejected', metadata=?, updated=?"
               " WHERE id=?", (new, json.dumps(md), at, old))


def _has_link(db, a, b):
    return db.execute(
        "SELECT 1 FROM memory_edge WHERE predicate=? AND ((subject_id=? AND object_id=?)"
        " OR (subject_id=? AND object_id=?)) LIMIT 1",
        (LINK_PREDICATE, a, b, b, a)).fetchone() is not None


def _link_node(db, pool, i, at, k, cos_min, lex_min, supersede, dry, pairs, gone):
    """Link pool node i to its best neighbours; maybe retire one restated
    older node. Returns (edges added, [(old, new, score, txt, mode)])."""
    row = pool.rows[i]
    mode, cands = pool.candidates(i, max(k, 1) + 8)
    floor = cos_min if mode == "cos" else lex_min
    added, sups, n = 0, [], 0
    for j, sc in cands:
        other = pool.rows[j]
        oid = other["id"]
        if oid in gone or oid == row["id"]:
            continue
        if supersede:
            txt = restatement(row, other, sc, mode)
            if txt is not None:
                sups.append((oid, row["id"], round(sc, 4), txt, mode))
                gone.add(oid)
                if not dry:
                    _retire_restated(db, oid, row["id"], {"score": round(sc, 4), "txt": txt,
                                                          "mode": mode}, at)
                continue
        if n >= k or sc < floor:
            continue
        n += 1
        key = frozenset((row["id"], oid))
        exists = (key in pairs) if pairs is not None else _has_link(db, row["id"], oid)
        if exists:
            continue
        if pairs is not None:
            pairs.add(key)
        added += 1
        if not dry:
            db.execute("INSERT INTO memory_edge (id, created, updated, project, subject_id,"
                       " predicate, object_id, source_id, weight) VALUES (?,?,?,?,?,?,?,?,?)",
                       (uuid.uuid4().hex[:24], at, at, "graph", row["id"], LINK_PREDICATE,
                        oid, LINK_SOURCE, round(sc, 4)))
    return added, sups


def _log_auto_supersede(db_path, sups, at):
    for old, new, sc, txt, mode in sups:
        log_md(db_path, {"op": "supersede", "old": old, "new": new, "auto": True,
                         "reason": "restatement", "score": sc, "txt": txt, "mode": mode,
                         "at": at},
               f"auto-supersede {short(old)} -> {short(new)} (restatement, {mode} {sc:.3f}, "
               f"text {txt:.3f}; undo: unsupersede --id {short(old)})")


def graph_link(db_path, ids):
    """Connect freshly stored nodes, inside the call that stored them.
    Idempotent and never raises (a graph problem must not cost the turn)."""
    if _REPLAYING or not ids or not (LINK or AUTO_SUPERSEDE):
        return None
    try:
        with writer_lock(db_path):
            db = connect(db_path)
            try:
                pool = _LinkPool(db)
                at = now_iso()
                edges, sups, gone = 0, [], set()
                for eid in ids:
                    i = pool.idx.get(eid)
                    if i is None or eid in gone:
                        continue
                    e, s = _link_node(db, pool, i, at, LINK_K if LINK else 0, LINK_COS,
                                      LINK_LEX, AUTO_SUPERSEDE, False, None, gone)
                    edges += e
                    sups += s
                db.commit()
            finally:
                db.close()
            _log_auto_supersede(db_path, sups, at)
        return {"edges": edges, "superseded": [(o, n) for o, n, _, _, _ in sups]}
    except Exception as e:
        print(f"memorykit: graph link skipped: {e}", file=sys.stderr)
        return None


def link_backfill(db_path, dry=True, k=None, cos_min=None, lex_min=None, supersede=True,
                  quiet=False):
    """Connect an existing store: every live node, oldest first, through the
    same rules as a fresh capture. Idempotent: a second run adds nothing."""
    k = LINK_K if k is None else k
    cos_min = LINK_COS if cos_min is None else cos_min
    lex_min = LINK_LEX if lex_min is None else lex_min
    supersede = supersede and AUTO_SUPERSEDE
    with writer_lock(db_path):
        db = connect(db_path)
        try:
            pool = _LinkPool(db, readonly=dry)
            pairs = {frozenset((a, b)) for a, b in db.execute(
                "SELECT subject_id, object_id FROM memory_edge WHERE predicate=?",
                (LINK_PREDICATE,))}
            before = len(pairs)
            order = sorted(range(len(pool.rows)),
                           key=lambda i: (pool.rows[i]["learned_at"], pool.rows[i]["id"]))
            at = now_iso()
            edges, sups, gone = 0, [], set()
            modes = {"cos": 0, "lex": 0}
            for i in order:
                if pool.rows[i]["id"] in gone:
                    continue
                modes["cos" if pool._vec_of(i) is not None else "lex"] += 1
                e, s = _link_node(db, pool, i, at, k, cos_min, lex_min, supersede, dry,
                                  pairs, gone)
                edges += e
                sups += s
            if not dry:
                db.commit()
        finally:
            db.close()
        if not dry:
            _log_auto_supersede(db_path, sups, at)
    res = {"nodes": len(pool.rows), "vector_nodes": modes["cos"], "keyword_nodes": modes["lex"],
           "edges_before": before, "edges_added": edges, "superseded": len(sups),
           "supersessions": [{"old": o, "new": n, "score": sc, "txt": t, "mode": m}
                             for o, n, sc, t, m in sups],
           "dry_run": dry, "k": k, "cos": cos_min, "lex": lex_min}
    return res


def cmd_link(args):
    dry = not args.apply or args.dry_run
    res = link_backfill(args.db, dry=dry, k=args.k, cos_min=args.cos, lex_min=args.lex,
                        supersede=not args.no_supersede)
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
        return 0
    verb = "would add" if dry else "added"
    print(f"link{' (dry run)' if dry else ''}: {res['nodes']} live node(s) "
          f"({res['vector_nodes']} vector, {res['keyword_nodes']} keyword); {verb} "
          f"{res['edges_added']} similar edge(s) (had {res['edges_before']}); "
          f"{'would supersede' if dry else 'superseded'} {res['superseded']} restatement(s)")
    db = connect_ro(args.db) if dry else connect(args.db)
    try:
        for s in res["supersessions"]:
            r = db.execute("SELECT content FROM memory_item WHERE id=?", (s["old"],)).fetchone()
            print(f"  {short(s['old'])} -> {short(s['new'])} {s['mode']}={s['score']:.3f} "
                  f"text={s['txt']:.3f}: {_cut(_flat(r['content']) if r else '', 100)}")
    finally:
        db.close()
    if dry:
        print("dry run: pass --apply to write (edges are derived; supersessions are "
              "logged and undone with `unsupersede --id OLD`)")
    return 0


def apply_supersede_record(db, rec):
    """Replay one `supersede` log record. Auto (restatement) supersessions
    retire the old row without a cascade; manual ones and dedup merges
    tombstone it (with cascade) as they always did."""
    if rec.get("auto"):
        _retire_restated(db, rec["old"], rec["new"], {"score": rec.get("score"),
                                                      "txt": rec.get("txt"),
                                                      "mode": rec.get("mode")},
                         rec.get("at") or now_iso())
        return
    db.execute("UPDATE memory_item SET superseded_by=? WHERE id=?", (rec["new"], rec["old"]))
    tombstone(db, rec["old"], f"superseded by {rec['new']}", at=rec.get("at"))


_SUPERSEDE_REASONS = ("superseded by", "supersession key", "dedup merged into", "merged into")


def unsupersede(db, eid, at=None):
    """Put a superseded entry back in recall. Returns the id it was retired
    by. A tombstone caused by the supersession is restored too; the pair is
    remembered so automation never retires it again."""
    at = at or now_iso()
    r = db.execute("SELECT * FROM memory_item WHERE id=?", (eid,)).fetchone()
    if not r:
        raise ValueError(f"no entry {eid}")
    by = r["superseded_by"]
    if not by:
        raise ValueError(f"{short(eid)} is not superseded")
    md = _md_of(r)
    rev = md.setdefault("supersede_reverted", [])
    if by not in rev:
        rev.append(by)
    md.pop("auto_superseded", None)
    db.execute("UPDATE memory_item SET superseded_by=NULL, metadata=?, updated=? WHERE id=?",
               (json.dumps(md), at, eid))
    if r["status"] == "rejected" and str(md.get("tombstone_reason", "")).startswith(
            _SUPERSEDE_REASONS):
        restore(db, eid, at)
    return by


def cmd_unsupersede(args):
    db = connect(args.db)
    at = now_iso()
    try:
        by = unsupersede(db, args.id, at)
        db.commit()
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    log_md(args.db, {"op": "unsupersede", "id": args.id, "was_by": by, "at": at},
           f"unsupersede {short(args.id)} (was superseded by {short(by)})")
    print(f"{short(args.id)} is live again (was superseded by {short(by)})")
    return 0


def expand_hits(db, scored, limit=None, source="", damp=None):
    """One weighted hop. `scored` is search_rows output; returns 4-tuples
    (row, score, sim, via) sorted by score, where via is the id of the hit a
    neighbour was reached from ("" for direct hits). A neighbour scores
    parent x min(1, edge weight) x damp, so it never outranks its parent."""
    out = [(r, s, sm, "") for r, s, sm in scored]
    if not EXPAND or not scored:
        return out
    damp = EXPAND_DAMP if damp is None else damp
    base = scored[:limit] if limit else scored
    have = {r["id"] for r, _, _ in scored}
    cand = {}
    for r, s, _ in base:
        es = db.execute(
            "SELECT object_id, weight FROM memory_edge WHERE subject_id=? AND weight>0 "
            "AND predicate != 'distilled_from' UNION ALL "
            "SELECT subject_id, weight FROM memory_edge WHERE object_id=? AND weight>0 "
            "AND predicate != 'distilled_from'", (r["id"], r["id"])).fetchall()
        for o, w in es:
            if o in have:
                continue
            sc = s * min(1.0, float(w)) * damp
            if sc > cand.get(o, (0.0, ""))[0]:
                cand[o] = (sc, r["id"])
    if not cand:
        return out
    ids = list(cand)
    rows = []
    for i0 in range(0, len(ids), 500):
        chunk = ids[i0:i0 + 500]
        q = ",".join("?" * len(chunk))
        rows += db.execute(
            f"SELECT * FROM memory_item WHERE id IN ({q}) AND status != 'rejected' "
            "AND superseded_by IS NULL AND project != 'doc'", chunk).fetchall()
    if source:
        want = source.strip().lower()
        rows = [r for r in rows if _source_of(r).lower() == want]
    out += [(r, cand[r["id"]][0], 0.0, cand[r["id"]][1]) for r in rows]
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def graph_counts(db):
    q = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    live = ("status != 'rejected' AND superseded_by IS NULL AND project != 'doc'")
    try:
        return {
            "edges": q("SELECT COUNT(*) FROM memory_edge"),
            "auto_links": q("SELECT COUNT(*) FROM memory_edge WHERE predicate=? AND source_id=?",
                            LINK_PREDICATE, LINK_SOURCE),
            "relate_edges": q("SELECT COUNT(*) FROM memory_edge WHERE predicate NOT IN "
                              "('derived_from', 'distilled_from') AND NOT (predicate=? AND "
                              "source_id=?)", LINK_PREDICATE, LINK_SOURCE),
            "system_edges": q("SELECT COUNT(*) FROM memory_edge WHERE predicate IN "
                              "('derived_from', 'distilled_from')"),
            "live": q(f"SELECT COUNT(*) FROM memory_item WHERE {live}"),
            "linked_live": q(f"SELECT COUNT(*) FROM memory_item m WHERE {live} AND EXISTS "
                             "(SELECT 1 FROM memory_edge e WHERE e.predicate=? AND "
                             "(e.subject_id=m.id OR e.object_id=m.id))", LINK_PREDICATE),
            "superseded": q("SELECT COUNT(*) FROM memory_item WHERE superseded_by IS NOT NULL"),
            "auto_superseded": q("SELECT COUNT(*) FROM memory_item WHERE superseded_by IS NOT "
                                 "NULL AND json_extract(metadata, '$.auto_superseded') "
                                 "IS NOT NULL"),
        }
    except sqlite3.OperationalError:
        return {"edges": 0, "auto_links": 0, "relate_edges": 0, "system_edges": 0, "live": 0,
                "linked_live": 0, "superseded": 0, "auto_superseded": 0}


# ------------------------------------------------- 6.5: one host-hook entrypoint
#
# `hook pre` and `hook post` are the whole integration: two short-lived
# commands the host runs inside its own turn. No daemon, no schedule, no
# state outside the store.
#
#   hook pre   stdin: the incoming message (plain text, or a host event as
#              JSON, e.g. Claude Code's UserPromptSubmit). 1) Deferred
#              capture of the previous reply (--previous, or the host's
#              transcript), for hosts with no post hook. 2) Recall for the
#              message, printed for the TAIL of the prompt (next to the
#              user's message), never written into a file the host injects
#              at the top. 3) Attached files are refreshed in stable mode:
#              pins + core only, byte-identical until that content changes,
#              so the host's prompt-prefix cache is not busted every turn.
#              4) Capture of the message itself (after recall, so it never
#              recalls itself).
#   hook post  stdin: the agent's output (or a host Stop event). Captures it
#              and runs the bounded upkeep slice.
#
# A hook never blocks the host: every failure goes to stderr, exit 0.


def _hook_input(raw):
    """(text, event) from a hook's stdin: plain text, or a host's JSON event."""
    s = (raw or "").strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            for k in ("prompt", "message", "text", "output", "last_assistant_message",
                      "response"):
                if isinstance(obj.get(k), str) and obj[k].strip():
                    return obj[k], obj
            return "", obj
    return raw or "", {}


def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content
                         if isinstance(c, dict) and c.get("type") == "text"
                         and isinstance(c.get("text"), str))
    return ""


def transcript_last_reply(path, skip_prompt=""):
    """The agent's last text message in a JSONL transcript (Claude Code's
    format: one {"type": "user"|"assistant", "message": {...}} per line), or
    "" when the newest turn has no reply yet."""
    try:
        with open(os.path.expanduser(path), encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except (OSError, TypeError):
        return ""
    skipped = False
    for ln in reversed(lines):
        try:
            o = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        msg = o.get("message") if isinstance(o.get("message"), dict) else {}
        kind = o.get("type") or msg.get("role")
        text = _content_text(msg.get("content")).strip()
        if kind == "assistant" and text:
            return text
        if kind == "user" and text:
            if not skipped and skip_prompt and " ".join(text.split()) == \
                    " ".join(skip_prompt.split()):
                skipped = True  # the prompt this pre hook is answering
                continue
            return ""  # a user message with no reply after it
    return ""


def _hook_turn(speaker, text, session, source):
    t = {"speaker": speaker, "text": text.strip()}
    if session:
        t["session"] = session
    if source:
        t["source"] = source
    return t


def hook_pre(db_path, message, session="", previous="", user_source="", agent_source="",
             budget=250, limit=6, chars=220, capture=True, upkeep=False):
    """Python form of `hook pre`. Returns the recall lines (a string, maybe
    empty) for the tail of the prompt."""
    if not os.path.exists(db_path):
        init_db_quiet(db_path)
    if capture and len((previous or "").strip()) >= 10:
        post_turn(db_path, [_hook_turn("agent", previous, session, agent_source)],
                  upkeep=upkeep)
    out = pre_turn(db_path, message or "", budget, user_source, limit, chars,
                   stable_attach=True)
    if capture and len((message or "").strip()) >= 10:
        post_turn(db_path, [_hook_turn("user", message, session, user_source)],
                  upkeep=False)
    return out


def hook_post(db_path, output, session="", agent_source="", upkeep=True):
    """Python form of `hook post`. Returns the stored ids."""
    if not os.path.exists(db_path):
        init_db_quiet(db_path)
    if len((output or "").strip()) < 10:
        return []
    return post_turn(db_path, [_hook_turn("agent", output, session, agent_source)],
                     upkeep=upkeep)


RECALL_HEAD = "memorykit recall (ids: `memorykit get --id ID`):"


def format_recall(out, fmt):
    out = (out or "").strip()
    if fmt == "json":
        return json.dumps({"recall": out.splitlines() if out else []}, ensure_ascii=False)
    if not out:
        return ""
    block = f"{RECALL_HEAD}\n{out}"
    if fmt == "claude":
        return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                  "additionalContext": block}},
                          ensure_ascii=False)
    return block


def cmd_hook(args):
    try:
        raw = args.text
        if not raw and not sys.stdin.isatty():
            raw = sys.stdin.read()
        text, ev = _hook_input(raw)
        session = args.session or str(ev.get("session_id") or "")
        tpath = ev.get("transcript_path") or ""
        if args.phase == "pre":
            prev = args.previous
            if not prev and args.previous_file:
                try:
                    with open(args.previous_file, encoding="utf-8", errors="replace") as fh:
                        prev = fh.read()
                except OSError as e:
                    print(f"memorykit: hook pre: {e}", file=sys.stderr)
            if not prev and tpath:
                prev = transcript_last_reply(tpath, skip_prompt=text)
            out = hook_pre(args.db, text, session=session, previous=prev,
                           user_source=args.user_source, agent_source=args.agent_source,
                           budget=args.budget, limit=args.limit, chars=args.chars,
                           capture=not args.no_capture, upkeep=args.upkeep)
            s = format_recall(out, args.format)
            if s:
                print(s)
        else:
            reply = ""
            if isinstance(ev.get("last_assistant_message"), str):
                reply = ev["last_assistant_message"]
            elif tpath:
                reply = transcript_last_reply(tpath)
            elif not ev:
                reply = text
            ids = [] if args.no_capture else hook_post(
                args.db, reply, session=session, agent_source=args.agent_source,
                upkeep=not args.no_upkeep)
            if args.format == "text":
                print(f"stored {len(ids)}")
            elif args.format == "json":
                print(json.dumps({"stored": len(ids), "ids": list(ids)}))
    except Exception as e:  # a memory problem must never block the host's turn
        print(f"memorykit: hook {args.phase} skipped: {e}", file=sys.stderr)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init")
    p.set_defaults(fn=lambda a: init_db(a.db))

    p = sub.add_parser("capture")
    p.add_argument("--speaker", required=True, choices=list(SPEAKER_PROVENANCE))
    p.add_argument("--text", required=True)
    p.add_argument("--session", default="")
    p.add_argument("--turn", default="")
    p.add_argument("--provenance", choices=list(PROVENANCE))
    p.add_argument("--salience", type=int)
    p.add_argument("--supersedes", default="")
    p.add_argument("--supersession-key", default="")
    p.add_argument("--parent-ids", default="")
    p.add_argument("--check", action="store_true")
    p.add_argument("--project", default="turns")
    p.add_argument("--protected", action="store_true",
                   help="exempt from GC and from cascade quarantine")
    p.add_argument("--source", default="",
                   help="who said it (a name or handle); kept apart from provenance")
    p.add_argument("--quote", default="",
                   help="text this turn quotes; stored as metadata, never indexed "
                        "as this speaker's words")
    p.add_argument("--quote-source", default="", help="who the quoted text is from")
    p.add_argument("--no-auto", action="store_true",
                   help="skip the settled-turn distill check for this capture")
    p.add_argument("--json", action="store_true",
                   help="print {id, salience, upkeep} (upkeep: what the inline slice did)")
    p.set_defaults(fn=cmd_capture)

    p = sub.add_parser("search")
    p.add_argument("--query", required=True)
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--chars", type=int, default=SNIPPET_CHARS,
                   help="max chars of each hit, picked around the query words")
    p.add_argument("--budget", type=int, default=0,
                   help="stop once ~N tokens of output are used (0 = no cap)")
    p.add_argument("--verbose", action="store_true",
                   help="show salience, confidence, and score")
    p.add_argument("--source", default="", help="only entries from this speaker")
    p.set_defaults(fn=cmd_search)

    p = sub.add_parser("get")
    p.add_argument("--id", required=True)
    p.add_argument("--with-embedding", action="store_true")
    p.add_argument("--text", action="store_true", help="print only the entry's text")
    p.add_argument("--pretty", action="store_true")
    p.set_defaults(fn=cmd_get)

    p = sub.add_parser("supersede")
    p.add_argument("--old", required=True)
    p.add_argument("--new", required=True)
    p.set_defaults(fn=cmd_supersede)

    p = sub.add_parser("dedup")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(fn=cmd_dedup)

    p = sub.add_parser("gc")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--restore", default="")
    p.add_argument("--eviction-report", action="store_true")
    p.set_defaults(fn=cmd_gc)

    p = sub.add_parser("feedback")
    p.add_argument("--id", required=True)
    p.add_argument("--rating", required=True, choices=["+1", "-1"])
    p.add_argument("--comment", default=None)
    p.set_defaults(fn=cmd_feedback)

    p = sub.add_parser("promote")
    p.add_argument("--id", required=True, help="the note to promote")
    p.add_argument("--evidence", required=True,
                   help="a live user-said or tool-observed entry")
    p.set_defaults(fn=cmd_promote)

    p = sub.add_parser("reindex")
    p.add_argument("--md-dir", default="")
    p.add_argument("--force", action="store_true")
    p.add_argument("--drop-missing", action="store_true",
                   help="with --force: rebuild even if DB rows absent from the log are lost (each is named)")
    p.set_defaults(fn=cmd_reindex)

    p = sub.add_parser("repair", help="heal DB/log drift without dropping rows (dry run by default)")
    p.add_argument("--drift", action="store_true", help="(default and only mode)")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--md-dir", default="")
    p.add_argument("--dedupe-log", action="store_true",
                   help="remove log records that are provable copies of a row "
                        "(same id, row exists, identical text); every id named")
    p.set_defaults(fn=cmd_repair)

    p = sub.add_parser("sleep",
                       help="manual catch-up distill (v5 does this a slice per turn; never required)")
    p.add_argument("--apply", action="store_true", help="default is a dry run")
    p.add_argument("--min-age-hours", type=float, default=0.0,
                   help="only consume turns at least this old")
    p.add_argument("--min-salience", type=int, default=SLEEP_MIN_SALIENCE)
    p.add_argument("--distiller", default="",
                   help="optional command: JSON turns on stdin, {\"text\"} out")
    p.add_argument("--no-sweep", action="store_true")
    p.add_argument("--settled-only", action="store_true",
                   help="only consume turns that have settled (see AUTO)")
    p.set_defaults(fn=cmd_sleep)

    p = sub.add_parser("bench", help="read-only recall check from [query, needle] pairs")
    p.add_argument("--queries", required=True)
    p.add_argument("--k", type=int, default=10)
    p.add_argument("--show-misses", action="store_true")
    p.set_defaults(fn=cmd_bench)

    p = sub.add_parser("health", help="read-only status; exit 1 if anything needs a look")
    p.add_argument("--pretty", action="store_true", help="every field, indented")
    p.set_defaults(fn=cmd_health)

    p = sub.add_parser("pre-turn", help="start of turn: repair, then recall within a budget")
    p.add_argument("--query", default="")
    p.add_argument("--budget", type=int, default=250)
    p.add_argument("--prefer-source", default="",
                   help="reserve up to 2 slots for this speaker (e.g. the user)")
    p.add_argument("--limit", type=int, default=6)
    p.add_argument("--chars", type=int, default=220)
    p.add_argument("--repair", action="store_true",
                   help="run a drift repair this turn (else every MEMORYKIT_REPAIR_EVERY turns; 0 = never)")
    p.add_argument("--no-tail", action="store_true",
                   help="skip the previous-turn tail check (for extra recall calls inside one turn)")
    p.add_argument("--pins", action="store_true",
                   help="v6: print every pinned entry ahead of the hits")
    p.add_argument("--no-attach", action="store_true",
                   help="v6: skip watch-file mirroring and the attached-file block rewrite")
    p.set_defaults(fn=cmd_pre_turn)

    def _watch_opts(p):
        p.add_argument("--unit", choices=["line", "paragraph"], default="line",
                       help="what one mirrored node is (default: a line)")
        p.add_argument("--pin-pattern", default=None, help=argparse.SUPPRESS)  # removed in 6.1.0
        p.add_argument("--provenance", choices=list(PROVENANCE), default=None,
                       help="provenance of mirrored lines (default agent-said)")
        p.add_argument("--source", default="", help="source tag (default file:<name>)")

    p = sub.add_parser("attach", help="v6: keep a managed memory block in a file the host injects")
    p.add_argument("--context-file", action="append", required=True)
    p.add_argument("--position", choices=["top", "bottom"], default="top")
    p.add_argument("--budget-chars", type=int, default=ATTACH_BUDGET,
                   help="cap on the recall part of the block (pins are never cut)")
    p.add_argument("--ingest", action="store_true", help="also watch-file the same file")
    p.add_argument("--stable", action="store_true",
                   help="6.5: block holds pins + core only, rewritten only when they change "
                        "(prompt-cache safe; `hook pre` always renders this way)")
    _watch_opts(p)
    p.set_defaults(fn=cmd_attach)

    p = sub.add_parser("hook", help="6.5: the one host-hook entrypoint (no daemon): "
                                    "`hook pre` / `hook post`, message on stdin")
    p.add_argument("phase", choices=["pre", "post"])
    p.add_argument("--format", choices=["text", "claude", "json"], default="text",
                   help="claude: Claude Code hook JSON (UserPromptSubmit additionalContext)")
    p.add_argument("--text", default="", help="the message/output (default: stdin)")
    p.add_argument("--session", default="", help="session key (default: the host's session_id)")
    p.add_argument("--user-source", default="", help="source tag for the user's turns")
    p.add_argument("--agent-source", default="", help="source tag for the agent's turns")
    p.add_argument("--previous", default="",
                   help="pre: the agent's previous reply, captured now (hosts with no post hook)")
    p.add_argument("--previous-file", default="", help="pre: read the previous reply from a file")
    p.add_argument("--budget", type=int, default=250)
    p.add_argument("--limit", type=int, default=6)
    p.add_argument("--chars", type=int, default=220)
    p.add_argument("--no-capture", action="store_true", help="recall only; store nothing")
    p.add_argument("--upkeep", action="store_true",
                   help="pre: run the upkeep slice here (for hosts with no post hook)")
    p.add_argument("--no-upkeep", action="store_true", help="post: skip the upkeep slice")
    p.set_defaults(fn=cmd_hook)

    p = sub.add_parser("link", help="6.5: connect a store's existing nodes (similar edges + "
                                    "conservative supersession); dry run unless --apply")
    p.add_argument("--backfill", action="store_true", help="(default and only mode)")
    p.add_argument("--apply", action="store_true", help="write (default: dry run)")
    p.add_argument("--dry-run", action="store_true", help="explicit dry run (the default)")
    p.add_argument("--k", type=int, default=None, help=f"links per node (default {LINK_K})")
    p.add_argument("--cos", type=float, default=None,
                   help=f"cosine cutoff (default {LINK_COS})")
    p.add_argument("--lex", type=float, default=None,
                   help=f"keyword-mode Jaccard cutoff (default {LINK_LEX})")
    p.add_argument("--no-supersede", action="store_true",
                   help="links only; no restatement supersession")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_link)

    p = sub.add_parser("unsupersede", help="6.5: undo a supersession (logged; the "
                                           "pair is never auto-superseded again)")
    p.add_argument("--id", required=True, help="the superseded (old) entry")
    p.set_defaults(fn=cmd_unsupersede)

    p = sub.add_parser("detach", help="v6: remove the managed block and the registration")
    p.add_argument("--context-file", action="append")
    p.add_argument("--all", action="store_true")
    p.add_argument("--unwatch", action="store_true", help="also stop mirroring the file")
    p.set_defaults(fn=cmd_detach)

    p = sub.add_parser("watch-file", help="v6: mirror a host memory file, line by line")
    p.add_argument("file", nargs="+")
    p.add_argument("--stop", action="store_true", help="stop mirroring (nodes are kept)")
    _watch_opts(p)
    p.set_defaults(fn=cmd_watch_file)

    p = sub.add_parser("pin", help="v6: always show an entry in the managed block")
    p.add_argument("id", nargs="?", default="")
    p.add_argument("--text", default="", help="capture this text as a new pinned entry")
    p.add_argument("--speaker", default="agent", choices=list(SPEAKER_PROVENANCE))
    p.add_argument("--source", default="")
    p.add_argument("--list", action="store_true")
    p.set_defaults(fn=cmd_pin)

    p = sub.add_parser("unpin", help="v6: stop pinning an entry (it stays in memory)")
    p.add_argument("id")
    p.set_defaults(fn=cmd_unpin)

    p = sub.add_parser("install", help="v6: `install --primary`: attach + watch in one step")
    p.add_argument("--primary", action="store_true")
    p.add_argument("--context-file", action="append", default=[])
    p.add_argument("--watch-file", action="append", default=None,
                   help="files to mirror (default: the context files)")
    p.add_argument("--no-watch", dest="watch_file", action="store_const", const=[],
                   help="attach only, mirror nothing")
    p.add_argument("--position", choices=["top", "bottom"], default="top")
    p.add_argument("--budget-chars", type=int, default=ATTACH_BUDGET)
    p.add_argument("--unit", choices=["line", "paragraph"], default="line")
    p.add_argument("--pin-pattern", default=None, help=argparse.SUPPRESS)  # removed in 6.1.0
    p.set_defaults(fn=cmd_install)

    p = sub.add_parser("capture-doc",
                       help="6.1: store a doc version (snapshot or unified diff) before "
                            "a doc-write tool writes it; text from --file or stdin")
    p.add_argument("--name", required=True, help="stable doc identity (not a file path)")
    p.add_argument("--file", default="", help="read the text from here (default: stdin)")
    p.add_argument("--speaker", default="agent", choices=list(SPEAKER_PROVENANCE))
    p.add_argument("--provenance", choices=list(PROVENANCE))
    p.add_argument("--source", default="", help="who wrote it (default doc:<name>)")
    p.add_argument("--session", default="")
    p.add_argument("--snapshot-every", type=int, default=None,
                   help=f"full snapshot every N versions (default {DOC_SNAPSHOT_EVERY}, "
                        "env MEMORYKIT_DOC_SNAPSHOT_EVERY)")
    p.add_argument("--unit", choices=["line", "paragraph"], default="line",
                   help="what one mirrored, recallable node is")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_capture_doc)

    p = sub.add_parser("doc-restore", help="6.1: rebuild a doc version byte for byte")
    p.add_argument("--name", required=True)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--version", type=int, default=None)
    g.add_argument("--at", default="", help="a version id (or a 6+ char prefix)")
    p.add_argument("--out", default="", help="write here (atomic); default stdout")
    p.add_argument("--from-log", action="store_true",
                   help="rebuild from the markdown log alone, ignoring the DB")
    p.add_argument("--md-dir", default="")
    p.set_defaults(fn=cmd_doc_restore)

    p = sub.add_parser("doc-list", help="6.1: docs stored by capture-doc")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_doc_list)

    p = sub.add_parser("tail", help="next-turn tail check: state and unacknowledged findings")
    p.add_argument("--ack", action="store_true", help="acknowledge (clear) the findings; logged")
    p.set_defaults(fn=cmd_tail)

    p = sub.add_parser("post-turn", help="end of turn: journal, store, one upkeep step")
    p.add_argument("--jsonl", action="store_true",
                   help="read turns as JSON lines on stdin (batch; one model load)")
    p.add_argument("--speaker", default="user", choices=list(SPEAKER_PROVENANCE))
    p.add_argument("--text", default="")
    p.add_argument("--session", default="")
    p.add_argument("--turn", default="")
    p.add_argument("--source", default="")
    p.add_argument("--provenance", choices=list(PROVENANCE))
    p.add_argument("--salience", type=int)
    p.add_argument("--supersedes", default="")
    p.add_argument("--supersession-key", default="")
    p.add_argument("--parent-ids", default="")
    p.add_argument("--quote", default="")
    p.add_argument("--protected", action="store_true")
    p.add_argument("--no-upkeep", action="store_true")
    p.add_argument("--json", action="store_true",
                   help="print {stored, ids, upkeep} (upkeep: what the inline slice did)")
    p.set_defaults(fn=cmd_post_turn)

    p = sub.add_parser("upkeep", help="run N bounded upkeep steps now (never required)")
    p.add_argument("--steps", type=int, default=1)
    p.add_argument("--no-repair", action="store_true", help="skip the DB/log drift repair")
    p.set_defaults(fn=cmd_upkeep)

    p = sub.add_parser("upgrade", help="migrate an existing DB in place (backs up first)")
    p.add_argument("--no-backup", action="store_true")
    p.set_defaults(fn=cmd_upgrade)

    p = sub.add_parser("end-session", help="optional: let a session's turns settle now")
    p.add_argument("--session", required=True)
    p.set_defaults(fn=cmd_end_session)

    p = sub.add_parser("backfill")
    p.set_defaults(fn=cmd_backfill)

    p = sub.add_parser("correlate")
    p.add_argument("--markdown", required=True)
    p.set_defaults(fn=cmd_correlate)

    p = sub.add_parser("relate", help="add/update/remove a weighted edge")
    p.add_argument("--a", required=True)
    p.add_argument("--b", required=True)
    p.add_argument("--predicate", default="related",
                   help="any word except derived_from/distilled_from (e.g. supports, contradicts)")
    p.add_argument("--weight", type=float, default=1.0, help="0 removes the edge")
    p.set_defaults(fn=cmd_relate)

    p = sub.add_parser("weigh", help="set a node's weight (salience 1-10)")
    p.add_argument("--id", required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--salience", type=int)
    g.add_argument("--delta", type=int)
    p.set_defaults(fn=cmd_weigh)

    p = sub.add_parser("merge", help="fold entries into one (reversible)")
    p.add_argument("--keep", required=True)
    p.add_argument("--drop", required=True, help="id[,id...]")
    p.set_defaults(fn=cmd_merge)

    p = sub.add_parser("quarantine", help="quarantine by degrees of separation")
    p.add_argument("--id", default="")
    p.add_argument("--degrees", type=int, default=0)
    p.add_argument("--reason", default="")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--scan", action="store_true", help="list conflict/duplicate/overlap pairs")
    p.add_argument("--restore", default="", help="undo a quarantine by its root id")
    p.set_defaults(fn=cmd_quarantine)

    p = sub.add_parser("doctor", help="check python, sqlite, deps, model cache")
    p.add_argument("--fetch-model", action="store_true", help="download/load the model now")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("coverage", help="6.2: what a corpus cannot answer (read-only)")
    p.add_argument("paths", nargs="*", help="source files or dirs; none = the DB's live rows")
    p.add_argument("--query", default="", help="does this term appear in the corpus at all "
                                               "(exit 0 present, 1 absent, 2 no database)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_coverage)

    p = sub.add_parser("brief", help="6.2: read-only ranked source lines with refs, "
                                     "one shell call, no attach/install needed; "
                                     "6.2.2: PATHS reads files with no store")
    p.add_argument("paths", nargs="*", help="6.2.2: files or dirs to read instead of the "
                                            "store (refs are path:line); not with --db")
    p.add_argument("--query", required=True)
    p.add_argument("--chars", type=int, default=BRIEF_CHARS, help="max output chars (400)")
    p.add_argument("--limit", type=int, default=BRIEF_LIMIT, help="max lines (8)")
    p.add_argument("--json", action="store_true", help="6.2.2: {query, corpus, exit, hits, ...}")
    p.set_defaults(fn=cmd_brief)

    p = sub.add_parser("entity", help="6.6: names, aliases and links (employer -> address "
                                      "-> site -> parent); recall expands across links")
    p.add_argument("action", choices=["add", "link", "unlink", "unalias", "rm", "list",
                                      "show", "expand"])
    p.add_argument("names", nargs="*", help="add/rm/show/unalias: NAME; link/unlink: A B")
    p.add_argument("--alias", action="append", help="another name for it (repeatable)")
    p.add_argument("--link", action="append", help="link to this entity, created if new "
                                                   "(repeatable)")
    p.add_argument("--kind", default="", help="free label: employer, place, site, company...")
    p.add_argument("--note", default="")
    p.add_argument("--query", default="", help="expand: the text to match")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_entity)

    p = sub.add_parser("constraint", help="6.6: mark a row as a standing user rule: held "
                                          "like a pin, ranked above chatter, surfaced first "
                                          "when a query overlaps its scope")
    p.add_argument("id", nargs="?", default="")
    p.add_argument("--scope", action="append", help="an entity name or a plain phrase "
                                                    "(repeatable; added to any existing scope)")
    p.add_argument("--replace-scope", action="store_true", help="replace the scope instead")
    p.add_argument("--expires", default=None, help="YYYY-MM-DD (end of that day, local) or an "
                   "ISO datetime; past it the rule shows as STALE, never dropped; '' clears")
    p.add_argument("--note", default=None)
    p.add_argument("--pin", action="store_true", help="also pin it (the attach block shows it)")
    p.add_argument("--clear", action="store_true", help="end the constraint (the row stays)")
    p.add_argument("--list", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_constraint)

    p = sub.add_parser("query-log", help="6.6: read the recall query log (search / pre-turn)")
    p.add_argument("--tail", type=int, default=20, help="last N matching entries (0 = all)")
    p.add_argument("--grep", default="", help="only queries containing this text")
    p.add_argument("--id", default="", help="only queries that returned this id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_query_log)

    p = sub.add_parser("version")
    p.set_defaults(fn=lambda a: print(VERSION) or 0)

    args = ap.parse_args()
    if args.cmd in STRICT_READ_CMDS:
        return args.fn(args)  # 6.2: no migrate, no id expansion, no lock, no writes
    if args.cmd not in ("init", "reindex", "doctor", "version", "upgrade",
                        "pre-turn", "post-turn", "install", "capture-doc",
                        "doc-restore", "hook") and not os.path.exists(args.db):
        print(f"no database at {args.db} — run `init` first", file=sys.stderr)
        return 1
    if not _REPLAYING and os.path.exists(args.db) and args.cmd not in ("upgrade", "install"):
        try:
            _expand_ids(args)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
    if args.cmd in READ_ONLY_CMDS or args.cmd in ("init", "pre-turn", "post-turn", "upkeep",
                                                  "hook"):
        return args.fn(args)  # read-only, or locks its own write sections
    with writer_lock(args.db):
        return args.fn(args)


STRICT_READ_CMDS = ("brief", "coverage")
READ_ONLY_CMDS = ("get", "health", "bench", "doctor", "version", "correlate",
                  "doc-restore", "doc-list", "query-log")
SHORT_ID = int(os.environ.get("MEMORYKIT_SHORT_ID", "10"))


def short(eid):
    """Ids are printed short (10 hex chars by default) to save tokens; any
    unique prefix of 6+ chars is accepted wherever an id is taken."""
    return eid[:SHORT_ID] if SHORT_ID else eid


def resolve_id(db, ref):
    ref = (ref or "").strip()
    if not ref or len(ref) >= 24:
        return ref
    if len(ref) < 6:
        raise ValueError(f"id prefix {ref!r} too short (need 6+ chars)")
    m = [r[0] for r in db.execute(
        "SELECT id FROM memory_item WHERE id LIKE ? LIMIT 2", (ref + "%",))]
    if len(m) > 1:
        raise ValueError(f"id prefix {ref!r} is ambiguous; give more chars")
    return m[0] if m else ref


def _expand_ids(args):
    db = connect(args.db)
    try:
        for f in ("id", "old", "new", "restore", "keep", "a", "b"):
            if isinstance(getattr(args, f, None), str) and getattr(args, f):
                setattr(args, f, resolve_id(db, getattr(args, f)))
        for f in ("supersedes", "parent_ids", "drop"):
            v = getattr(args, f, None)
            if isinstance(v, str) and v:
                setattr(args, f, ",".join(resolve_id(db, x)
                                          for x in v.split(",") if x.strip()))
    except sqlite3.OperationalError:
        pass  # not initialized yet
    finally:
        db.close()


def _entry():
    """console_scripts entry point (pip install / pyproject)."""
    sys.exit(main())


if __name__ == "__main__":
    sys.exit(main())
