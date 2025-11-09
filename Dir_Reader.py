# Dir_Reader.py
# Windows-first file attribute and media metadata reader,
# written to be portable later (no hard Windows assumptions leak out).

from __future__ import annotations
import os
import json
import ctypes
from ctypes import wintypes
from pathlib import Path
import subprocess
import shutil
from datetime import datetime

# One place to control what we consider "media" for ffprobe.
# Store extensions lowercased and WITHOUT the leading dot.
MEDIA_EXTENSIONS = {
    'mp3','mp4','wav','flac','mov','avi','mkv','webm','wmv','m4a','aac',
    'aiff','aif','ogg','opus','m4v','ts','jpg','jpeg','png','gif','bmp','tiff','tif','webp'
}

# ---------- Timestamp helpers ----------

def _fmt_utc(ts_seconds: float) -> str:
    """Return ISO-like local time string for DB TEXT columns."""
    # Keep behavior consistent with your current schema (strings, not integers).
    # If you prefer UTC explicitly, replace fromtimestamp() with utcfromtimestamp().
    return datetime.fromtimestamp(ts_seconds).strftime('%Y-%m-%d %H:%M:%S')

def get_file_timestamps(file_path: str) -> dict | None:
    try:
        st = os.stat(file_path)
        return {
            'data_created':  _fmt_utc(st.st_ctime),
            'data_modified': _fmt_utc(st.st_mtime),
            'data_accessed': _fmt_utc(st.st_atime),
        }
    except Exception as e:
        print(f"[WARN] timestamps failed for {file_path}: {e}")
        return None

# ---------- Attributes (cross-platform with Windows extras) ----------

def _windows_file_attrs(file_path: str) -> dict | None:
    """Windows-only hidden/system flags using GetFileAttributesW."""
    try:
        GetFileAttributesW = ctypes.windll.kernel32.GetFileAttributesW
        GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
        GetFileAttributesW.restype = wintypes.DWORD

        attrs = GetFileAttributesW(file_path)
        if attrs == 0xFFFFFFFF:  # INVALID_FILE_ATTRIBUTES
            return None

        FILE_ATTRIBUTE_READONLY = 0x0001
        FILE_ATTRIBUTE_HIDDEN   = 0x0002
        FILE_ATTRIBUTE_SYSTEM   = 0x0004
        FILE_ATTRIBUTE_ARCHIVE  = 0x0020

        return {
            'readonly': 1 if (attrs & FILE_ATTRIBUTE_READONLY) else 0,
            'hidden':   1 if (attrs & FILE_ATTRIBUTE_HIDDEN)   else 0,
            'system':   1 if (attrs & FILE_ATTRIBUTE_SYSTEM)   else 0,
            'archive':  1 if (attrs & FILE_ATTRIBUTE_ARCHIVE)  else 0,
        }
    except Exception:
        return None

def get_file_attributes(file_path: str) -> dict | None:
    """
    Size and flags in a Windows-correct way, but still returns something sensible on other OSes.
    """
    try:
        st = os.stat(file_path, follow_symlinks=False)
        # Defaults that work everywhere.
        out = {
            'size': st.st_size,
            'readonly': 0,  # may be overwritten by Windows attrs
            'hidden': 1 if Path(file_path).name.startswith('.') else 0,
            'system': 0,
            'archive': 0
        }
        if os.name == 'nt':
            wa = _windows_file_attrs(file_path)
            if wa:
                out.update(wa)
        return out
    except Exception as e:
        print(f"[WARN] attributes failed for {file_path}: {e}")
        return None

# ---------- Size on disk (Windows only) ----------

def get_size_on_disk(file_path: str) -> int | None:
    if os.name != 'nt':
        return None
    try:
        GetCompressedFileSizeW = ctypes.windll.kernel32.GetCompressedFileSizeW
        GetCompressedFileSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        GetCompressedFileSizeW.restype = wintypes.DWORD
        high = wintypes.DWORD(0)
        low  = GetCompressedFileSizeW(file_path, ctypes.byref(high))
        if low == 0xFFFFFFFF and ctypes.GetLastError() != 0:
            raise ctypes.WinError()
        return (high.value << 32) + low
    except Exception as e:
        print(f"[WARN] size_on_disk failed for {file_path}: {e}")
        return None

# ---------- Media metadata via ffprobe ----------

def get_media_metadata(file_path: str) -> dict | None:
    # Best effort: if ffprobe is not installed, just skip cleanly.
    if not shutil.which('ffprobe'):
        return None
    try:
        # Give ffprobe a short leash so a corrupt file doesn’t stall the scan forever.
        result = subprocess.run(
            ['ffprobe','-v','quiet','-print_format','json','-show_format','-show_streams', file_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8', timeout=10
        )
        if result.returncode != 0:
            # Don’t treat this as fatal; just skip metadata.
            return None
        md = json.loads(result.stdout)

        data = {
            'duration': None,
            'bitrate': None,
            'codec': None,
            'framerate': None,
            'image_format': None,
            'resolution_width': None,
            'resolution_height': None,
            'sample_rate': None,
            'channels': None
        }

        fmt = md.get('format', {})
        # Some formats produce strings; guard the conversions.
        try:
            if 'duration' in fmt:
                data['duration'] = float(fmt['duration'])
        except Exception:
            pass
        try:
            if 'bit_rate' in fmt:
                data['bitrate'] = int(fmt['bit_rate'])
        except Exception:
            pass
        if 'format_name' in fmt:
            data['image_format'] = fmt['format_name']

        for stream in md.get('streams', []):
            ctype = stream.get('codec_type')
            if data['codec'] is None and stream.get('codec_name'):
                data['codec'] = stream['codec_name']

            if ctype == 'video':
                if stream.get('width'):
                    data['resolution_width'] = stream['width']
                if stream.get('height'):
                    data['resolution_height'] = stream['height']
                r = stream.get('r_frame_rate')
                if r and r != '0/0':
                    try:
                        num, den = r.split('/')
                        den_f = float(den)
                        data['framerate'] = float(num) / den_f if den_f else None
                    except Exception:
                        pass

            elif ctype == 'audio':
                try:
                    if stream.get('sample_rate'):
                        data['sample_rate'] = int(stream['sample_rate'])
                except Exception:
                    pass
                try:
                    if stream.get('channels'):
                        data['channels'] = int(stream['channels'])
                except Exception:
                    pass

        return data
    except subprocess.TimeoutExpired:
        print(f"[WARN] ffprobe timed out for {file_path}")
        return None
    except Exception as e:
        print(f"[WARN] ffprobe failed for {file_path}: {e}")
        return None

# ---------- Directory walkers ----------

def get_subdirectories(root_dir: str) -> list[str]:
    out = []
    for dirpath, dirnames, _ in os.walk(root_dir, followlinks=False):
        for d in dirnames:
            out.append(os.path.join(dirpath, d))
    return out

def get_all_files_in_directory(root_dir: str) -> list[str]:
    out = []
    for dirpath, _, filenames in os.walk(root_dir, followlinks=False):
        for fn in filenames:
            out.append(os.path.join(dirpath, fn))
    return out

# ---------- One-stop record builder ----------

def get_all_file_data(file_path: str) -> dict:
    """
    Return a dictionary of identifiers, timestamps, attributes,
    optional Windows size_on_disk, and optional media metadata.
    """
    # Path parsing (Windows-safe, future-portable)
    p = Path(file_path)
    # Normalize extension once (lowercase, no dot) and derive safe name.
    extension = p.suffix.lower().lstrip('.')          # 'wav'
    name = p.stem                                     # 'song.v2.final'
    dir_path = str(p.parent).replace('\\', '/')

    # Build identifier section. Keep "full_path" for backward compatibility today,
    # but expose the clearer name "dir_path" going forward.
    identifier = {
        'name': name,
        'extension': extension,
        'dir_path': dir_path,
        'full_path': dir_path,   # legacy: your DB currently expects 'full_path' to mean directory
    }

    # Cheap attributes and timestamps
    attrs = get_file_attributes(file_path) or {}
    tsts  = get_file_timestamps(file_path) or {}

    # Windows-only size on disk (cleanly None elsewhere)
    sz_disk = get_size_on_disk(file_path)
    if sz_disk is not None:
        attrs['size_on_disk'] = sz_disk

    # Media metadata only if the normalized extension is in our shared set
    media = get_media_metadata(file_path) if extension in MEDIA_EXTENSIONS else {}

    # Merge sections (later keys override earlier keys if there’s a collision)
    out = {}
    out.update(identifier)
    out.update(attrs)
    out.update(media or {})
    out.update(tsts)

    return out

# ---------- Local test ----------

if __name__ == "__main__":
    sample = __file__  # replace with a media file to exercise ffprobe
    info = get_all_file_data(sample)
    for i, (k, v) in enumerate(info.items(), start=1):
        print(f"{i:02d}. {k}: {v}")
