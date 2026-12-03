-- memorykit schema — the vector-memory map index.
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
