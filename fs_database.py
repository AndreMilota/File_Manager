"""
fs_database.py

SQLite wrapper for the Agentic File Manager.

Schema overview
---------------

volumes:
    - One row per physical/logical disk / volume.

directories:
    - One row per directory (path) on a given volume.
    - Tracks scan times and directory fingerprint.

files:
    - One row per file.
    - Linked to a directory via directory_id.
    - Tracks file metadata, media info, tags, and scan presence.

Presence state semantics
------------------------

files.presence_state:
    0 = PRESENT
        - File has been seen in the most recent *completed* scan of its
          directory, or in an ongoing scan that has not yet been marked
          interrupted.

    1 = PENDING_SCAN
        - At the start of a directory scan, existing files for that
          directory are set to PENDING_SCAN. As individual files are
          encountered during the scan, they move to PRESENT.
        - If the scan completes successfully, any remaining PENDING_SCAN
          files are set to MISSING.
        - If the scan is interrupted, PENDING_SCAN is preserved (neither
          PRESENT nor definitely MISSING).

    2 = MISSING
        - File was not seen in the most recent *completed* scan of
          its directory.

Scanning pattern (directory level)
----------------------------------

    begin_directory_scan(directory_id):
        - directories.last_scan_started_ts = now
        - directories.last_scan_status = 'running'
        - files.presence_state = 1 (PENDING_SCAN) for that directory

    upsert_file_record(directory_id, record):
        - INSERT or UPDATE the file row
        - presence_state = 0 (PRESENT)
        - last_seen_ts = now

    end_directory_scan(directory_id, completed=True):
        if completed:
            - set presence_state = 2 (MISSING)
              where presence_state = 1 (PENDING_SCAN)
            - directories.last_scan_completed_ts = now
            - directories.last_scan_status = 'ok'
        else:
            - directories.last_scan_completed_ts = now
            - directories.last_scan_status = 'interrupted'
            - PENDING_SCAN rows remain as-is
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Optional, Iterable


# --------------------------------------------------------------------------- #
# Fingerprint helper (kept here so DB layer can compute it if needed)
# --------------------------------------------------------------------------- #


def compute_fast_fingerprint(size_bytes: int, mtime_ns: int) -> str:
    """
    Mirror of fs_reader.compute_fast_fingerprint, duplicated here
    so the DB layer can compute fingerprints even if the caller
    forgets to.
    """
    return f"{size_bytes}:{mtime_ns}"


# --------------------------------------------------------------------------- #
# Main wrapper
# --------------------------------------------------------------------------- #


class FSDatabase:
    """
    Thin convenience wrapper around a SQLite database that stores:

        - volumes:     physical/logical disks
        - directories: directories on those volumes
        - files:       files in those directories

    Callers are expected to:

        - Use fs_reader / OS helpers to discover volumes, directories,
          and file metadata.
        - Feed those into the methods provided here.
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

            CREATE TABLE IF NOT EXISTS directories (
                id                     INTEGER PRIMARY KEY,
                volume_id              INTEGER NOT NULL,
                dir_path               TEXT NOT NULL,      -- normalized directory path

                dir_fingerprint        TEXT,               -- from fs_reader.directory_fingerprint

                first_seen_ts          REAL,
                last_seen_ts           REAL,
                last_scan_started_ts   REAL,
                last_scan_completed_ts REAL,
                last_scan_status       TEXT,               -- 'ok', 'interrupted', 'running', or NULL

                FOREIGN KEY (volume_id) REFERENCES volumes(id) ON DELETE CASCADE,

                UNIQUE (volume_id, dir_path)
            );

            CREATE TABLE IF NOT EXISTS files (
                id                INTEGER PRIMARY KEY,

                directory_id      INTEGER NOT NULL,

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

                -- presence_state:
                --   0 = PRESENT
                --   1 = PENDING_SCAN
                --   2 = MISSING
                presence_state    INTEGER NOT NULL DEFAULT 0,

                FOREIGN KEY (directory_id) REFERENCES directories(id) ON DELETE CASCADE,

                -- One logical file per (directory, name, ext)
                UNIQUE (directory_id, name, extension)
            );

            CREATE INDEX IF NOT EXISTS idx_directories_volume
                ON directories (volume_id);

            CREATE INDEX IF NOT EXISTS idx_files_directory
                ON files (directory_id);

            CREATE INDEX IF NOT EXISTS idx_files_presence
                ON files (presence_state);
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
    # Directory helpers
    # ------------------------------------------------------------------ #

    def upsert_directory(
        self,
        *,
        volume_id: int,
        dir_path: str,
        dir_fingerprint: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> int:
        """
        Insert or update a directory row.

        volume_id:      foreign key to volumes.id
        dir_path:       normalized directory path
        dir_fingerprint:(optional) fast fingerprint of directory contents

        Returns: directory_id (INTEGER PRIMARY KEY).
        """
        if now_ts is None:
            now_ts = time.time()

        cur = self._conn.cursor()
        cur.execute(
            """
            INSERT INTO directories (
                volume_id, dir_path, dir_fingerprint,
                first_seen_ts, last_seen_ts
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(volume_id, dir_path) DO UPDATE SET
                dir_fingerprint = COALESCE(excluded.dir_fingerprint, directories.dir_fingerprint),
                last_seen_ts    = excluded.last_seen_ts;
            """,
            (
                volume_id,
                dir_path,
                dir_fingerprint,
                now_ts,
                now_ts,
            ),
        )
        self._conn.commit()

        cur.execute(
            "SELECT id FROM directories WHERE volume_id = ? AND dir_path = ?",
            (volume_id, dir_path),
        )
        row = cur.fetchone()
        if row is None:
            raise RuntimeError("upsert_directory: failed to retrieve directory id")
        return int(row["id"])

    def begin_directory_scan(
        self,
        directory_id: int,
        now_ts: Optional[float] = None,
    ) -> None:
        """
        Mark the beginning of a scan for a given directory.

        - directories.last_scan_started_ts = now
        - directories.last_scan_status     = 'running'
        - files.presence_state             = 1 (PENDING_SCAN) for that directory
        """
        if now_ts is None:
            now_ts = time.time()

        cur = self._conn.cursor()
        cur.execute(
            """
            UPDATE directories
            SET last_scan_started_ts = ?,
                last_scan_status      = 'running'
            WHERE id = ?;
            """,
            (now_ts, directory_id),
        )
        cur.execute(
            """
            UPDATE files
            SET presence_state = 1  -- PENDING_SCAN
            WHERE directory_id = ?;
            """,
            (directory_id,),
        )
        self._conn.commit()

    def end_directory_scan(
        self,
        directory_id: int,
        *,
        completed: bool = True,
        now_ts: Optional[float] = None,
    ) -> None:
        """
        Mark the end of a directory scan.

        If completed=True:
            - Any files still in PENDING_SCAN (1) become MISSING (2).
            - directories.last_scan_status = 'ok'.

        If completed=False:
            - PENDING_SCAN rows are left as-is (neither present nor
              definitely missing).
            - directories.last_scan_status = 'interrupted'.
        """
        if now_ts is None:
            now_ts = time.time()

        cur = self._conn.cursor()

        if completed:
            cur.execute(
                """
                UPDATE files
                SET presence_state = 2  -- MISSING
                WHERE directory_id = ?
                  AND presence_state = 1;  -- PENDING_SCAN
                """,
                (directory_id,),
            )
            status = "ok"
        else:
            status = "interrupted"

        cur.execute(
            """
            UPDATE directories
            SET last_scan_completed_ts = ?,
                last_scan_status       = ?
            WHERE id = ?;
            """,
            (now_ts, status, directory_id),
        )

        self._conn.commit()

    # ------------------------------------------------------------------ #
    # File helpers
    # ------------------------------------------------------------------ #

    def upsert_file_record(
        self,
        *,
        directory_id: int,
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

        NOTE: dir_path in the record is *not* stored in the files table,
              because directory_id already encodes it via the directories table.
              It is accepted for consistency with fs_reader outputs and can
              be used for sanity checks if you like.
        """
        if now_ts is None:
            now_ts = time.time()

        # Required fields (raise clearly if they are missing).
        try:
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
                directory_id,
                name, extension,
                size_bytes, size_on_disk,
                mtime_ns, ctime_ns,
                readonly, hidden, system, archive, is_symlink,
                duration, bitrate, codec, framerate, image_format,
                resolution_width, resolution_height, sample_rate, channels,
                tag_title, tag_artist, tag_album, tag_album_artist, tag_track, tag_date,
                file_fingerprint, first_seen_ts, last_seen_ts, presence_state
            ) VALUES (
                ?, ?, ?,
                ?, ?,
                ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, 0
            )
            ON CONFLICT(directory_id, name, extension) DO UPDATE SET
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
                -- Preserve original first_seen_ts if present
                first_seen_ts     = COALESCE(files.first_seen_ts, excluded.first_seen_ts),
                last_seen_ts      = excluded.last_seen_ts,
                presence_state    = 0;  -- PRESENT
            """,
            (
                directory_id,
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

    def iter_volumes(self) -> Iterable[sqlite3.Row]:
        cur = self._conn.cursor()
        cur.execute("SELECT * FROM volumes ORDER BY id")
        yield from cur

    def iter_directories_for_volume(self, volume_id: int) -> Iterable[sqlite3.Row]:
        cur = self._conn.cursor()
        cur.execute(
            "SELECT * FROM directories WHERE volume_id = ? ORDER BY dir_path",
            (volume_id,),
        )
        yield from cur

    def iter_files_for_directory(self, directory_id: int) -> Iterable[sqlite3.Row]:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT * FROM files
            WHERE directory_id = ?
            ORDER BY name, extension
            """,
            (directory_id,),
        )
        yield from cur
