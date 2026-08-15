"""Build the position-graph index from the raw ``games`` table, in the same database file.

Replays each game's moves on a single-board engine and records, per ply, the *edge identity*
(``moves``) and a *per-game fact* (``game_facts``) linking that game to the move it played from
each position. The facts are the source of truth: every statistic the explorer shows (frequency,
win-rate, rating, username/side) is derived from them. Username-filtered views aggregate them
live; the far more common no-username view is served from ``move_agg``, a summary this module
maintains alongside the facts (see :func:`rebuild_move_agg` / :func:`update_move_agg`).

Indexing is **incremental**: it processes only games that have no ``games_meta`` row yet, so a
routine update after downloading a few new players is cheap and never re-reads the multi-GB raw
store. ``rebuild=True`` drops the index layer and reindexes every game (the one-time initial
build, and the way to change ``max_ply``).

Because the raw games and the index share one file, the reader and writer are the same connection
and games are read in **batches** (``fetchall``) rather than one long cursor: a cursor left open
across commits would pin the WAL so it could never checkpoint, and it would grow without bound for
the whole build. With each batch fully materialized before it is processed, no reader is open at
commit time, so the WAL is checkpoint-truncated after every flush and stays small.
"""

import os

from . import db
from .engine import Board, label
from .tcn import decode_tcn

DRAW_CODES = {
    "repetition", "agreed", "stalemate", "insufficient", "50move",
    "timevsinsufficient", "timevsinsufficientmaterial",
}

# SQLite's default bound-parameter limit is 999; stay under it for the `uuid IN (...)` fetch.
_UUID_CHUNK = 900


def _open_writer(db_path):
    """Open the database for writing, with the settings every build path shares.

    Safe journaling: the irreplaceable raw store shares this file, so the old reckless
    journal_mode=OFF is gone. The dominant cost is the Python move-replay, so WAL is ~free.

    Temp files go beside the database rather than wherever SQLite's default search lands — the
    bucketed move_agg rebuild sorts ~47M rows through an external sorter that spills ~1GB, and that
    search commonly ends at /tmp, which is often a small RAM-backed tmpfs.
    """
    conn = db.connect(db_path)  # also ensures every table/index exists
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA mmap_size=0")  # keep RSS bounded on a multi-GB file
    conn.execute("PRAGMA temp_store=FILE")
    os.environ["SQLITE_TMPDIR"] = os.path.dirname(os.path.abspath(db_path)) or "."
    return conn
# Games materialized per read (bounds memory; the reader is closed before the batch is processed).
_READ_BATCH = 5000


def classify(white_result, black_result):
    """Return the outcome code 0=white win, 1=black win, 2=draw, or None to skip the game."""
    if white_result == "win":
        return 0
    if black_result == "win":
        return 1
    if white_result in DRAW_CODES or black_result in DRAW_CODES:
        return 2
    return None


def _meta_row(game, game_id, outcome):
    return (
        game_id, game["uuid"],
        game["white_username"], game["white_rating"],
        game["black_username"], game["black_rating"],
        outcome,
        game["url"], game["time_control"], game["end_time"],
    )


def _game_batches(conn, new_uuids):
    """Yield lists of game rows, each fetched with ``fetchall`` so no cursor stays open.

    ``new_uuids is None`` -> bootstrap/rebuild: paginate every game by rowid.
    otherwise            -> incremental: fetch just the listed (un-indexed) games in chunks.
    """
    if new_uuids is None:
        last = 0
        while True:
            rows = conn.execute(
                "SELECT rowid AS _rid, * FROM games WHERE rowid > ? ORDER BY rowid LIMIT ?",
                (last, _READ_BATCH),
            ).fetchall()
            if not rows:
                return
            last = rows[-1]["_rid"]
            yield rows
    else:
        for i in range(0, len(new_uuids), _UUID_CHUNK):
            chunk = new_uuids[i:i + _UUID_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            yield conn.execute(
                f"SELECT * FROM games WHERE uuid IN ({placeholders})", chunk
            ).fetchall()


def index(db_path, max_ply=40, rebuild=False, batch=50000, vacuum=False, console=None):
    """Incrementally index ``db_path`` (or fully rebuild it). Returns a summary dict.

    The only large structure kept in RAM is the ``fen -> id`` cache, which grows with positions
    touched *this run* — small for an incremental update, the full set for a rebuild (same as the
    old standalone builder).

    ``vacuum`` compacts the file at the end. A rebuild, and any run that migrated the schema, does
    so regardless: both leave large stretches of the file free.
    """
    conn = _open_writer(db_path)
    migrated = False

    if rebuild:
        db.drop_index(conn)
        db.create_index_schema(conn)
    else:
        # Bring an older database up to the current schema before indexing into it. Neither of
        # these replays a game: the aggregate is rematerialized from the facts (migrate_move_agg
        # clears the watermark, so the update_move_agg call at the end of this run does it) and the
        # edge table is rewritten in place — minutes each, against hours for a --rebuild.
        migrated = db.migrate_move_agg(conn)
        if db.migrate_moves(conn):
            migrated = True

    existing_ply = conn.execute("SELECT value FROM meta WHERE key = 'max_ply'").fetchone()
    if existing_ply is not None and int(existing_ply[0]) != max_ply:
        conn.close()
        raise ValueError(
            f"index already built with max_ply={existing_ply[0]}; "
            f"pass rebuild=True to change it to {max_ply}"
        )

    next_game_id = conn.execute("SELECT COALESCE(MAX(game_id), -1) + 1 FROM games_meta").fetchone()[0]
    next_pos_id = conn.execute("SELECT COALESCE(MAX(id), -1) + 1 FROM positions").fetchone()[0]
    bootstrap = next_game_id == 0  # games_meta empty -> positions empty too
    lookup_disk = not bootstrap    # only then can an existing position be on disk

    # Find the un-indexed games up front (covered by indexes; no heavy columns read). For a
    # bootstrap/rebuild there is nothing indexed, so we stream every game instead.
    new_uuids = None
    if not bootstrap:
        new_uuids = [r[0] for r in conn.execute(
            "SELECT g.uuid FROM games g LEFT JOIN games_meta m ON m.uuid = g.uuid "
            "WHERE m.uuid IS NULL"
        )]
    total = (conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
             if bootstrap else len(new_uuids))

    ids = {}  # fen -> id, for positions seen this run; misses fall back to the on-disk index
    position_buf, move_buf, fact_buf, meta_buf = [], [], [], []

    def pid(fen):
        nonlocal next_pos_id
        i = ids.get(fen)
        if i is not None:
            return i
        h = db.fen_hash(fen)  # also stored on insert below, so compute once
        if lookup_disk:
            # Resolve by the indexed hash, then confirm the FEN text (guards against the rare
            # hash collision). Usually one row comes back; loop costs nothing if zero.
            for row_id, row_fen in conn.execute(
                "SELECT id, fen FROM positions WHERE fen_hash = ?", (h,)
            ):
                if row_fen == fen:
                    ids[fen] = row_id
                    return row_id
        i = next_pos_id
        next_pos_id += 1
        ids[fen] = i
        position_buf.append((i, fen, h))
        return i

    def flush():
        with conn:
            db.write_positions(conn, position_buf)
            db.write_moves(conn, move_buf)
            db.write_game_facts(conn, fact_buf)
            db.write_games_meta(conn, meta_buf)
        position_buf.clear()
        move_buf.clear()
        fact_buf.clear()
        meta_buf.clear()
        # No reader is open here (batches are fetched with fetchall), so the WAL can be fully
        # checkpointed and truncated — this is what keeps it from growing for the whole build.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    progress, task = _make_progress(console, total)
    game_id = next_game_id
    n_new = 0
    try:
        for rows in _game_batches(conn, new_uuids):
            for game in rows:
                if progress is not None:
                    progress.advance(task)
                outcome = classify(game["white_result"], game["black_result"])
                if outcome is None:
                    continue
                meta_buf.append(_meta_row(game, game_id, outcome))
                rating_sum = (game["white_rating"] or 0) + (game["black_rating"] or 0)

                board = Board()
                fen = board.position_key()
                # (position, move) pairs already recorded for this game: a transposition replaying
                # the same move is counted once, but a *different* move from a revisited position
                # (possible when a game repeats a position) gets its own fact — otherwise the
                # game's actual continuation would be invisible in the explorer.
                seen = set()
                # Each ply is exactly two tcn chars, so slicing the encoding decodes only the
                # first max_ply plies (cheaper than decoding the whole game and then truncating).
                for move in decode_tcn((game["tcn"] or "")[:max_ply * 2]):
                    parent_fen = fen
                    move_id, san = label(board, move)
                    from_sq, to_sq, drop_piece = move.get("from"), move["to"], move.get("drop")
                    board.apply(move)
                    fen = board.position_key()
                    parent_id, child_id = pid(parent_fen), pid(fen)
                    move_buf.append((parent_id, move_id, san, from_sq, to_sq, drop_piece, child_id))
                    if (parent_fen, move_id) not in seen:
                        seen.add((parent_fen, move_id))
                        fact_buf.append((parent_id, move_id, game_id, outcome, rating_sum))
                game_id += 1
                n_new += 1
                if len(move_buf) >= batch:
                    flush()
            flush()  # flush at each read-batch boundary (also truncates the WAL)

        # The start position's id, so the frontend can bootstrap navigation. Stable across runs
        # (resolved from disk on incremental); the final flush persists it on a brand-new db.
        root_id = pid(Board().position_key())
        flush()
        with conn:
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('max_ply', ?)", (str(max_ply),))
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('root_id', ?)", (str(root_id),))
    finally:
        if progress is not None:
            progress.stop()

    # Folds in only the games added this run. A bootstrap or a --rebuild has no watermark to
    # resume from (drop_index clears it), which update_move_agg already handles by rebuilding the
    # whole aggregate — so the two cases need no branch here.
    update_move_agg(conn)

    n_edges = conn.execute("SELECT COUNT(*) FROM moves").fetchone()[0]
    n_facts = conn.execute("SELECT COUNT(*) FROM game_facts").fetchone()[0]
    n_games = conn.execute("SELECT COUNT(*) FROM games_meta").fetchone()[0]

    if rebuild or vacuum or migrated:
        # Compact/defragment the freshly-loaded index B-trees (streaming inserts land in non-key
        # order) and hand back the pages a migration freed — a dropped table only marks its pages
        # reusable, so without this the space never leaves the file. Free the fen cache first: an
        # in-memory VACUUM of the multi-GB file is what OOM-killed an earlier build (temp storage
        # is already forced to disk by _open_writer).
        ids.clear()
        if console is not None:
            console.print("Compacting the database (VACUUM); this takes a while on a large file...")
        conn.execute("VACUUM")
    conn.close()
    return {"new_games": n_new, "total_games": n_games, "edges": n_edges, "facts": n_facts}


def reaggregate(db_path):
    """Rematerialize ``move_agg`` alone, without touching the rest of the index.

    The summary is derived purely from ``game_facts``, so changing how it is keyed needs one
    grouped scan of the facts (minutes) rather than a ``--rebuild``, which drops the whole index
    layer and replays every game from its raw ``tcn`` (hours). This is the supported way to apply
    a change to the rating bucketing.
    """
    conn = _open_writer(db_path)
    db.migrate_move_agg(conn)
    rows = rebuild_move_agg(conn)
    conn.close()
    return {"rows": rows}


# The (position, move, rating bucket) -> win/draw/loss aggregate over game_facts. Games whose mean
# rating is below RATING_FLOOR are excluded outright (the slider bottoms out at the floor, and the
# live query paths apply the same predicate). ``extra`` narrows it to a slice of games for the
# incremental path. The guard is written against the integer rating_sum, matching RATING_BUCKET_SQL.
_AGG_SELECT = f"""
    SELECT parent_id, move_id, {db.RATING_BUCKET_SQL} AS bucket, COUNT(*),
           SUM(outcome = 0), SUM(outcome = 1), SUM(outcome = 2)
    FROM game_facts
    WHERE rating_sum >= {2 * db.RATING_FLOOR}{{extra}}
    GROUP BY parent_id, move_id, bucket
"""

_AGG_INSERT = ("INSERT INTO move_agg "
               "(parent_id, move_id, bucket, n, white_wins, black_wins, draws)")


def _set_watermark(conn):
    """Record which games, and which rating grid, move_agg now reflects."""
    conn.execute(
        "INSERT OR REPLACE INTO meta VALUES (?, "
        "(SELECT COALESCE(MAX(game_id), -1) FROM games_meta))", (db.MOVE_AGG_WATERMARK,)
    )
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                 (db.MOVE_AGG_GRID, db.rating_grid()))


def rebuild_move_agg(conn):
    """Rematerialize the whole ``move_agg`` summary from game_facts; returns the row count.

    Collapses every fact to one row per (position, move, rating bucket) so any position of the
    explorer's rating slider is a keyed lookup. This is O(all facts) — a full DELETE + grouped scan
    — so it is reserved for a bootstrap/rebuild, when the table must be built from nothing; routine
    updates take the cheap ``update_move_agg`` path. Resets the resume watermark to match the
    freshly built table.

    Note the grouped scan cannot be streamed off game_facts' primary key (``bucket`` isn't in it),
    so SQLite sorts every fact through an external sorter — see _open_writer for where it spills.
    """
    with conn:
        conn.execute("DELETE FROM move_agg")
        # rowcount on the INSERT..SELECT is the row count we would otherwise have to COUNT(*) back
        # out of a 32M-row WITHOUT ROWID table, which has no narrow index to count through (~15s).
        rows = conn.execute(_AGG_INSERT + _AGG_SELECT.format(extra="")).rowcount
        _set_watermark(conn)
    return rows


def update_move_agg(conn):
    """Fold only the games added since the last pass into ``move_agg`` — an incremental update.

    Aggregates just the facts for games newer than the watermark and adds them onto the existing
    rows, so the cost is O(new facts) instead of O(all facts): the ``game_id >`` range is served by
    idx_facts_game, and new game_ids are the contiguous top of that index. The aggregate and the
    watermark advance in one transaction, so the update is atomic and self-healing.

    Falls back to a full rebuild when there is no baseline to fold onto: a brand-new or rebuilt db,
    one whose move_agg predates the watermark, or one whose aggregate was built on a different
    rating grid — in that last case the buckets on disk no longer mean what rating_bucket() says
    they do, so the summary has to be rematerialized rather than added to.
    """
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (db.MOVE_AGG_WATERMARK,)).fetchone()
    grid = conn.execute("SELECT value FROM meta WHERE key = ?", (db.MOVE_AGG_GRID,)).fetchone()
    if row is None or grid is None or grid[0] != db.rating_grid():
        rebuild_move_agg(conn)
        return
    with conn:
        # The conflict target carries `bucket`, so a new game at a rating no earlier game of this
        # edge had inserts its own bucket row instead of accumulating into a neighbouring one.
        conn.execute(
            _AGG_INSERT + _AGG_SELECT.format(extra=" AND game_id > :wm") + """
            ON CONFLICT(parent_id, move_id, bucket) DO UPDATE SET
                n          = n + excluded.n,
                white_wins = white_wins + excluded.white_wins,
                black_wins = black_wins + excluded.black_wins,
                draws      = draws + excluded.draws
            """,
            {"wm": int(row[0])},
        )
        _set_watermark(conn)


def _make_progress(console, total):
    """Return (Progress, task_id) when a console is given, else (None, None)."""
    if console is None:
        return None, None
    from rich.progress import (
        BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn,
    )
    progress = Progress(
        TextColumn("[bold blue]indexing"),
        BarColumn(),
        MofNCompleteColumn(),
        TextColumn("games"),
        TimeElapsedColumn(),
        console=console,
    )
    progress.start()
    task = progress.add_task("indexing", total=total)
    return progress, task
