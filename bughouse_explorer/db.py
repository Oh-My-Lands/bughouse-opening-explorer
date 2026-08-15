"""Schema and write helpers for the unified bughouse database.

One SQLite file now holds both layers of the pipeline:

* **Raw store** (written by ``download``): ``games`` — one row per board, keyed by chess.com's
  ``uuid`` (so downloading several usernames dedups shared games for free) — and ``archives``,
  the resume ledger (one row per ``(username, year, month)``; ``complete`` months are never
  re-fetched). ``games`` keeps only the fields the index actually consumes plus chess.com's
  compact ``tcn`` move encoding; the indexer decodes ``tcn`` on the fly (no redundant decoded
  copy is stored). Which months a player has are tracked in ``archives``, not on ``games``.
* **Derived index** (written by ``index``): ``positions``, ``moves``, ``game_facts``,
  ``games_meta`` — the per-game position graph the query server aggregates live. ``index`` reads
  ``games`` from the same file, so there is no separate ``games.db``.

The ``meta(key, value)`` table is shared: the raw layer stores ``schema_version``; the index
stores ``max_ply`` and ``root_id``. The keys never collide.

Why the two extra indexes vs. the old standalone explorer.db:

* ``idx_positions_fen_hash`` — incremental indexing must look up a position across runs (the
  full-rebuild indexer kept the whole ``fen -> id`` map in RAM and never needed an on-disk index).
  We index an 8-byte :func:`fen_hash` rather than the ~70-byte FEN text — a ~6x smaller index —
  and verify the FEN on the (vanishingly rare) hash hit.
* ``idx_games_meta_uuid`` — to find which raw ``games`` have not been indexed yet.
"""

import hashlib
import os
import sqlite3
import time

# Bumped from "5": ``moves`` is WITHOUT ROWID, dropping the autoindex that duplicated its key (see
# _MOVES_DDL). ("5" keyed move_agg by rating bucket, so the precomputed lookup serves every stop of
# the rating slider instead of only the floor; "4" resolved positions by an indexed 8-byte fen_hash
# instead of a UNIQUE index over the FEN text; "3" trimmed the raw ``games`` table.)
SCHEMA_VERSION = "6"

# The rating slider's grid. RATING_FLOOR is also the mean rating the explorer treats as "any":
# games below it are excluded everywhere, including from move_agg. The frontend does not hardcode
# these — it reads them back from /api/meta (see MOVE_AGG_GRID), so the slider's stops always match
# the grid the aggregate on disk was actually built with.
RATING_FLOOR = 1000
RATING_CEIL = 3000
RATING_STEP = 50

# move_agg buckets each fact by mean rating, one bucket per slider stop, so "mean >= X" is the sum
# of the buckets at or above X's. Bucket i covers [FLOOR + STEP*i, FLOOR + STEP*(i+1)) and the top
# bucket absorbs everything at or above RATING_CEIL. Because the bucket edges *are* the slider
# stops, that suffix sum is exact at every stop.
RATING_BUCKET_MAX = (RATING_CEIL - RATING_FLOOR) // RATING_STEP  # top, absorbing bucket

# SQL for a game_facts row's bucket, from its integer ``rating_sum`` (white + black). Deliberately
# integer-only: the mean is rating_sum/2, which is a half for an odd sum, so dividing the *sum* by
# twice the step keeps floats — and their rounding — out of the key entirely. Never negative: the
# ``rating_sum >= 2 * RATING_FLOOR`` guard in indexer._AGG_SELECT bounds it from below.
RATING_BUCKET_SQL = (
    f"MIN({RATING_BUCKET_MAX}, (rating_sum - {2 * RATING_FLOOR}) / {2 * RATING_STEP})"
)

# --- meta keys the index layer owns ----------------------------------------
# Highest games_meta.game_id already folded into move_agg, so an incremental pass knows where to
# resume (see indexer.update_move_agg).
MOVE_AGG_WATERMARK = "move_agg_through"
# The rating grid move_agg on disk was built with. Stored so a change to the constants above is
# detected rather than remembered: indexer.index compares it and rebuilds the aggregate on a
# mismatch, and the frontend reads it back to lay out a slider whose stops match the buckets.
MOVE_AGG_GRID = "move_agg_grid"


def rating_grid():
    """The current bucket grid, as the string stored under MOVE_AGG_GRID."""
    return f"{RATING_FLOOR}/{RATING_CEIL}/{RATING_STEP}"


def rating_bucket(rmin):
    """Lowest bucket holding only games with mean rating >= ``rmin``, or None if ``rmin`` is
    off the bucket grid.

    The server maps a slider position to a bucket and sums move_agg from it upward. A threshold
    between two stops (e.g. 2470) cuts through the middle of a bucket, so no sum of whole buckets
    can answer it: return None and let the caller fall back to live aggregation rather than
    silently rounding to a different question than the one the API was asked.
    """
    if rmin <= RATING_FLOOR:
        return 0
    steps = (rmin - RATING_FLOOR) / RATING_STEP
    if steps != int(steps) or steps > RATING_BUCKET_MAX:
        return None
    return int(steps)


def fen_hash(fen):
    """Stable 64-bit signed hash of a position FEN — the on-disk position lookup key.

    Must be deterministic across processes (unlike the salted built-in ``hash``) so an incremental
    build can find positions written by an earlier run. Collisions are astronomically unlikely over
    ~21M positions and harmless anyway: the indexer verifies the FEN text on every hash hit.
    """
    return int.from_bytes(
        hashlib.blake2b(fen.encode(), digest_size=8).digest(), "big", signed=True
    )

# --- raw store (downloaded games + resume ledger) --------------------------
# ``games`` carries only what the downloader needs to dedup (uuid) and what the indexer reads:
# the player/result/rating fields, the few columns copied into games_meta (url, time_control,
# end_time), and chess.com's compact ``tcn`` move encoding (decoded on the fly when indexing).
# No indexes: nothing queries this table by anything but its uuid PK / rowid.
_RAW_SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    uuid           TEXT PRIMARY KEY,
    end_time       INTEGER,
    time_control   TEXT,
    white_username TEXT,
    white_rating   INTEGER,
    white_result   TEXT,
    black_username TEXT,
    black_rating   INTEGER,
    black_result   TEXT,
    tcn            TEXT,
    url            TEXT
);

CREATE TABLE IF NOT EXISTS archives (
    username   TEXT,
    year       INTEGER,
    month      INTEGER,
    status     TEXT,
    game_count INTEGER,
    fetched_at INTEGER,
    PRIMARY KEY (username, year, month)
);
"""

# --- derived index (position graph) ----------------------------------------
# The edge table, as a template so :func:`migrate_moves` builds its replacement from this one
# definition rather than a copy that could drift from it.
#
# WITHOUT ROWID for the same reason as move_agg below, and it applies more cleanly here: the key
# (parent_id, move_id) is a large share of the row, and as an ordinary table SQLite stored it
# twice -- 0.98 GB of rows plus a 0.55 GB sqlite_autoindex holding nothing but that same key.
# `moves` has no secondary index, so nothing depends on a rowid and folding the two b-trees into
# one is pure gain: the space comes back, and the server's per-move join (`_MOVES_TAIL`, which
# joins on exactly this PK) becomes a single clustered seek instead of an index probe followed by
# a table fetch.
_MOVES_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
    parent_id  INTEGER NOT NULL,
    move_id    TEXT    NOT NULL,
    san        TEXT    NOT NULL,
    from_sq    TEXT,              -- null for drops
    to_sq      TEXT    NOT NULL,
    drop_piece TEXT,              -- null for non-drops
    child_id   INTEGER NOT NULL,
    PRIMARY KEY (parent_id, move_id)
) WITHOUT ROWID;
"""

_INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    id       INTEGER PRIMARY KEY,
    fen      TEXT    NOT NULL,
    fen_hash INTEGER NOT NULL   -- db.fen_hash(fen); the across-run lookup key (see below)
);
-- Lets an incremental run resolve an existing position by FEN (the in-memory fen->id cache only
-- holds positions touched in the current run) without indexing the full ~70-byte FEN string: we
-- index the 8-byte hash and verify the FEN text on a hit. NOT unique -- hash collisions are
-- allowed; FEN uniqueness is upheld by the indexer (its id cache + verified lookup never insert a
-- FEN twice), not by this index.
CREATE INDEX IF NOT EXISTS idx_positions_fen_hash ON positions(fen_hash);
""" + _MOVES_DDL.format(table="moves") + """
CREATE TABLE IF NOT EXISTS game_facts (
    parent_id       INTEGER NOT NULL,
    move_id         TEXT    NOT NULL,
    game_id         INTEGER NOT NULL,
    outcome         INTEGER NOT NULL,   -- denormalized from games_meta so the common (no-username)
                                        -- path can aggregate win/draw/loss without joining games_meta
    rating_sum      INTEGER NOT NULL,   -- white_rating + black_rating, for the rating filter
    -- One fact per (position, move) a game played: a game that revisits a position (repetition)
    -- and plays a different move from it contributes one fact per distinct move, so every
    -- continuation actually played stays visible in the explorer.
    PRIMARY KEY (parent_id, move_id, game_id),
    CHECK (outcome IN (0, 1, 2))
);
-- Reverse lookup from a game to its facts. Lets username-filtered queries drive from a player's
-- games (few) instead of scanning every game at a busy position (~1.3M near the opening root);
-- server.MOVES_USER_SQL forces that join order with CROSS JOIN.
CREATE INDEX IF NOT EXISTS idx_facts_game ON game_facts(game_id, parent_id);

CREATE TABLE IF NOT EXISTS games_meta (
    game_id         INTEGER PRIMARY KEY,
    uuid            TEXT    NOT NULL,
    white_username  TEXT    NOT NULL,
    white_rating    INTEGER NOT NULL,
    black_username  TEXT    NOT NULL,
    black_rating    INTEGER NOT NULL,
    outcome         INTEGER NOT NULL,   -- 0 = white win, 1 = black win, 2 = draw.
    url             TEXT    NOT NULL,
    time_control    TEXT    NOT NULL,
    end_time        INTEGER NOT NULL,
    CHECK (outcome IN (0, 1, 2))
);
CREATE INDEX IF NOT EXISTS idx_meta_white ON games_meta(white_username);
CREATE INDEX IF NOT EXISTS idx_meta_black ON games_meta(black_username);
-- Lets an incremental run skip games that are already indexed (anti-join on games.uuid).
CREATE UNIQUE INDEX IF NOT EXISTS idx_games_meta_uuid ON games_meta(uuid);

-- Precomputed per-move aggregate, split by mean-rating bucket (see BUCKET_SQL), so any position of
-- the rating slider is a keyed lookup — sum the buckets at or above it — instead of re-aggregating
-- ~1.3M game_facts rows on every hit. Bucketing costs ~11% more rows than a single-threshold
-- summary: ratings cluster, so most edges occupy only one or two buckets.
-- Updated incrementally after each index pass (indexer.update_move_agg); the meta key
-- 'move_agg_through' records how far it has folded in.
-- WITHOUT ROWID because the key is bigger than the payload: as an ordinary table this was 0.59 GB
-- of rows plus a 0.57 GB sqlite_autoindex storing the very same key. Clustering on the PK folds
-- those into one b-tree, so even with the extra bucket rows the table gets *smaller*, and the
-- server's ``WHERE parent_id = :pid`` is one contiguous range scan rather than index-then-fetch.
-- Column order matters: parent_id first makes that seek a prefix match, and it is also the order
-- the rebuild's GROUP BY emits, so the load is a sequential append with no page splits.
CREATE TABLE IF NOT EXISTS move_agg (
    parent_id   INTEGER NOT NULL,
    move_id     TEXT    NOT NULL,
    bucket      INTEGER NOT NULL,   -- mean-rating bucket, 0 = RATING_FLOOR (see rating_bucket)
    n           INTEGER NOT NULL,
    white_wins  INTEGER NOT NULL,
    black_wins  INTEGER NOT NULL,
    draws       INTEGER NOT NULL,
    PRIMARY KEY (parent_id, move_id, bucket)
) WITHOUT ROWID;
"""

_META_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

# Names of the derived tables, so ``index --rebuild`` can drop exactly the index layer and leave
# the raw store untouched. Order: children before the positions they reference (cosmetic; we drop
# by name, there are no FKs).
INDEX_TABLES = ["move_agg", "game_facts", "games_meta", "moves", "positions"]

_GAME_COLUMNS = [
    "uuid", "end_time", "time_control",
    "white_username", "white_rating", "white_result",
    "black_username", "black_rating", "black_result",
    "tcn", "url",
]

MOVE_COLUMNS = ["parent_id", "move_id", "san", "from_sq", "to_sq", "drop_piece", "child_id"]

GAMES_META_COLUMNS = [
    "game_id", "uuid", "white_username", "white_rating",
    "black_username", "black_rating", "outcome",
    "url", "time_control", "end_time",
]


def connect(path):
    """Open (creating if needed) the unified database with all tables present."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)  # so the default data/ dir works on a fresh clone
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(_RAW_SCHEMA + _INDEX_SCHEMA + _META_SCHEMA)
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
        (SCHEMA_VERSION,),
    )
    conn.commit()
    return conn


def create_index_schema(conn):
    """(Re)create just the derived index tables/indexes — used after a rebuild drops them."""
    conn.executescript(_INDEX_SCHEMA)
    conn.commit()


def drop_index(conn):
    """Drop the derived index tables (and their indexes); leave the raw store intact."""
    with conn:
        for table in INDEX_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute("DELETE FROM meta WHERE key IN ('max_ply', 'root_id', ?, ?)",
                     (MOVE_AGG_WATERMARK, MOVE_AGG_GRID))


def has_bucketed_move_agg(conn):
    """True when move_agg exists in the schema-5 (rating-bucketed) shape.

    The one predicate behind both the migration and the server's fast path, so the two cannot
    drift: summing a table that lacks `bucket` would not merely be slow, it would be wrong. Probed
    from the schema rather than read from schema_version because the server opens read-only and
    must trust what is actually in the file.
    """
    return "bucket" in {r[1] for r in conn.execute("PRAGMA table_info(move_agg)")}


def has_clustered_moves(conn):
    """True when ``moves`` is stored WITHOUT ROWID — the schema-6 shape (see _MOVES_DDL).

    Probed from the file rather than read from ``schema_version`` for the same reason as
    :func:`has_bucketed_move_agg`: what matters is the table actually on disk.
    """
    row = conn.execute(
        "SELECT wr FROM pragma_table_list WHERE schema = 'main' AND name = 'moves'"
    ).fetchone()
    return row is not None and bool(row[0])


def migrate_moves(conn):
    """Rewrite a rowid-based ``moves`` (schema <= 5) as WITHOUT ROWID. Returns True if it did.

    Unlike ``move_agg``, ``moves`` cannot simply be dropped and rebuilt: its columns come only from
    replaying games, so the rows are copied across instead. That is a table rewrite of the edge
    layer (minutes), not a ``--rebuild`` (hours) — the facts and the aggregate are untouched.

    Copying ``ORDER BY parent_id, move_id`` inserts in key order, so the new clustered b-tree is
    filled by sequential append with no page splits (the same reason ``rebuild_move_agg`` sorts).

    The old table's pages become free space rather than a smaller file, so the caller is expected
    to VACUUM afterwards; ``indexer.index`` does.
    """
    if not conn.execute("PRAGMA table_info(moves)").fetchall():
        return False  # absent: create_index_schema builds the current shape anyway
    if has_clustered_moves(conn):
        return False
    columns = ", ".join(MOVE_COLUMNS)
    with conn:
        # A previous run interrupted mid-copy would leave this behind; the rename is what commits
        # the migration, so a leftover is always partial and safe to discard.
        conn.execute("DROP TABLE IF EXISTS moves_migrating")
        conn.execute(_MOVES_DDL.format(table="moves_migrating"))
        conn.execute(f"INSERT INTO moves_migrating ({columns}) "
                     f"SELECT {columns} FROM moves ORDER BY parent_id, move_id")
        conn.execute("DROP TABLE moves")
        conn.execute("ALTER TABLE moves_migrating RENAME TO moves")
        # connect() writes schema_version with INSERT OR IGNORE, which is a no-op on an existing
        # database — so the bump has to be applied here or the recorded version stays a lie.
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    return True


def migrate_move_agg(conn):
    """Reshape a pre-schema-5 ``move_agg`` (one row per edge at a single rating threshold) to the
    bucketed shape. Returns True if it dropped one.

    ``CREATE TABLE IF NOT EXISTS`` cannot alter an existing table, so without this an older
    database would keep the single-threshold summary forever and the server would quietly serve
    the wrong numbers for every rating above the floor. Clearing the watermark is what makes the
    next index pass rematerialize the aggregate from game_facts (minutes) rather than replay every
    game (hours) — ``update_move_agg`` already treats a missing watermark as "rebuild from
    scratch". Only ``move_agg`` is touched; the expensive layers are left alone.
    """
    absent = not conn.execute("PRAGMA table_info(move_agg)").fetchall()
    if absent or has_bucketed_move_agg(conn):
        return False  # nothing to reshape: create_index_schema builds the current shape anyway
    with conn:
        conn.execute("DROP TABLE move_agg")
        conn.execute("DELETE FROM meta WHERE key = ?", (MOVE_AGG_WATERMARK,))
        # connect() writes schema_version with INSERT OR IGNORE, which is a no-op on an existing
        # database — so the bump has to be applied here or the recorded version stays a lie.
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    create_index_schema(conn)
    return True


# --- raw store: game upserts + resume ledger -------------------------------

def completed_months(conn, username):
    """Return the set of (year, month) marked complete for this username."""
    rows = conn.execute(
        "SELECT year, month FROM archives WHERE username = ? AND status = 'complete'",
        (username,),
    ).fetchall()
    return {(r["year"], r["month"]) for r in rows}


def game_row(game):
    """Flatten a chess.com game record into a tuple matching ``_GAME_COLUMNS``.

    Stores chess.com's ``tcn`` verbatim; the indexer decodes it when replaying the game, so no
    separate decoded move list is kept.
    """
    white = game.get("white", {})
    black = game.get("black", {})
    return (
        game["uuid"],
        game.get("end_time"),
        game.get("time_control"),
        white.get("username"),
        white.get("rating"),
        white.get("result"),
        black.get("username"),
        black.get("rating"),
        black.get("result"),
        game.get("tcn"),
        game.get("url"),
    )


def save_month(conn, username, year, month, rows, status="complete"):
    """Upsert a month's games and mark the archive — atomically in one transaction.

    Committing per-month is what makes stop/resume safe: an interrupt mid-month rolls
    back only the in-flight month, leaving every earlier month intact.
    """
    placeholders = ", ".join(["?"] * len(_GAME_COLUMNS))
    columns = ", ".join(_GAME_COLUMNS)
    with conn:  # BEGIN ... COMMIT, or ROLLBACK on exception
        conn.executemany(
            f"INSERT OR REPLACE INTO games ({columns}) VALUES ({placeholders})",
            rows,
        )
        conn.execute(
            "INSERT OR REPLACE INTO archives "
            "(username, year, month, status, game_count, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (username, year, month, status, len(rows), int(time.time())),
        )


# --- derived index: batched writers (called by the indexer) ----------------

def write_positions(conn, rows):  # rows: (id, fen, fen_hash)
    conn.executemany(
        "INSERT OR REPLACE INTO positions (id, fen, fen_hash) VALUES (?, ?, ?)", rows
    )


def write_moves(conn, rows):
    # OR IGNORE: the streaming indexer re-emits an edge once per game it appears in; the first
    # write wins and the rest are skipped (the moves PK is (parent_id, move_id)).
    placeholders = ", ".join(["?"] * len(MOVE_COLUMNS))
    conn.executemany(
        f"INSERT OR IGNORE INTO moves ({', '.join(MOVE_COLUMNS)}) VALUES ({placeholders})",
        rows,
    )


def write_game_facts(conn, rows):  # rows: (parent_id, move_id, game_id, outcome, rating_sum)
    conn.executemany(
        "INSERT OR IGNORE INTO game_facts "
        "(parent_id, move_id, game_id, outcome, rating_sum) "
        "VALUES (?, ?, ?, ?, ?)",
        rows,
    )


def write_games_meta(conn, rows):
    placeholders = ", ".join(["?"] * len(GAMES_META_COLUMNS))
    # OR IGNORE: a game already indexed (same game_id) is skipped, keeping re-indexing idempotent.
    conn.executemany(
        f"INSERT OR IGNORE INTO games_meta ({', '.join(GAMES_META_COLUMNS)}) "
        f"VALUES ({placeholders})",
        rows,
    )
