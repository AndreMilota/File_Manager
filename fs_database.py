"""
fs_database.py

SQLite wrapper for the Agentic File Manager.

Responsibilities:
- Create and maintain the "volumes" and "files" tables.
- Provide convenient methods to upsert volumes and file records.
- Handle tracking fields (first_seen_ts, last_seen_ts, is_missing, file_fingerprint).

This module does NOT talk to the filesystem directly.
A separate module should:
    - use fs_reader.iter_full_records(...)
    - call FSDatabase.upsert_volume(...)
    - call FSDatabase.upsert_file_record(...)
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Optional


def compute_fast_fingerprint(size_bytes: int, mtime_ns: int) -> str:
    """
    Mirror of fs_reader.compute_fast_fingerprint, duplicated here
    so the DB layer can compute fingerprints even if the caller
    forgets to.
    """
    return f"{size_bytes}:{mtime_ns}"


class FSDatabase:
    """
    Thin convenience wrapper around a SQLite database that stores:

        - volumes: physical/logical disks
        - files:    files found on those volumes

    File records are fed in from fs_reader.collect_full_record() and related
    functions in a higher-level module.
    """

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._init_pragmas()
        self._create_schema()

    # ------------------------------------------------------------------ #
    # Basic internals
    # ------------------------------------------------------------------ #

    @property
    def connection(self) -> sqlite3.Connection:
        """Expose the raw connection for ad-hoc queries if needed."""
        return self._conn

    def close(self) -> None:
        self._conn.close()

    def _init_pragmas(self) -> None:
        cur = self._conn.cursor()
        cur.executescript(
            """
            PRAGMA foreign_keys = ON;
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = NORMAL;
            """
        )
        self._conn.commit()

    def _create_schema(self) -> None:
        cur = self._conn.cursor()

        # Volumes table: one row per disk/volume.
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS volumes (
                id             INTEGER PRIMARY KEY,
                volume_key     TEXT NOT NULL UNIQUE,   -- e.g. "<serial>-<filesystem>"
                root_path      TEXT,                   -- e.g. "C:\\", "D:\\"
                label          TEXT,                   -- human label ("BACKUP_DISK")
                filesystem     TEXT,                   -- "NTFS", "FAT32", "UDF", etc.
                serial_number  TEXT,                   -- from OS calls

                first_seen_ts  REAL,
                last_seen_ts   REAL,
                notes          TEXT
            );

            CREATE TABLE IF NOT EXISTS files (
                id                INTEGER PRIMARY KEY,

                volume_id         INTEGER NOT NULL,

                dir_path          TEXT NOT NULL,      -- directory only
                name              TEXT NOT NULL,      -- filename stem
                extension         TEXT NOT NULL,      -- lowercase, no dot

                size_bytes        INTEGER NOT NULL,
                size_on_disk      INTEGER,

                mtime_ns          INTEGER NOT NULL,
                ctime_ns          INTEGER,

                readonly          INTEGER NOT NULL DEFAULT 0,
                hidden            INTEGER NOT NULL DEFAULT 0,
                system            INTEGER NOT NULL DEFAULT 0,
                archive           INTEGER NOT NULL DEFAULT 0,
                is_symlink        INTEGER NOT NULL DEFAULT 0,

                duration          REAL,
                bitrate           INTEGER,
                codec             TEXT,
                framerate         REAL,
                image_format      TEXT,
                resolution_width  INTEGER,
                resolution_height INTEGER,
                sample_rate       INTEGER,
                channels          INTEGER,

                tag_title         TEXT,
                tag_artist        TEXT,
                tag_album         TEXT,
                tag_album_artist  TEXT,
                tag_track         TEXT,
                tag_date          TEXT,

                file_fingerprint  TEXT,
                first_seen_ts     REAL,
                last_seen_ts      REAL,
                is_missing        INTEGER NOT NULL DEFAULT 0,

                FOREIGN KEY (volume_id) REFERENCES volumes(id) ON DELETE CASCADE,

                -- One logical file per (volume, dir, name, ext)
                UNIQUE (volume_id, dir_path, name, extension)
            );

            CREATE INDEX IF NOT EXISTS idx_files_volume_dir
                ON files (volume_id, dir_path);

            CREATE INDEX IF NOT EXISTS idx_files_missing
                ON files (volume_id, is_missing);
            """
        )

        self._conn.commit()

    # ------------------------------------------------------------------ #
    # Volume helpers
    # ------------------------------------------------------------------ #

    def upsert_volume(
        self,
        *,
        volume_key: str,
        root_path: Optional[str] = None,
        label: Optional[str] = None,
        filesystem: Optional[str] = None,
        serial_number: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> int:
        """
        Insert or update a volume row.

        volume_key:   stable-ish identifier (e.g. "<serial>-<filesystem>").
        root_path:    "C:\\", "D:\\", mount point, etc.
        label:        human label (volume label).
        filesystem:   NTFS, FAT32, UDF, etc.
        serial_number:raw serial from OS if available.

        Returns: volume_id (INTEGER PRIMARY KEY).
        """
        if now_ts is None:
            now_ts = time.time()

        cur = self._conn.cursor()
        cur.execute(
            """
            INSERT INTO volumes (
                volume_key, root_path, label, filesystem, serial_number,
                first_seen_ts, last_seen_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(volume_key) DO UPDATE SET
                root_path     = COALESCE(excluded.root_path, volumes.root_path),
                label         = COALESCE(excluded.label, volumes.label),
                filesystem    = COALESCE(excluded.filesystem, volumes.filesystem),
                serial_number = COALESCE(excluded.serial_number, volumes.serial_number),
                last_seen_ts  = excluded.last_seen_ts;
            """,
            (
                volume_key,
                root_path,
                label,
                filesystem,
                serial_number,
                now_ts,
                now_ts,
            ),
        )
        self._conn.commit()

        # Fetch the id (either newly inserted or existing).
        cur.execute("SELECT id FROM volumes WHERE volume_key = ?", (volume_key,))
        row = cur.fetchone()
        if row is None:
            raise RuntimeError("upsert_volume: failed to retrieve volume id")
        return int(row["id"])

    def get_volume_id_by_key(self, volume_key: str) -> Optional[int]:
        cur = self._conn.cursor()
        cur.execute("SELECT id FROM volumes WHERE volume_key = ?", (volume_key,))
        row = cur.fetchone()
        return int(row["id"]) if row else None

    # ------------------------------------------------------------------ #
    # File helpers
    # ------------------------------------------------------------------ #

    def begin_volume_scan(self, volume_id: int) -> None:
        """
        Mark all files for this volume as 'missing' at the start of a scan.

        As you see real files and call upsert_file_record(...), those rows
        will be flipped back to is_missing = 0 and last_seen_ts updated.

        This gives you a simple presence model:
            - is_missing=0: confirmed present in the most recent scan.
            - is_missing=1: not seen in the most recent scan
                            (deleted, moved, or volume not fully scanned).
        """
        cur = self._conn.cursor()
        cur.execute(
            "UPDATE files SET is_missing = 1 WHERE volume_id = ?",
            (volume_id,),
        )
        self._conn.commit()

    def upsert_file_record(
        self,
        *,
        volume_id: int,
        record: Dict[str, Any],
        now_ts: Optional[float] = None,
    ) -> None:
        """
        Insert or update a file row based on a record coming from fs_reader.

        Expected keys in 'record' (all from fs_reader.collect_full_record):

            dir_path, name, extension
            size_bytes, mtime_ns
            (optional) size_on_disk, ctime_ns
            readonly, hidden, system, archive, is_symlink
            (optional media) duration, bitrate, codec, framerate,
                              image_format, resolution_width,
                              resolution_height, sample_rate, channels
            (optional tags)  tag_title, tag_artist, tag_album,
                              tag_album_artist, tag_track, tag_date

        Any missing optional keys are stored as NULL.
        """
        if now_ts is None:
            now_ts = time.time()

        # Required fields (raise clearly if they are missing).
        try:
            dir_path = record["dir_path"]
            name = record["name"]
            extension = record["extension"]
            size_bytes = int(record["size_bytes"])
            mtime_ns = int(record["mtime_ns"])
        except KeyError as exc:
            raise KeyError(f"upsert_file_record: missing required key {exc!r}") from exc

        ctime_ns = record.get("ctime_ns")
        size_on_disk = record.get("size_on_disk")

        readonly = int(record.get("readonly", 0))
        hidden = int(record.get("hidden", 0))
        system = int(record.get("system", 0))
        archive = int(record.get("archive", 0))
        is_symlink = int(record.get("is_symlink", 0))

        duration = record.get("duration")
        bitrate = record.get("bitrate")
        codec = record.get("codec")
        framerate = record.get("framerate")
        image_format = record.get("image_format")
        resolution_width = record.get("resolution_width")
        resolution_height = record.get("resolution_height")
        sample_rate = record.get("sample_rate")
        channels = record.get("channels")

        tag_title = record.get("tag_title")
        tag_artist = record.get("tag_artist")
        tag_album = record.get("tag_album")
        tag_album_artist = record.get("tag_album_artist")
        tag_track = record.get("tag_track")
        tag_date = record.get("tag_date")

        file_fingerprint = compute_fast_fingerprint(size_bytes, mtime_ns)

        cur = self._conn.cursor()
        cur.execute(
            """
            INSERT INTO files (
                volume_id,
                dir_path, name, extension,
                size_bytes, size_on_disk,
                mtime_ns, ctime_ns,
                readonly, hidden, system, archive, is_symlink,
                duration, bitrate, codec, framerate, image_format,
                resolution_width, resolution_height, sample_rate, channels,
                tag_title, tag_artist, tag_album, tag_album_artist, tag_track, tag_date,
                file_fingerprint, first_seen_ts, last_seen_ts, is_missing
            ) VALUES (
                ?, ?, ?, ?,
                ?, ?,
                ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, 0
            )
            ON CONFLICT(volume_id, dir_path, name, extension) DO UPDATE SET
                size_bytes        = excluded.size_bytes,
                size_on_disk      = excluded.size_on_disk,
                mtime_ns          = excluded.mtime_ns,
                ctime_ns          = excluded.ctime_ns,
                readonly          = excluded.readonly,
                hidden            = excluded.hidden,
                system            = excluded.system,
                archive           = excluded.archive,
                is_symlink        = excluded.is_symlink,
                duration          = excluded.duration,
                bitrate           = excluded.bitrate,
                codec             = excluded.codec,
                framerate         = excluded.framerate,
                image_format      = excluded.image_format,
                resolution_width  = excluded.resolution_width,
                resolution_height = excluded.resolution_height,
                sample_rate       = excluded.sample_rate,
                channels          = excluded.channels,
                tag_title         = excluded.tag_title,
                tag_artist        = excluded.tag_artist,
                tag_album         = excluded.tag_album,
                tag_album_artist  = excluded.tag_album_artist,
                tag_track         = excluded.tag_track,
                tag_date          = excluded.tag_date,
                file_fingerprint  = excluded.file_fingerprint,
                last_seen_ts      = excluded.last_seen_ts,
                is_missing        = 0;
            """,
            (
                volume_id,
                dir_path,
                name,
                extension,
                size_bytes,
                size_on_disk,
                mtime_ns,
                ctime_ns,
                readonly,
                hidden,
                system,
                archive,
                is_symlink,
                duration,
                bitrate,
                codec,
                framerate,
                image_format,
                resolution_width,
                resolution_height,
                sample_rate,
                channels,
                tag_title,
                tag_artist,
                tag_album,
                tag_album_artist,
                tag_track,
                tag_date,
                file_fingerprint,
                now_ts,
                now_ts,
            ),
        )
        self._conn.commit()

    # ------------------------------------------------------------------ #
    # Convenience query helpers (lightweight; extend as needed)
    # ------------------------------------------------------------------ #

    def iter_volumes(self):
        cur = self._conn.cursor()
        cur.execute("SELECT * FROM volumes ORDER BY id")
        for row in cur:
            yield row

    def iter_files_for_volume(self, volume_id: int, dir_prefix: Optional[str] = None):
        """
        Iterate files on a given volume. If dir_prefix is provided, only
        return rows whose dir_path starts with that prefix.
        """
        cur = self._conn.cursor()
        if dir_prefix:
            like = dir_prefix.rstrip("/") + "/%"
            cur.execute(
                """
                SELECT * FROM files
                WHERE volume_id = ? AND dir_path LIKE ?
                ORDER BY dir_path, name
                """,
                (volume_id, like),
            )
        else:
            cur.execute(
                """
                SELECT * FROM files
                WHERE volume_id = ?
                ORDER BY dir_path, name
                """,
                (volume_id,),
            )
        for row in cur:
            yield row
