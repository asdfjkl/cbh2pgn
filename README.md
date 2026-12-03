# cbh2pgn

## About

A small python script that converts chess databases 
stored in the `.cbh` file format to `.pgn`. The tool is currently very limited:

- converts only standard games - no `Chess960`
- only the moves (including variations) of a game plus the following meta-info is converted:
  - Event
  - Site
  - Date
  - Round (plus subround if exists)
  - White player name
  - Black player name
  - Result
  - White Elo
  - Black Elo
- in particular, as of now, *no* game annotations are converted

## Installation and Use (on Ubuntu)

As python is quite slow, I recommend using `pypy` instead of `cpython`. 
Even with `pypy`, a database with 9 million games takes approximately 8 hours to convert.

For comparison (reading and writing from/to SSD):
- with `pypy` 300 to 400 games per second (after a few seconds, when JIT kicks in)
- with `cpython` 20 to 60 games per second

### Using `pypy`

Install `python`, `pypy`, `pip`, and `python-chess`:

- `sudo apt install pypy3`
- `sudo apt install python3-pip`
- `pypy3 -mpip install -U pip wheel`
- `pypy3 -mpip install python-chess`

Download `cbh2pgn` [here](https://github.com/asdfjkl/cbh2pgn/releases)
and unzip to `myfolder`, then

- `cd myfolder`
- `pypy3 cbh2pgn.py -i your_database.cbh -o output.pgn`

This will create `output.pgn`

### Using `cpython`

Note that this will be too slow for large databases.

Install `python`, `pip`, and `python-chess`:

- `sudo apt install python3`
- `sudo apt install python3-pip`
- `pip3 install python-chess`

Download `cbh2pgn` [here](https://github.com/asdfjkl/cbh2pgn/releases)
and unzip to `myfolder`, then

- `cd myfolder`
- `python3 cbh2pgn.py -i your_database.cbh -o output.pgn`

This will create `output.pgn`

## Scripts for large databases

These scripts build on the cbh2pgn decoder. `cb_to_sqlite.py` has been used on a database with 10,549,139 index records: 10,544,548 games were written, with no decode errors counted.

    pip install python-chess tqdm

| Script | What it does |
|---|---|
| `cb_to_sqlite.py` | Converts a whole `.cbh` database into an indexed SQLite file, using several processes. It resumes after interruption and skips duplicate games. |
| `db_to_pgn.py` | Exports games from that SQLite file as PGN, with an optional filter. |
| `extract_filtered.py` | Writes small PGN files for selected players and openings without decoding every game. |

    python cb_to_sqlite.py path/to/base.cbh games.sqlite
    python db_to_pgn.py games.sqlite carlsen.pgn --where "white LIKE 'Carlsen, Magnus%' OR black LIKE 'Carlsen, Magnus%'"
    python extract_filtered.py path/to/base.cbh 200 out

`--where` is placed into the SQL query as written, so do not pass it text from other people.

## License

Copyright (c) 2022 Dominik Klein. Licensed under MIT (see file LICENSE)