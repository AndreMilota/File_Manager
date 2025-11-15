"""
summarize_database.py

Summarize a SQLite database file.

For the database:
    - Print file size in bytes.
    - Print a 16-bit "short hash" (4 hex digits) of the entire file.

For each table:
    - Print table name.
    - Print number of rows and columns.
    - Print column names.
    - Print a 16-bit "short hash" of the table contents.
    - Print a 16-bit "short hash" for each column (based on its values).

If a table named 'files' exists and has a 'hidden' column, also:
    - Print the total number of hidden files (hidden = 1).

Default DB path: "file_database.sqlite" in the same directory as this script,
but you can also pass a custom path on the command line:

    python summarize_database.py
    python summarize_database.py path/to/other_database.sqlite
"""

import hashlib
import sqlite3
import sys
from pathlib import Path
from typing import List, Tuple, Dict


# ---------------------------------------------------------------------------
# Small helper: turn a hasher into a short 16-bit hex string (4 hex chars)
# ---------------------------------------------------------------------------

def short_hash_from_hasher(hasher: hashlib._hashlib.HASH, hex_digits: int = 4) -> str:
    """
    Convert a hashlib hasher into a short hex string.

    hex_digits=4 -> 16 bits (4 hex chars).
    """
    full_hex = hasher.hexdigest()
    return full_hex[:hex_digits]


# ---------------------------------------------------------------------------
# File-level helpers
# ---------------------------------------------------------------------------

def get_db_path_from_args(argv: List[str]) -> Path:
    """
    Decide which database file to use.

    If an argument is given, treat it as the DB path.
    Otherwise, default to "file_database.sqlite" next to this script.
    """
    script_dir = Path(__file__).resolve().parent
    default_db = script_dir / "file_database.sqlite"

    if len(argv) >= 2:
        return Path(argv[1])
    return default_db


def get_file_size(path: Path) -> int:
    """Return file size in bytes."""
    return path.stat().st_size


def short_hash_file(path: Path, chunk_size: int = 1 << 20) -> str:
    """
    Compute a 16-bit "short hash" (4 hex digits) of an entire file,
    using SHA-256 internally.
    """
    hasher = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return short_hash_from_hasher(hasher, hex_digits=4)


# ---------------------------------------------------------------------------
# Database / table helpers
# ---------------------------------------------------------------------------

def get_connection(db_path: Path) -> sqlite3.Connection:
    """
    Open a SQLite connection with row_factory for named access.
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def get_table_names(conn: sqlite3.Connection) -> List[str]:
    """
    Return a list of user table names (excluding SQLite internal tables).
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT name
        FROM sqlite_master
        WHERE type = 'table'
          AND name NOT LIKE 'sqlite_%'
        ORDER BY name;
        """
    )
    return [row["name"] for row in cur.fetchall()]


def get_table_dimensions_and_columns(
    conn: sqlite3.Connection,
    table_name: str,
) -> Tuple[int, int, List[str]]:
    """
    Return (n_rows, n_cols, column_names) for a given table.
    """
    cur = conn.cursor()

    # Get one row to infer column names
    cur.execute(f"SELECT * FROM {table_name} LIMIT 1;")
    col_names = [desc[0] for desc in cur.description] if cur.description else []

    # Count rows
    cur.execute(f"SELECT COUNT(*) AS cnt FROM {table_name};")
    n_rows = int(cur.fetchone()["cnt"])

    n_cols = len(col_names)
    return n_rows, n_cols, col_names


def row_to_bytes(row: sqlite3.Row, col_names: List[str]) -> bytes:
    """
    Convert a sqlite3.Row into a canonical bytes representation based
    on the given column names.

    We serialize as a tab-separated text line, with explicit NULL marker.
    """
    parts = []
    for name in col_names:
        value = row[name]
        if value is None:
            parts.append("<NULL>")
        else:
            parts.append(str(value))
    line = "\t".join(parts)
    return line.encode("utf-8")


def hash_table_and_columns(
    conn: sqlite3.Connection,
    table_name: str,
) -> Tuple[str, Dict[str, str]]:
    """
    Compute a short 16-bit "hash" for the entire table content and
    a short 16-bit "hash" for each column.

    Internally uses SHA-256 but truncates to 4 hex digits.

    Returns:
        (table_hash, column_hashes)

        where column_hashes is a dict:
            { column_name: short_hex, ... }
    """
    cur = conn.cursor()
    cur.execute(f"SELECT * FROM {table_name};")

    # Column names in the order returned by SELECT
    col_names = [desc[0] for desc in cur.description] if cur.description else []

    table_hasher = hashlib.sha256()
    col_hashers: Dict[str, hashlib._hashlib.HASH] = {
        name: hashlib.sha256() for name in col_names
    }

    for row in cur:
        # Table-level hash: hash the whole row as a single line
        row_bytes = row_to_bytes(row, col_names)
        table_hasher.update(row_bytes + b"\n")

        # Column-level hashes: hash each column's value separately
        for name in col_names:
            value = row[name]
            if value is None:
                token = "<NULL>"
            else:
                token = str(value)
            col_hashers[name].update(token.encode("utf-8") + b"\n")

    table_hash_short = short_hash_from_hasher(table_hasher, hex_digits=4)
    column_hashes_short = {
        name: short_hash_from_hasher(h, hex_digits=4)
        for name, h in col_hashers.items()
    }

    return table_hash_short, column_hashes_short


# ---------------------------------------------------------------------------
# Hidden files helper
# ---------------------------------------------------------------------------

def get_hidden_file_count(conn: sqlite3.Connection) -> int:
    """
    If a table named 'files' exists and has a 'hidden' column, return
    COUNT(*) WHERE hidden = 1. Otherwise, return 0.
    """
    cur = conn.cursor()

    # Check if 'files' table exists
    cur.execute(
        """
        SELECT name
        FROM sqlite_master
        WHERE type = 'table' AND name = 'files';
        """
    )
    row = cur.fetchone()
    if row is None:
        return 0

    # Check if 'hidden' column exists in 'files' table
    cur.execute("PRAGMA table_info(files);")
    cols = [r["name"] for r in cur.fetchall()]
    if "hidden" not in cols:
        return 0

    # Count hidden files
    cur.execute("SELECT COUNT(*) AS c FROM files WHERE hidden = 1;")
    result = cur.fetchone()
    return int(result["c"]) if result is not None else 0


# ---------------------------------------------------------------------------
# Main summarization routine
# ---------------------------------------------------------------------------

def summarize_database(db_path: Path) -> None:
    """
    Summarize the given SQLite database:
      - file size and 16-bit short hash of the DB file
      - total hidden files (if files.hidden exists)
      - for each table: dimensions, column names, short table hash, short column hashes
    """
    if not db_path.exists():
        print(f"ERROR: Database file not found: {db_path}")
        return

    print(f"Database path: {db_path}")
    size = get_file_size(db_path)
    print(f"File size: {size} bytes")

    db_hash_short = short_hash_file(db_path)
    print(f"Database file short hash (16-bit): {db_hash_short}")
    print()

    conn = get_connection(db_path)
    try:
        # Hidden file count (only meaningful if our schema has files.hidden)
        hidden_count = get_hidden_file_count(conn)
        print(f"Hidden files (files.hidden = 1): {hidden_count}")
        print()

        table_names = get_table_names(conn)
        if not table_names:
            print("No user tables found in this database.")
            return

        print("Tables found:")
        for name in table_names:
            print(f"  - {name}")
        print()

        for table_name in table_names:
            print(f"=== Table: {table_name} ===")

            n_rows, n_cols, col_names = get_table_dimensions_and_columns(conn, table_name)
            print(f"  Rows:    {n_rows}")
            print(f"  Columns: {n_cols}")
            print(f"  Column names: {', '.join(col_names) if col_names else '(none)'}")

            print("  Computing 16-bit table and column hashes (SHA-256 truncated)...")
            table_hash, column_hashes = hash_table_and_columns(conn, table_name)
            print(f"  Table short hash: {table_hash}")
            print("  Column short hashes:")
            for col_name in col_names:
                ch = column_hashes.get(col_name, "(none)")
                print(f"    {col_name}: {ch}")
            print()

    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    db_path = get_db_path_from_args(sys.argv)
    summarize_database(db_path)
