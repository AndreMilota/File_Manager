#!/usr/bin/env python3
"""
print_tree.py — Safe project tree printer (ASCII by default for easy copy/paste)

Usage:
  python print_tree.py
  python print_tree.py --max-depth 2
  python print_tree.py --unicode
  python print_tree.py --exclude .vscode --exclude '*.log'
  python print_tree.py --root /path/to/project --no-copy
"""

from __future__ import annotations
import argparse
import os
import platform
import shutil
import subprocess
from pathlib import Path
from fnmatch import fnmatch
import sys
import site
import sysconfig

# Files/dirs that typically mark a project root
SENTINELS = (".git", "pyproject.toml", "setup.cfg", "requirements.txt", "setup.py")

# Default exclusions to keep the tree readable
DEFAULT_EXCLUDES = {
    ".git", ".idea", ".venv", "venv", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".tox", "build", "dist", "node_modules", "*.pyc", "*.pyo"
}

UNICODE_GLYPHS = {"tee": "├── ", "elbow": "└── ", "pipe": "│   ", "space": "    "}
ASCII_GLYPHS   = {"tee": "+-- ", "elbow": "`-- ", "pipe": "|   ", "space": "    "}

def find_project_root(start: Path) -> Path:
    """Walk upward from 'start' to find a folder containing any sentinel file/dir."""
    p = start.resolve()
    for _ in range(20):  # avoid infinite loop
        if any((p / s).exists() for s in SENTINELS):
            return p
        if p.parent == p:
            break
        p = p.parent
    return start.resolve()

def is_within_root(root: Path, path: Path) -> bool:
    """Return True if path resolves within root (prevents escaping via symlinks)."""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except Exception:
        return False

def site_package_dirs() -> set[Path]:
    """Collect site-packages / stdlib dirs for belt-and-suspenders filtering."""
    dirs: set[Path] = set()
    try:
        for p in site.getsitepackages():
            dirs.add(Path(p).resolve())
    except Exception:
        pass
    try:
        sp = sysconfig.get_paths()
        for key in ("purelib", "platlib", "stdlib"):
            v = sp.get(key)
            if v:
                dirs.add(Path(v).resolve())
    except Exception:
        pass
    return dirs

SITE_DIRS = site_package_dirs()

def is_site_dir(path: Path) -> bool:
    rp = path.resolve()
    return any(str(rp).startswith(str(sd)) for sd in SITE_DIRS)

def should_exclude(rel_path_str: str, name: str, patterns: list[str]) -> bool:
    """Exclude by matching either the filename or the relative path against glob patterns."""
    for pat in patterns:
        if fnmatch(name, pat) or fnmatch(rel_path_str, pat):
            return True
    return False

def build_tree_lines(root: Path, max_depth: int | None, excludes: list[str], use_unicode: bool) -> list[str]:
    """Return tree lines rooted at 'root', respecting depth and excludes."""
    glyphs = UNICODE_GLYPHS if use_unicode else ASCII_GLYPHS
    lines: list[str] = []
    root = root.resolve()

    def rel_str(p: Path) -> str:
        try:
            return str(p.resolve().relative_to(root))
        except Exception:
            return p.name

    def walk(dir_path: Path, prefix: str, depth: int) -> None:
        if max_depth is not None and depth > max_depth:
            return
        try:
            with os.scandir(dir_path) as it:
                entries = [e for e in it]
        except (PermissionError, FileNotFoundError):
            # Keep the tree clean; you can append a marker if you prefer.
            return

        # Filter first, then sort (dirs first, then files; both alpha)
        filtered = []
        for e in entries:
            name = e.name
            p = dir_path / name

            # Never follow symlinks/junctions
            if e.is_symlink():
                continue

            # Hard boundary: must stay inside root
            if not is_within_root(root, p):
                continue

            # Skip site-packages/stdlib if they somehow appear
            if is_site_dir(p):
                continue

            # Excludes (by name and relative path)
            if should_exclude(rel_str(p), name, excludes):
                continue

            filtered.append(e)

        filtered.sort(key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
        last_idx = len(filtered) - 1

        for idx, e in enumerate(filtered):
            connector = glyphs["elbow"] if idx == last_idx else glyphs["tee"]
            lines.append(f"{prefix}{connector}{e.name}")

            if e.is_dir(follow_symlinks=False):
                extension = glyphs["space"] if idx == last_idx else glyphs["pipe"]
                walk(dir_path / e.name, prefix + extension, depth + 1)

    # Header
    lines.append(root.name + "/")
    if root.exists():
        walk(root, "", 1 if max_depth != 0 else 0)
    else:
        lines.append("(does not exist)")
    return lines

def copy_to_clipboard(text: str) -> tuple[bool, str]:
    """Try pyperclip, then OS-specific tools. Return (success, note)."""
    # 1) pyperclip (if installed)
    try:
        import pyperclip  # type: ignore
        pyperclip.copy(text)
        return True, "Copied via pyperclip."
    except Exception:
        pass

    system = platform.system()

    # 2) Windows 'clip' — feed UTF-16LE bytes to avoid codepage issues
    if system == "Windows" and shutil.which("clip"):
        try:
            subprocess.run(["clip"], input=text.encode("utf-16le"), check=True)
            return True, "Copied via Windows 'clip' (UTF-16LE)."
        except Exception as e:
            return False, f"Windows 'clip' failed: {e}"

    # 3) macOS
    if system == "Darwin" and shutil.which("pbcopy"):
        try:
            subprocess.run(["pbcopy"], input=text, text=True, check=True)
            return True, "Copied via macOS 'pbcopy'."
        except Exception as e:
            return False, f"macOS 'pbcopy' failed: {e}"

    # 4) Linux
    if system == "Linux":
        if shutil.which("xclip"):
            try:
                subprocess.run(["xclip", "-selection", "clipboard"], input=text, text=True, check=True)
                return True, "Copied via Linux 'xclip'."
            except Exception as e:
                return False, f"'xclip' failed: {e}"
        if shutil.which("xsel"):
            try:
                subprocess.run(["xsel", "-b", "-i"], input=text, text=True, check=True)
                return True, "Copied via Linux 'xsel'."
            except Exception as e:
                return False, f"'xsel' failed: {e}"

    return False, "Clipboard not available (install 'pyperclip' or OS tool)."

def main() -> None:
    parser = argparse.ArgumentParser(description="Print a safe project folder tree and optionally copy to clipboard.")
    parser.add_argument("--root", type=str, default=None,
                        help="Root directory. Defaults to auto-detected project root.")
    parser.add_argument("--max-depth", type=int, default=None,
                        help="Limit tree depth (1 = immediate children). Default: unlimited.")
    parser.add_argument("--exclude", action="append", default=[],
                        help="Extra exclude pattern (repeatable). e.g., --exclude .vscode --exclude '*.log'")
    parser.add_argument("--no-default-excludes", action="store_true",
                        help="Use only patterns from --exclude (don’t apply defaults).")
    parser.add_argument("--no-copy", action="store_true",
                        help="Don’t copy to clipboard; only print.")
    parser.add_argument("--unicode", action="store_true",
                        help="Use Unicode box-drawing (├──, │) instead of ASCII (+--, |).")
    args = parser.parse_args()

    # Determine starting point
    start = Path(args.root).expanduser().resolve() if args.root else Path(__file__).resolve().parent
    project_root = find_project_root(start)

    # Build exclude set
    excludes = list(args.exclude or [])
    if not args.no_default_excludes:
        excludes = list(DEFAULT_EXCLUDES | set(excludes))

    # Build and print tree
    tree_lines = build_tree_lines(project_root, args.max_depth, excludes, use_unicode=args.unicode)
    output = "\n".join(tree_lines)
    print(output)

    # Clipboard
    if not args.no_copy:
        ok, note = copy_to_clipboard(output)
        print(f"\n[Clipboard] {note}")

if __name__ == "__main__":
    main()
