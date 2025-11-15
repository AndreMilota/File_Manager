"""
fs_load.py

High-level loader that ties fs_reader and FSDatabase together.

Usage pattern:
    from fs_load import scan_path_into_db

    scan_path_into_db(
        root_path="C:\\Users\\owner",
        db_path="file_index.sqlite",
    )

This will:
    - Create/open the database at db_path.
    - Upsert the volume row based on the given root_path.
    - Recursively scan all files under root_path.
    - Upsert directories and files into the DB.
    - Use directory-level scan markers so presence_state is updated cleanly.
"""

import os
from pathlib import Path
from typing import Optional

from fs_reader import (
    get_volume_info,
    iter_files,
    collect_full_record,
    directory_fingerprint,
)
from fs_database import FSDatabase


def _normalize_dir_path(path: str) -> str:
    """
    Normalize a directory path to the same style fs_reader uses
    in build_identity: absolute, with forward slashes.
    """
    p = Path(path).resolve()
    # Path.as_posix() gives us forward slashes on all platforms.
    return p.as_posix()


def scan_path_into_db(root_path: str, db_path: str) -> FSDatabase:
    """
    Scan all files under root_path and load/update them into the SQLite
    database at db_path.

    - If the database does not exist, it is created.
    - Volume metadata is upserted into 'volumes'.
    - Directories are upserted into 'directories'.
    - Files are upserted into 'files'.
    - presence_state is maintained using the directory-level scan protocol.

    Returns:
        The FSDatabase instance, so you can run queries immediately if desired.
    """
    # Normalize root_path and ensure it's absolute.
    root_path = os.path.abspath(root_path)

    # Create/open the database (this will create tables if needed).
    db = FSDatabase(db_path)

    # ------------------------------------------------------------------ #
    # Volume: discover and upsert
    # ------------------------------------------------------------------ #
    vinfo = get_volume_info(root_path)
    volume_id = db.upsert_volume(
        volume_key=vinfo["volume_key"],
        root_path=vinfo.get("root_path"),
        label=vinfo.get("label"),
        filesystem=vinfo.get("filesystem"),
        serial_number=vinfo.get("serial_number"),
    )

    # ------------------------------------------------------------------ #
    # Directory + file scan
    #
    # We iterate using fs_reader.iter_files(), and for each directory
    # we:
    #   - upsert a directories row
    #   - begin_directory_scan()
    #   - upsert all file records
    #   - end_directory_scan(completed=True) when we move to a new dir
    # ------------------------------------------------------------------ #

    current_dir_raw: Optional[str] = None
    current_dir_id: Optional[int] = None

    for dir_path_raw, entry, st in iter_files(root_path):
        # New directory? Finish the previous one and start a new scan.
        if dir_path_raw != current_dir_raw:
            if current_dir_id is not None:
                # We completed scanning all files that iter_files gave us
                # for the previous directory.
                db.end_directory_scan(current_dir_id, completed=True)

            # Start tracking the new directory.
            current_dir_raw = dir_path_raw
            dir_norm = _normalize_dir_path(dir_path_raw)
            dir_fp = directory_fingerprint(dir_path_raw)

            directory_id = db.upsert_directory(
                volume_id=volume_id,
                dir_path=dir_norm,
                dir_fingerprint=dir_fp,
            )
            db.begin_directory_scan(directory_id)
            current_dir_id = directory_id

        # Build a full file record for this entry.
        rec = collect_full_record(dir_path_raw, entry, st)

        # Optional sanity check: ensure normalization matches
        # what we put into the directories table. You can comment
        # this out if you like.
        # if rec.get("dir_path") != dir_norm:
        #     raise RuntimeError(
        #         f"Directory normalization mismatch: {rec.get('dir_path')} vs {dir_norm}"
        #     )

        # Upsert the file row for this directory.
        if current_dir_id is None:
            # This should not happen, but guard just in case.
            raise RuntimeError("scan_path_into_db: directory_id is None while scanning files")

        db.upsert_file_record(
            directory_id=current_dir_id,
            record=rec,
        )

    # Finish the last directory (if there was at least one).
    if current_dir_id is not None:
        db.end_directory_scan(current_dir_id, completed=True)

    return db


"""
fs_load.py

High-level loader that ties fs_reader and FSDatabase together.

Usage pattern (from Python code):
    from fs_load import scan_path_into_db

    scan_path_into_db(
        root_path="C:\\Users\\owner",
        db_path="file_database.sqlite",
    )

If run as a script with no arguments:
    - Scans the current user's Downloads folder.
    - Creates/updates "file_database.sqlite" in the current working directory.
"""

import os
from pathlib import Path
from typing import Optional

from fs_reader import (
    get_volume_info,
    iter_files,
    collect_full_record,
    directory_fingerprint,
)
from fs_database import FSDatabase


def _normalize_dir_path(path: str) -> str:
    """
    Normalize a directory path to the same style fs_reader uses
    in build_identity: absolute, with forward slashes.
    """
    p = Path(path).resolve()
    return p.as_posix()


def scan_path_into_db(root_path: str, db_path: str) -> FSDatabase:
    """
    Scan all files under root_path and load/update them into the SQLite
    database at db_path.

    - If the database does not exist, it is created.
    - Volume metadata is upserted into 'volumes'.
    - Directories are upserted into 'directories'.
    - Files are upserted into 'files'.
    - presence_state is maintained using the directory-level scan protocol.

    Returns:
        The FSDatabase instance, so you can run queries immediately if desired.
    """
    root_path = os.path.abspath(root_path)

    db = FSDatabase(db_path)

    # ----- Volume -------------------------------------------------------
    vinfo = get_volume_info(root_path)
    volume_id = db.upsert_volume(
        volume_key=vinfo["volume_key"],
        root_path=vinfo.get("root_path"),
        label=vinfo.get("label"),
        filesystem=vinfo.get("filesystem"),
        serial_number=vinfo.get("serial_number"),
    )

    # ----- Directories + files -----------------------------------------
    current_dir_raw: Optional[str] = None
    current_dir_id: Optional[int] = None

    for dir_path_raw, entry, st in iter_files(root_path):
        # New directory? Finish the previous one and start a new scan.
        if dir_path_raw != current_dir_raw:
            if current_dir_id is not None:
                db.end_directory_scan(current_dir_id, completed=True)

            current_dir_raw = dir_path_raw
            dir_norm = _normalize_dir_path(dir_path_raw)
            dir_fp = directory_fingerprint(dir_path_raw)

            directory_id = db.upsert_directory(
                volume_id=volume_id,
                dir_path=dir_norm,
                dir_fingerprint=dir_fp,
            )
            db.begin_directory_scan(directory_id)
            current_dir_id = directory_id

        rec = collect_full_record(dir_path_raw, entry, st)

        if current_dir_id is None:
            raise RuntimeError("scan_path_into_db: directory_id is None while scanning files")

        db.upsert_file_record(
            directory_id=current_dir_id,
            record=rec,
        )

    if current_dir_id is not None:
        db.end_directory_scan(current_dir_id, completed=True)

    return db

# ---------------------------------------------------------------------- #
# CLI entry point
# ---------------------------------------------------------------------- #

if __name__ == "__main__":
    import sys

    # Root to scan: user's real Downloads folder
    downloads_dir = Path.home() / "Downloads"
    default_root = str(downloads_dir)

    # DB location: project folder (same directory as this script)
    script_dir = Path(__file__).resolve().parent
    default_db = str(script_dir / "file_database.sqlite")

    if len(sys.argv) >= 2:
        root = sys.argv[1]
    else:
        root = default_root

    if len(sys.argv) >= 3:
        db_file = sys.argv[2]
    else:
        db_file = default_db

    print(f"Scanning {root!r} into database {db_file!r} ...")
    db_instance = scan_path_into_db(root, db_file)
    print("Scan completed.")
