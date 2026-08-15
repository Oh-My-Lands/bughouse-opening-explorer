"""Tests for incremental indexing: new games are appended, re-runs are idempotent, and an
incremental build yields the same graph as a full rebuild (positions are shared across runs)."""

from bughouse_explorer import db, indexer
from bughouse_explorer.tcn import _T


def _encode_tcn(moves):
    """Inverse of ``decode_tcn`` for plain from/to moves — enough for these tests' fixtures.

    A square's tcn index is ``(rank - 1) * 8 + file``; each ply is the two chars for from, to.
    """
    def idx(sq):
        return (int(sq[1]) - 1) * 8 + "abcdefgh".index(sq[0])
    return "".join(_T[idx(m["from"])] + _T[idx(m["to"])] for m in moves)


def _insert_game(conn, uuid, moves, white_result="win", black_result="resigned",
                 white="alice", black="bob", wr=1600, br=1500):
    conn.execute(
        "INSERT INTO games (uuid, white_username, white_rating, white_result, "
        "black_username, black_rating, black_result, url, time_control, end_time, tcn) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (uuid, white, wr, white_result, black, br, black_result,
         f"https://chess.com/game/{uuid}", "180", 1700000000, _encode_tcn(moves)),
    )
    conn.commit()


# Two games that transpose through 1.e4: they must share the root and the post-e4 position.
GAME_A = [{"from": "e2", "to": "e4"}, {"from": "e7", "to": "e5"}]   # 1.e4 e5
GAME_B = [{"from": "e2", "to": "e4"}, {"from": "c7", "to": "c5"}]   # 1.e4 c5

# A game that returns to the start position and plays a different move from it the second time
# (1.Nf3 Nf6 2.Ng1 Ng8 3.e4). Both moves actually played from the repeated position must get a
# fact, or the game's real continuation is invisible in the explorer — which then railroads
# navigation around the repetition loop and falsely reports the line drawn by repetition.
GAME_LOOP = [
    {"from": "g1", "to": "f3"}, {"from": "g8", "to": "f6"},
    {"from": "f3", "to": "g1"}, {"from": "f6", "to": "g8"},
    {"from": "e2", "to": "e4"},
]


def _counts(db_path):
    conn = db.connect(db_path)
    n = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
         for t in ("positions", "moves", "game_facts", "games_meta")}
    conn.close()
    return n


def _move_agg(db_path):
    """move_agg as {(parent_id, move_id, bucket): (n, white_wins, black_wins, draws)}.

    `bucket` belongs in the key: leaving it out would silently collapse rows that differ only by
    rating band, so a bucketing bug would compare equal to a correct build.
    """
    conn = db.connect(db_path)
    rows = {(r[0], r[1], r[2]): tuple(r[3:]) for r in conn.execute(
        "SELECT parent_id, move_id, bucket, n, white_wins, black_wins, draws FROM move_agg")}
    conn.close()
    return rows


def test_incremental_append_and_idempotency(tmp_path):
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    _insert_game(conn, "A", GAME_A)
    conn.close()

    s1 = indexer.index(path)
    assert s1["new_games"] == 1
    assert _counts(path) == {"positions": 3, "moves": 2, "game_facts": 2, "games_meta": 1}

    # Add a second, transposing game and re-index: only the new game is processed.
    conn = db.connect(path)
    _insert_game(conn, "B", GAME_B)
    conn.close()

    s2 = indexer.index(path)
    assert s2["new_games"] == 1
    assert s2["total_games"] == 2
    # Positions: start, post-e4 (shared), post-e5, post-c5 = 4 (the shared ones were not duplicated).
    assert _counts(path) == {"positions": 4, "moves": 3, "game_facts": 4, "games_meta": 2}

    # Re-running with nothing new is a no-op.
    s3 = indexer.index(path)
    assert s3["new_games"] == 0
    assert _counts(path) == {"positions": 4, "moves": 3, "game_facts": 4, "games_meta": 2}


def test_revisited_position_records_each_distinct_move(tmp_path):
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    _insert_game(conn, "L", GAME_LOOP)
    conn.close()
    indexer.index(path)

    conn = db.connect(path)
    root = int(conn.execute("SELECT value FROM meta WHERE key = 'root_id'").fetchone()[0])
    root_moves = {r[0] for r in conn.execute(
        "SELECT move_id FROM game_facts WHERE parent_id = ?", (root,))}
    # Both first-move choices from the (revisited) start position are recorded...
    assert root_moves == {"g1f3", "e2e4"}
    # ...while a move replayed from the same position still counts once: 5 plies from 5 distinct
    # (position, move) pairs -> 5 facts.
    assert conn.execute("SELECT COUNT(*) FROM game_facts").fetchone()[0] == 5
    conn.close()


def test_root_and_meta(tmp_path):
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    _insert_game(conn, "A", GAME_A)
    conn.close()
    indexer.index(path)

    conn = db.connect(path)
    meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
    assert meta["max_ply"] == "40"
    # The start position both games begin from is the indexed root, and gets id 0.
    assert meta["root_id"] == "0"
    # Two facts at the root for game A's e4 in a one-game db -> here just one game so one fact.
    root_facts = conn.execute("SELECT COUNT(*) FROM game_facts WHERE parent_id = 0").fetchone()[0]
    assert root_facts == 1
    conn.close()


def test_incremental_matches_rebuild(tmp_path):
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    _insert_game(conn, "A", GAME_A)
    conn.close()
    indexer.index(path)
    conn = db.connect(path)
    _insert_game(conn, "B", GAME_B)
    conn.close()
    indexer.index(path)
    # A third pass at a rating far from the others, so the shared 1.e4 edge spans two buckets and
    # the incremental fold has to *insert* a new bucket row rather than accumulate into the
    # existing one. With both earlier games in the same band, a conflict target that forgot
    # `bucket` would still pass everything above.
    conn = db.connect(path)
    _insert_game(conn, "C", GAME_B, wr=2600, br=2600)
    conn.close()
    indexer.index(path)
    incremental = _counts(path)
    incremental_agg = _move_agg(path)
    assert len({b for (_, mid, b) in incremental_agg if mid == "e2e4"}) == 2

    # A full rebuild from the same raw games must reproduce the identical graph shape...
    indexer.index(path, rebuild=True)
    assert _counts(path) == incremental
    # ...and the incrementally-folded move_agg must match what the full rebuild recomputes.
    assert _move_agg(path) == incremental_agg
    assert incremental_agg  # sanity: the fixtures actually populate move_agg


B12 = 12  # bucket of mean rating 1600: (3200 - 2000) // 100


def test_move_agg_incremental_accumulates(tmp_path):
    """A second game in the same rating band adds its counts onto the existing move_agg row, and
    games below the rating floor are folded through (excluded) without corrupting the watermark."""
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    _insert_game(conn, "A", GAME_A, wr=1600, br=1600)  # mean 1600 >= floor: counted
    conn.close()
    indexer.index(path)
    after_first = _move_agg(path)
    # Root e4 edge recorded once (one white win).
    assert after_first[(0, "e2e4", B12)] == (1, 1, 0, 0)

    # A transposing game that also plays 1.e4, this time a black win, must increment the shared row.
    conn = db.connect(path)
    _insert_game(conn, "B", GAME_B, white_result="resigned", black_result="win", wr=1600, br=1600)
    conn.close()
    indexer.index(path)
    assert _move_agg(path)[(0, "e2e4", B12)] == (2, 1, 1, 0)

    # A game below the RATING_FLOOR is indexed but contributes nothing to move_agg; the watermark
    # still advances so it is never re-folded. (The slider bottoms out at the floor, so these games
    # are unreachable in the UI and are excluded from the summary rather than piled into bucket 0.)
    conn = db.connect(path)
    _insert_game(conn, "C", GAME_A, wr=800, br=800)  # mean 800 < floor: excluded
    conn.close()
    indexer.index(path)
    agg = _move_agg(path)
    assert agg[(0, "e2e4", B12)] == (2, 1, 1, 0)  # unchanged
    assert not [k for k in agg if k[1] == "e2e4" and k[2] != B12]  # and no bucket-0 row appeared
    # Re-running with nothing new leaves the aggregate untouched (no double count).
    indexer.index(path)
    assert _move_agg(path)[(0, "e2e4", B12)] == (2, 1, 1, 0)


def test_rating_bucket_grid():
    """rating_bucket maps slider stops to buckets, and refuses thresholds between stops."""
    assert db.rating_bucket(1000) == 0
    assert db.rating_bucket(900) == 0        # below the floor clamps to the bottom stop
    assert db.rating_bucket(1050) == 1
    assert db.rating_bucket(2500) == 30
    assert db.rating_bucket(3000) == db.RATING_BUCKET_MAX
    # Off the grid: no sum of whole buckets is exact, so the caller must aggregate live instead.
    assert db.rating_bucket(2470) is None
    assert db.rating_bucket(3050) is None


def test_move_agg_bucket_edges(tmp_path):
    """Bucket assignment is exact at the edges, and an odd rating_sum (a half-point mean) rounds
    down — so a game at mean 2499.5 is never counted toward a 2500 threshold."""
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    cases = {
        "below": (900, 900, None),    # mean 900  < floor: excluded entirely
        "floor": (1000, 1000, 0),     # mean 1000 -> bucket 0
        "under1": (1040, 1040, 0),    # mean 1040 -> still bucket 0
        "stop1": (1050, 1050, 1),     # mean 1050 -> bucket 1
        "half": (2500, 2499, 29),     # mean 2499.5 -> bucket 29, i.e. below the 2500 stop
        "exact": (2500, 2500, 30),    # mean 2500 -> bucket 30
        "ceil": (3000, 3000, 40),     # mean 3000 -> top bucket
        "above": (3400, 3400, 40),    # everything higher absorbs into the top bucket
    }
    for uuid, (wr, br, _) in cases.items():
        _insert_game(conn, uuid, GAME_A, wr=wr, br=br)
    conn.close()
    indexer.index(path)

    agg = {b: v for (p, mid, b), v in _move_agg(path).items() if p == 0 and mid == "e2e4"}
    # One row per distinct bucket, so the two pairs that share one (1000/1040 -> 0, 3000/3400 ->
    # 40) collapse; the sub-floor game contributes no row at all.
    assert sorted(agg) == [0, 1, 29, 30, 40]
    assert {b: n for b, (n, *_) in agg.items()} == {0: 2, 1: 1, 29: 1, 30: 1, 40: 2}


def test_bucket_suffix_sum_matches_live_aggregate(tmp_path):
    """The property the whole design rests on: summing buckets >= k equals counting the facts at
    or above that threshold, at *every* slider stop."""
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    for i, (wr, br) in enumerate([(1600, 1600), (2500, 2500), (2499, 2500),
                                  (1050, 1000), (2900, 3100), (1000, 1000)]):
        _insert_game(conn, f"g{i}", GAME_A, wr=wr, br=br)
    conn.close()
    indexer.index(path)

    conn = db.connect(path)
    for stop in range(db.RATING_FLOOR, db.RATING_CEIL + 1, db.RATING_STEP):
        fast = conn.execute(
            "SELECT COALESCE(SUM(n), 0) FROM move_agg "
            "WHERE parent_id = 0 AND move_id = 'e2e4' AND bucket >= ?",
            (db.rating_bucket(stop),),
        ).fetchone()[0]
        live = conn.execute(
            "SELECT COUNT(*) FROM game_facts WHERE parent_id = 0 AND move_id = 'e2e4' "
            "AND rating_sum >= ?",
            (2 * stop,),
        ).fetchone()[0]
        assert fast == live, f"mismatch at rmin={stop}"
    conn.close()


def test_migrates_pre_bucket_move_agg(tmp_path):
    """An existing database carrying the old single-threshold move_agg is reshaped in place by an
    ordinary index pass — no reindexing of games — and ends up matching a full rebuild."""
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    _insert_game(conn, "A", GAME_A, wr=1600, br=1600)
    _insert_game(conn, "B", GAME_B, wr=2600, br=2600)
    conn.close()
    indexer.index(path)
    expected = _move_agg(path)

    # Regress the database to the pre-schema-5 shape, as an older build would have left it.
    conn = db.connect(path)
    conn.executescript("""
        DROP TABLE move_agg;
        CREATE TABLE move_agg (
            parent_id INTEGER NOT NULL, move_id TEXT NOT NULL, n INTEGER NOT NULL,
            white_wins INTEGER NOT NULL, black_wins INTEGER NOT NULL, draws INTEGER NOT NULL,
            PRIMARY KEY (parent_id, move_id));
        INSERT INTO move_agg VALUES (0, 'e2e4', 99, 99, 0, 0);
        DELETE FROM meta WHERE key = 'move_agg_through';
    """)
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', '4')")
    conn.commit()
    conn.close()

    indexer.index(path)  # no new games — but the migration must still fire

    assert _move_agg(path) == expected
    conn = db.connect(path)
    version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    watermark = conn.execute(
        "SELECT value FROM meta WHERE key = 'move_agg_through'").fetchone()
    conn.close()
    assert version == db.SCHEMA_VERSION
    assert watermark is not None


def test_migrates_rowid_moves_to_clustered(tmp_path):
    """A database whose `moves` is still a rowid table is rewritten WITHOUT ROWID by an ordinary
    index pass, carrying every edge across unchanged.

    The edges cannot be recomputed without replaying games, so this migration copies rather than
    drops-and-rebuilds — which is exactly what makes losing or corrupting a row possible, hence the
    full row-by-row comparison rather than a count.
    """
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    _insert_game(conn, "A", GAME_A, wr=1600, br=1600)
    _insert_game(conn, "B", GAME_B, wr=2600, br=2600)
    conn.close()
    indexer.index(path)

    def edges():
        conn = db.connect(path)
        rows = sorted(tuple(r) for r in conn.execute(
            f"SELECT {', '.join(db.MOVE_COLUMNS)} FROM moves"))
        conn.close()
        return rows

    expected = edges()
    assert expected  # a migration that dropped everything must not pass by comparing empty to empty

    # Regress `moves` to the pre-schema-6 rowid shape, as an older build would have left it.
    conn = db.connect(path)
    columns = ", ".join(db.MOVE_COLUMNS)
    conn.executescript(f"""
        CREATE TABLE moves_old (
            parent_id INTEGER NOT NULL, move_id TEXT NOT NULL, san TEXT NOT NULL,
            from_sq TEXT, to_sq TEXT NOT NULL, drop_piece TEXT, child_id INTEGER NOT NULL,
            PRIMARY KEY (parent_id, move_id));
        INSERT INTO moves_old ({columns}) SELECT {columns} FROM moves;
        DROP TABLE moves;
        ALTER TABLE moves_old RENAME TO moves;
    """)
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', '5')")
    conn.commit()
    assert not db.has_clustered_moves(conn)
    conn.close()

    indexer.index(path)  # no new games — but the migration must still fire

    conn = db.connect(path)
    version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    clustered = db.has_clustered_moves(conn)
    conn.close()
    assert clustered
    assert version == db.SCHEMA_VERSION
    assert edges() == expected


def test_indexing_continues_after_moves_migration(tmp_path):
    """The rewritten table must still take writes: the migration renames a *new* table into place,
    so a stale handle or a lost PK would surface as the next incremental pass failing to add edges
    (or duplicating them) rather than as anything wrong at migration time."""
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    _insert_game(conn, "A", GAME_A, wr=1600, br=1600)
    conn.close()
    indexer.index(path)
    before = _counts(path)["moves"]

    conn = db.connect(path)
    columns = ", ".join(db.MOVE_COLUMNS)
    conn.executescript(f"""
        CREATE TABLE moves_old (
            parent_id INTEGER NOT NULL, move_id TEXT NOT NULL, san TEXT NOT NULL,
            from_sq TEXT, to_sq TEXT NOT NULL, drop_piece TEXT, child_id INTEGER NOT NULL,
            PRIMARY KEY (parent_id, move_id));
        INSERT INTO moves_old ({columns}) SELECT {columns} FROM moves;
        DROP TABLE moves;
        ALTER TABLE moves_old RENAME TO moves;
    """)
    _insert_game(conn, "B", GAME_B, wr=2600, br=2600)
    conn.commit()
    conn.close()

    indexer.index(path)  # migrates, then indexes B into the migrated table

    assert _counts(path)["moves"] > before
    # Re-running adds nothing: the PK survived the rewrite, so write_moves' OR IGNORE still dedups.
    after = _counts(path)["moves"]
    indexer.index(path)
    assert _counts(path)["moves"] == after


def test_rating_grid_change_rebuilds_aggregate(tmp_path):
    """Changing the bucket grid invalidates the aggregate on disk — buckets recorded under the old
    grid no longer mean what rating_bucket() says. The next index pass must notice from the grid
    stamped in `meta` and rematerialize, rather than folding new games onto stale buckets.

    The rebuild is detected by poisoning move_agg: an incremental fold would leave the bad row
    alone (or add to it), while a rematerialization discards it.
    """
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    _insert_game(conn, "A", GAME_A, wr=1600, br=1600)
    conn.close()
    indexer.index(path)
    expected = _move_agg(path)

    conn = db.connect(path)
    assert conn.execute(
        "SELECT value FROM meta WHERE key = ?", (db.MOVE_AGG_GRID,)).fetchone()[0] == db.rating_grid()
    # Claim the aggregate was built on a coarser grid, and leave a row that only a rebuild removes.
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, '1000/3000/100')", (db.MOVE_AGG_GRID,))
    conn.execute("INSERT INTO move_agg VALUES (0, 'e2e4', 7, 99, 99, 0, 0)")
    conn.commit()
    conn.close()

    indexer.index(path)  # no new games — the grid mismatch alone must force the rebuild

    assert _move_agg(path) == expected
    conn = db.connect(path)
    assert conn.execute(
        "SELECT value FROM meta WHERE key = ?", (db.MOVE_AGG_GRID,)).fetchone()[0] == db.rating_grid()
    conn.close()


def test_rebuild_changes_max_ply(tmp_path):
    path = str(tmp_path / "t.db")
    conn = db.connect(path)
    _insert_game(conn, "A", GAME_A)
    conn.close()
    indexer.index(path, max_ply=40)

    # Changing max_ply without --rebuild is refused...
    try:
        indexer.index(path, max_ply=1)
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError when changing max_ply without rebuild")

    # ...but a rebuild applies it: only the first ply is recorded, so just 2 positions / 1 move.
    indexer.index(path, max_ply=1, rebuild=True)
    counts = _counts(path)
    assert counts["positions"] == 2
    assert counts["moves"] == 1
    assert counts["game_facts"] == 1
