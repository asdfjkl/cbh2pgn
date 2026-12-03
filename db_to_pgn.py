# Exports games from the SQLite chess database back out as a standard .pgn file.
# The `moves` column stores bare SAN movetext (no headers, no trailing result token —
# that's how python-chess's game.mainline() renders it), so this rebuilds a proper
# PGN record per row: headers block, blank line, movetext, then the result appended
# at the end of the moves line as PGN requires.
import argparse
import sqlite3
import sys


def esc(s):
    # PGN header values are quoted strings; a literal " or \ inside one must be
    # backslash-escaped or the file isn't valid PGN.
    return str(s).replace("\\", "\\\\").replace('"', '\\"')


def main():
    ap = argparse.ArgumentParser(
        description="Export games from the chess SQLite database as PGN.")
    ap.add_argument("db_path")
    ap.add_argument("output_pgn")
    ap.add_argument("--where", default="1=1",
                     help="SQL WHERE clause, e.g. \"white LIKE '%%Carlsen, Magnus%%'\" "
                          "or \"eco BETWEEN 'B20' AND 'B99'\"")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args()

    # busy_timeout lets a read wait out a brief writer lock (e.g. the ongoing full
    # import committing a chunk) instead of immediately failing with "database is locked".
    con = sqlite3.connect(args.db_path, timeout=30)
    con.execute("PRAGMA busy_timeout = 30000")

    sql = ("SELECT white, black, white_elo, black_elo, date, event, site, round, "
           "result, eco, moves FROM games WHERE " + args.where)
    if args.limit:
        sql += " LIMIT {}".format(args.limit)

    count = 0
    with open(args.output_pgn, "w", encoding="utf-8") as out:
        for white, black, w_elo, b_elo, date, event, site, rnd, result, eco, moves in con.execute(sql):
            out.write('[Event "{}"]\n'.format(esc(event or "?")))
            out.write('[Site "{}"]\n'.format(esc(site or "?")))
            out.write('[Date "{}"]\n'.format(esc(date or "????.??.??")))
            out.write('[Round "{}"]\n'.format(esc(rnd or "?")))
            out.write('[White "{}"]\n'.format(esc(white or "?")))
            out.write('[Black "{}"]\n'.format(esc(black or "?")))
            out.write('[Result "{}"]\n'.format(esc(result or "*")))
            if eco:
                out.write('[ECO "{}"]\n'.format(esc(eco)))
            if w_elo:
                out.write('[WhiteElo "{}"]\n'.format(w_elo))
            if b_elo:
                out.write('[BlackElo "{}"]\n'.format(b_elo))
            out.write("\n")
            out.write((moves or "").strip())
            out.write(" " + (result or "*") + "\n\n")
            count += 1

    print("wrote {} games to {}".format(count, args.output_pgn), file=sys.stderr)


if __name__ == "__main__":
    main()
