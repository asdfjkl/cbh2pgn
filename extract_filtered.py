# Extracts small per-player and per-opening PGN files out of a huge ChessBase database,
# without paying the cost of fully decoding all ~9M games' moves. Player name and ECO code
# both live in the cheap 46-byte .cbh index record, so every game can be screened against
# the target players/openings using only header + player-name lookups; move decoding (the
# slow part, since it walks the underlying tree structure in .cbg) only runs for games that
# actually matched something.
import mmap
import os
import re
import struct
import sys
from binascii import hexlify

sys.path.insert(0, os.path.dirname(__file__))
import game
import header
import player
import tournament
import chess.pgn
from tqdm import tqdm

# --- targets --------------------------------------------------------------

# A bare surname (e.g. "Carlsen") matches *any* player with that last name — the
# database has a completely unrelated "Carlsen, Morten" alongside Magnus. Every entry
# here is "Surname, FirstnamePrefix" so the substring check below can't cross-match.
FAMOUS_PLAYERS = [
    "Carlsen, Magnus", "Kasparov, Garry", "Fischer, Robert", "Tal, Mi",
    "Karpov, Anatoly", "Anand, Viswanathan", "Capablanca, Jose",
    "Alekhine, Alexander", "Botvinnik, Mikhail", "Spassky, Boris",
    "Kramnik, Vladimir", "Nakamura, Hikaru", "Caruana, Fabiano",
    "Ding, Liren", "Nepomniachtchi, Ian", "Firouzja, Alireza",
    "Polgar, Judit", "Morphy, Paul", "Nimzowitsch, Aron", "Petrosian, Tigran",
    "Smyslov, Vassily", "Euwe, Max", "Lasker, Emanuel", "Steinitz, William",
    "Aronian, Levon", "Giri, Anish", "So, Wesley", "Grischuk, Alexander",
    "Ivanchuk, Vassily", "Topalov, Veselin",
]

# (label, eco_low, eco_high) — inclusive; eco expressed as "A00".."E99" sorted lexically works
# since letter+2digits compares correctly as a plain string.
OPENINGS = [
    # Narrower/more specific ranges must come before the broader ones they nest inside
    # (e.g. Slav's D10-D19 sits entirely within the old, too-broad Queen's Gambit range) —
    # opening_for() returns the first match, so order here fixes what overlap alone can't.
    ("Sicilian Defense", "B20", "B99"),
    ("Caro-Kann Defense", "B10", "B19"),
    ("Pirc Defense", "B07", "B09"),
    ("Scandinavian Defense", "B01", "B01"),
    ("French Defense", "C00", "C19"),
    ("Ruy Lopez", "C60", "C99"),
    ("Italian Game", "C50", "C59"),
    ("Slav Defense", "D10", "D19"),
    ("Grunfeld Defense", "D70", "D99"),
    ("Queens Gambit", "D06", "D09"),
    ("Queens Gambit", "D20", "D69"),
    ("Kings Indian Defense", "E60", "E99"),
    ("Nimzo-Indian Defense", "E20", "E59"),
    ("English Opening", "A10", "A39"),
]

OUT_DIR = sys.argv[3] if len(sys.argv) > 3 else "out"
os.makedirs(os.path.join(OUT_DIR, "players"), exist_ok=True)
os.makedirs(os.path.join(OUT_DIR, "openings"), exist_ok=True)


def eco_from_bytes(b):
    """Ofs 35 len 2 of a cbh record: bits 7-15 = eco index (0=unset,1=A00,...500=E99),
    bits 0-6 = sub-eco. Returns 'A00'-style string, or None if unset."""
    v = struct.unpack(">H", b)[0]
    idx = v >> 7
    if idx == 0:
        return None
    idx -= 1
    # Values outside A00-E99 (idx 0-499) show up on some records — malformed/legacy
    # entries, not a real ECO code — treat them the same as "no ECO" rather than crash.
    if not (0 <= idx <= 499):
        return None
    letter = "ABCDE"[idx // 100]
    return "{}{:02d}".format(letter, idx % 100)


def matches_player(name, needle):
    return needle.lower() in name.lower()


def opening_for(eco):
    if eco is None:
        return None
    for label, lo, hi in OPENINGS:
        if lo <= eco <= hi:
            return label
    return None


def safe_filename(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_")


def main():
    db_root = sys.argv[1]
    if db_root.endswith(".cbh"):
        db_root = db_root[:-4]

    f_cbh = open(db_root + ".cbh", "rb")
    f_cbp = open(db_root + ".cbp", "rb")
    f_cbt = open(db_root + ".cbt", "rb")
    f_cbg = open(db_root + ".cbg", "rb")
    cbh_file = mmap.mmap(f_cbh.fileno(), 0, access=mmap.ACCESS_READ)
    cbp_file = mmap.mmap(f_cbp.fileno(), 0, access=mmap.ACCESS_READ)
    cbt_file = mmap.mmap(f_cbt.fileno(), 0, access=mmap.ACCESS_READ)
    cbg_file = mmap.mmap(f_cbg.fileno(), 0, access=mmap.ACCESS_READ)

    per_player_cap = int(sys.argv[2]) if len(sys.argv) > 2 else 200
    per_opening_cap = per_player_cap

    player_exporters = {}
    player_counts = {p: 0 for p in FAMOUS_PLAYERS}
    opening_exporters = {}
    opening_counts = {label: 0 for label, _, _ in OPENINGS}

    def exporter_for(bucket, key, subdir):
        if key not in bucket:
            path = os.path.join(OUT_DIR, subdir, safe_filename(key) + ".pgn")
            f = open(path, "w", encoding="utf-8")
            bucket[key] = chess.pgn.FileExporter(f)
        return bucket[key]

    nr_records = len(cbh_file) // 46
    matched = 0

    for i in tqdm(range(1, nr_records), desc="scanning"):
        # Stop early once every target bucket is full — no need to scan all 9M records
        # if the famous players + listed openings all filled up long before the end.
        if (all(c >= per_player_cap for c in player_counts.values())
                and all(c >= per_opening_cap for c in opening_counts.values())):
            break

        cbh_record = cbh_file[46 * i:46 * (i + 1)]
        if not header.is_game(cbh_record) or header.is_marked_as_deleted(cbh_record):
            continue

        offset_white = header.get_whiteplayer_offset(cbh_record)
        white_name = player.get_name(cbp_file, offset_white)
        offset_black = header.get_blackplayer_offset(cbh_record)
        black_name = player.get_name(cbp_file, offset_black)

        eco = eco_from_bytes(cbh_record[35:37])
        opening_label = opening_for(eco)

        wanted_players = [p for p in FAMOUS_PLAYERS
                          if player_counts[p] < per_player_cap
                          and (matches_player(white_name, p) or matches_player(black_name, p))]
        wanted_opening = (opening_label if opening_label is not None
                          and opening_counts[opening_label] < per_opening_cap else None)

        if not wanted_players and wanted_opening is None:
            continue

        game_offset = header.get_game_offset(cbh_record)
        not_initial, not_encoded, is_960, special_encoding, game_len = \
            game.get_info_gamelen(cbg_file, game_offset)
        if not_encoded != 0 or is_960 or special_encoding:
            continue

        try:
            if not_initial:
                fen, cb_position, piece_list = game.decode_start_position(cbg_file, game_offset)
                pgn_game, err = game.decode(
                    cbg_file[game_offset + 4 + 28:game_offset + game_len], cb_position,
                    piece_list, fen=fen)
            else:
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
                pgn_game, err = game.decode(
                    cbg_file[game_offset + 4:game_offset + game_len], cb_position, piece_list)
        except Exception:
            continue

        if pgn_game is None:
            continue

        yy, mm, dd = header.get_yymmdd(cbh_record)
        date = "{:04d}.{:02d}.{:02d}".format(yy or 0, mm or 0, dd or 0).replace(".00.", ".??.").replace(".0000.", "????.")
        tournament_offset = header.get_tournament_offset(cbh_record)
        event, site = tournament.get_event_site_totalrounds(cbt_file, tournament_offset)
        w_elo, b_elo = header.get_ratings(cbh_record)

        pgn_game.headers["White"] = white_name
        pgn_game.headers["Black"] = black_name
        pgn_game.headers["Date"] = date
        pgn_game.headers["Result"] = header.get_result(cbh_record)
        pgn_game.headers["Event"] = event
        pgn_game.headers["Site"] = site
        if eco:
            pgn_game.headers["ECO"] = eco
        if w_elo:
            pgn_game.headers["WhiteElo"] = str(w_elo)
        if b_elo:
            pgn_game.headers["BlackElo"] = str(b_elo)

        for p in wanted_players:
            exp = exporter_for(player_exporters, p, "players")
            pgn_game.accept(exp)
            player_counts[p] += 1
        if wanted_opening is not None:
            exp = exporter_for(opening_exporters, wanted_opening, "openings")
            pgn_game.accept(exp)
            opening_counts[wanted_opening] += 1
        matched += 1

    print("\nmatched games written:", matched)
    print("\nper player:")
    for p, c in player_counts.items():
        print(" ", p, c)
    print("\nper opening:")
    for o, c in opening_counts.items():
        print(" ", o, c)


if __name__ == "__main__":
    main()
