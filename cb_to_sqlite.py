# Full-database ChessBase -> SQLite converter.
#
# Unlike extract_filtered.py (which skips move-decoding for games that don't match a
# target list), this decodes every game — the expensive part — so it's parallelized
# across worker processes instead. Design:
#
#   - Storage: a single SQLite file with an indexed `games` table (white/black/eco/date),
#     so search/filtering stays available after conversion — this isn't a PGN dump, it's
#     a real queryable database.
#   - Resumability: an `import_progress` table tracks the last cbh record index fully
#     committed *for this source file's path*. Work is done in chunks; each chunk's rows
#     are inserted and the checkpoint advanced in the same SQLite transaction, so a
#     reboot mid-run resumes right after the last committed chunk, never re-doing (or
#     skipping) confirmed work.
#   - Cross-import dedup: every row's `game_hash` is a content hash (players, date,
#     result, moves) independent of which source database it came from. Insertion uses
#     INSERT OR IGNORE keyed on that hash, so importing a future database (e.g. a 2026
#     edition covering mostly the same games) only ever adds genuinely new games.
import argparse
import hashlib
import mmap
import os
import sqlite3
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(__file__))
import game
import header
import player
import tournament

RECORD_SIZE = 46

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY,
    game_hash TEXT UNIQUE NOT NULL,
    white TEXT, black TEXT,
    white_elo INTEGER, black_elo INTEGER,
    date TEXT, event TEXT, site TEXT, round TEXT,
    result TEXT, eco TEXT,
    moves TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_games_white ON games(white);
CREATE INDEX IF NOT EXISTS idx_games_black ON games(black);
CREATE INDEX IF NOT EXISTS idx_games_eco ON games(eco);
CREATE INDEX IF NOT EXISTS idx_games_date ON games(date);

CREATE TABLE IF NOT EXISTS import_progress (
    source_path TEXT PRIMARY KEY,
    total_records INTEGER NOT NULL,
    last_index INTEGER NOT NULL,
    games_written INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);
"""


def eco_from_bytes(b):
    v = int.from_bytes(b, "big")
    idx = v >> 7
    if idx == 0 or not (0 <= idx - 1 <= 499):
        return None
    idx -= 1
    return "ABCDE"[idx // 100] + "{:02d}".format(idx % 100)


def game_hash(white, black, date, result, moves_text):
    key = "|".join([white.strip().lower(), black.strip().lower(), date, result, moves_text])
    return hashlib.sha256(key.encode("utf-8", errors="replace")).hexdigest()


_START_POSITION = None


def _classical_start():
    global _START_POSITION
    if _START_POSITION is not None:
        return _START_POSITION
    cb_position = [
        [(game.W_ROOK, 0), (game.W_PAWN, 0), (0, None), (0, None), (0, None), (0, None), (game.B_PAWN, 0), (game.B_ROOK, 0)],
        [(game.W_KNIGHT, 0), (game.W_PAWN, 1), (0, None), (0, None), (0, None), (0, None), (game.B_PAWN, 1), (game.B_KNIGHT, 0)],
        [(game.W_BISHOP, 0), (game.W_PAWN, 2), (0, None), (0, None), (0, None), (0, None), (game.B_PAWN, 2), (game.B_BISHOP, 0)],
        [(game.W_QUEEN, 0), (game.W_PAWN, 3), (0, None), (0, None), (0, None), (0, None), (game.B_PAWN, 3), (game.B_QUEEN, 0)],
        [(game.W_KING, None), (game.W_PAWN, 4), (0, None), (0, None), (0, None), (0, None), (game.B_PAWN, 4), (game.B_KING, None)],
        [(game.W_BISHOP, 1), (game.W_PAWN, 5), (0, None), (0, None), (0, None), (0, None), (game.B_PAWN, 5), (game.B_BISHOP, 1)],
        [(game.W_KNIGHT, 1), (game.W_PAWN, 6), (0, None), (0, None), (0, None), (0, None), (game.B_PAWN, 6), (game.B_KNIGHT, 1)],
        [(game.W_ROOK, 1), (game.W_PAWN, 7), (0, None), (0, None), (0, None), (0, None), (game.B_PAWN, 7), (game.B_ROOK, 1)],
    ]
    piece_list = [None,
                  [(3, 0), None, None, None, None, None, None, None],
                  [(1, 0), (6, 0), None, None, None, None, None, None],
                  [(2, 0), (5, 0), None, None, None, None, None, None],
                  [(0, 0), (7, 0), None, None, None, None, None, None],
                  [(3, 7), None, None, None, None, None, None, None],
                  [(1, 7), (6, 7), None, None, None, None, None, None],
                  [(2, 7), (5, 7), None, None, None, None, None, None],
                  [(0, 7), (7, 7), None, None, None, None, None, None],
                  [(4, 0)], [(4, 7)],
                  [(0, 1), (1, 1), (2, 1), (3, 1), (4, 1), (5, 1), (6, 1), (7, 1)],
                  [(0, 6), (1, 6), (2, 6), (3, 6), (4, 6), (5, 6), (6, 6), (7, 6)]]
    _START_POSITION = (cb_position, piece_list)
    return _START_POSITION


def process_chunk(db_root, start_idx, end_idx):
    """Runs in a worker process: decodes cbh records [start_idx, end_idx) and returns
    (rows, error_count). Opens its own file handles — mmaps can't cross a process
    boundary on Windows (spawn, not fork), so each worker needs its own."""
    f_cbh = open(db_root + ".cbh", "rb")
    f_cbp = open(db_root + ".cbp", "rb")
    f_cbt = open(db_root + ".cbt", "rb")
    f_cbg = open(db_root + ".cbg", "rb")
    cbh_file = mmap.mmap(f_cbh.fileno(), 0, access=mmap.ACCESS_READ)
    cbp_file = mmap.mmap(f_cbp.fileno(), 0, access=mmap.ACCESS_READ)
    cbt_file = mmap.mmap(f_cbt.fileno(), 0, access=mmap.ACCESS_READ)
    cbg_file = mmap.mmap(f_cbg.fileno(), 0, access=mmap.ACCESS_READ)

    rows = []
    errors = 0

    for i in range(start_idx, end_idx):
        try:
            cbh_record = cbh_file[RECORD_SIZE * i:RECORD_SIZE * (i + 1)]
            if len(cbh_record) < RECORD_SIZE:
                continue
            if not header.is_game(cbh_record) or header.is_marked_as_deleted(cbh_record):
                continue

            white = player.get_name(cbp_file, header.get_whiteplayer_offset(cbh_record))
            black = player.get_name(cbp_file, header.get_blackplayer_offset(cbh_record))
            yy, mm, dd = header.get_yymmdd(cbh_record)
            date = "{:04d}.{:02d}.{:02d}".format(yy, mm, dd)
            result = header.get_result(cbh_record)
            eco = eco_from_bytes(cbh_record[35:37])
            w_elo, b_elo = header.get_ratings(cbh_record)
            event, site = tournament.get_event_site_totalrounds(
                cbt_file, header.get_tournament_offset(cbh_record))
            round_, subround = header.get_round_subround(cbh_record)
            round_str = "{}({})".format(round_, subround) if subround else str(round_)

            game_offset = header.get_game_offset(cbh_record)
            not_initial, not_encoded, is_960, special_encoding, game_len = \
                game.get_info_gamelen(cbg_file, game_offset)
            if not_encoded != 0 or is_960 or special_encoding:
                continue

            if not_initial:
                fen, cb_position, piece_list = game.decode_start_position(cbg_file, game_offset)
                pgn_game, err = game.decode(
                    cbg_file[game_offset + 4 + 28:game_offset + game_len], cb_position,
                    piece_list, fen=fen)
            else:
                cb_position, piece_list = _classical_start()
                # decode() mutates the position/piece-list structures it's handed —
                # each game needs its own copy of the shared classical starting setup.
                cb_position = [row[:] for row in cb_position]
                piece_list = [None if pl is None else pl[:] for pl in piece_list]
                pgn_game, err = game.decode(
                    cbg_file[game_offset + 4:game_offset + game_len], cb_position, piece_list)

            if pgn_game is None:
                if err:
                    errors += 1
                continue

            moves_text = str(pgn_game.mainline())
            rows.append((
                game_hash(white, black, date, result, moves_text),
                white, black, w_elo or None, b_elo or None,
                date, event, site, round_str, result, eco, moves_text,
            ))
        except Exception:
            errors += 1
            continue

    f_cbh.close(); f_cbp.close(); f_cbt.close(); f_cbg.close()
    return rows, errors


def main():
    ap = argparse.ArgumentParser(description="Convert a full ChessBase .cbh database into a "
                                              "resumable, deduped, searchable SQLite database.")
    ap.add_argument("cbh_path")
    ap.add_argument("sqlite_path")
    ap.add_argument("--workers", type=int, default=max(1, os.cpu_count() - 1))
    ap.add_argument("--chunk-size", type=int, default=4000)
    ap.add_argument("--limit", type=int, default=None,
                     help="stop after this many source records (testing only)")
    args = ap.parse_args()

    db_root = args.cbh_path[:-4] if args.cbh_path.endswith(".cbh") else args.cbh_path
    source_key = os.path.abspath(db_root)

    con = sqlite3.connect(args.sqlite_path)
    con.executescript(SCHEMA)
    con.commit()

    total_records = os.path.getsize(db_root + ".cbh") // RECORD_SIZE
    if args.limit is not None:
        total_records = min(total_records, args.limit)

    row = con.execute(
        "SELECT last_index FROM import_progress WHERE source_path = ?", (source_key,)
    ).fetchone()
    start_at = row[0] + 1 if row else 1
    if row is None:
        con.execute(
            "INSERT INTO import_progress (source_path, total_records, last_index, updated_at) "
            "VALUES (?, ?, 0, datetime('now'))",
            (source_key, total_records),
        )
        con.commit()

    if start_at > total_records:
        print("Nothing to do — already fully imported ({} records).".format(total_records))
        return

    print("source..........: {}".format(source_key))
    print("sqlite db........: {}".format(args.sqlite_path))
    print("total records....: {}".format(total_records))
    print("resuming from....: {}".format(start_at))
    print("workers..........: {}".format(args.workers))

    chunks = [(s, min(s + args.chunk_size, total_records + 1))
              for s in range(start_at, total_records + 1, args.chunk_size)]

    written_total = con.execute(
        "SELECT games_written FROM import_progress WHERE source_path = ?", (source_key,)
    ).fetchone()[0]
    errors_total = con.execute(
        "SELECT errors FROM import_progress WHERE source_path = ?", (source_key,)
    ).fetchone()[0]

    t0 = time.time()
    done_records = start_at - 1

    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        # Keep a bounded window of in-flight chunks rather than submitting all of them
        # up front — with 10M+ games the chunk list itself is fine in memory, but this
        # caps how many *decoded result sets* can sit in memory awaiting commit.
        next_submit_idx = 0
        inflight_limit = args.workers * 3
        futures = {}  # future -> chunk index

        def submit(chunk_idx):
            s, e = chunks[chunk_idx]
            futures[pool.submit(process_chunk, db_root, s, e)] = chunk_idx

        while next_submit_idx < len(chunks) and len(futures) < inflight_limit:
            submit(next_submit_idx)
            next_submit_idx += 1

        # Chunks must be committed in order (chunk 0, then 1, then 2, ...) so the
        # checkpoint (last_index) always advances contiguously — a chunk that finishes
        # early just waits in `pending` for the ones ahead of it.
        pending = {}
        next_to_commit = 0

        while futures:
            fut = next(as_completed(list(futures.keys())))
            chunk_idx = futures.pop(fut)
            pending[chunk_idx] = fut.result()

            if next_submit_idx < len(chunks):
                submit(next_submit_idx)
                next_submit_idx += 1

            while next_to_commit in pending:
                rows, errors = pending.pop(next_to_commit)
                cur = con.executemany(
                    "INSERT OR IGNORE INTO games "
                    "(game_hash, white, black, white_elo, black_elo, date, event, site, "
                    " round, result, eco, moves) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    rows,
                )
                written_total += cur.rowcount
                errors_total += errors
                done_records = chunks[next_to_commit][1] - 1
                con.execute(
                    "UPDATE import_progress SET last_index=?, games_written=?, errors=?, "
                    "updated_at=datetime('now') WHERE source_path=?",
                    (done_records, written_total, errors_total, source_key),
                )
                con.commit()

                elapsed = time.time() - t0
                rate = (done_records - (start_at - 1)) / elapsed if elapsed > 0 else 0
                remaining = total_records - done_records
                eta_min = (remaining / rate / 60) if rate > 0 else float("inf")
                print("\r{}/{} records  ({} games written, {} errors)  "
                      "{:.0f} rec/s  ETA {:.0f} min".format(
                          done_records, total_records, written_total, errors_total,
                          rate, eta_min), end="", flush=True)

                next_to_commit += 1

    print()
    print("done. total games in db: {}".format(
        con.execute("SELECT COUNT(*) FROM games").fetchone()[0]))
    con.close()


if __name__ == "__main__":
    main()
