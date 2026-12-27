"""Turn files into context values."""

from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import sys
import warnings
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .errors import ConfigError

#: files larger than this inside a directory or archive are skipped, with a
#: warning (a single file given directly is always loaded)
DIR_FILE_LIMIT = 50_000_000
#: most text one archive may unpack to
ARCHIVE_LIMIT = 1_000_000_000

# Installed packages and caches: never the project's own content.
_VENDORED = {"node_modules", "bower_components", "__pycache__", "venv", "site-packages"}
# Usually build output, but also ordinary names for source folders. Skipped by
# name only where nothing better (git) says what belongs to the project.
_SKIP_DIRS = _VENDORED | {"dist", "build"}


def load(path: str | os.PathLike) -> Any:
    """Load one path as a context value.

    ``.json`` becomes the decoded value, ``.jsonl``/``.ndjson`` a list of
    records, ``.csv``/``.tsv`` a list of row dicts, a directory or ``.zip`` a
    dict of relative path to text, and anything else its text.
    """
    target = Path(path).expanduser()
    if not target.exists():
        raise ConfigError(f"no such file or directory: {path}")
    if target.is_dir():
        return _load_dir(target)
    suffix = target.suffix.lower()
    try:
        if suffix == ".zip":
            return _load_zip(target)
        if suffix == ".json":
            return _parse_json(_read(target))
        if suffix in (".jsonl", ".ndjson"):
            return _parse_lines(_read(target))
        if suffix in (".csv", ".tsv"):
            return _parse_table(_read(target), "\t" if suffix == ".tsv" else ",")
    except (ValueError, csv.Error, RecursionError, zipfile.BadZipFile) as exc:
        raise ConfigError(
            f"{path}: could not parse as {suffix[1:]}: {exc} (to explore it as plain text, pipe it on stdin "
            "or pass the string itself)"
        ) from exc
    return _read(target)


def load_many(paths: list[str]) -> Any:
    """One path loads as itself; several become a dict keyed by file name."""
    if not paths:
        return None
    if len(paths) == 1:
        return load(paths[0])
    out: dict[str, Any] = {}
    for path in paths:
        name = Path(path).name or str(path)
        key, n = name, 2
        while key in out:
            key, n = f"{name} ({n})", n + 1
        out[key] = load(path)
    return out


# ----------------------------------------------------------------- one file


def _parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        # One document per line under a .json name is common in exports.
        lines = [line for line in text.split("\n") if line.strip()]
        if len(lines) > 1:
            try:
                return [json.loads(line) for line in lines]
            except ValueError:
                pass
        raise


def _parse_lines(text: str) -> list:
    out = []
    # Not splitlines(): it also splits on characters that JSON allows inside a string.
    for number, line in enumerate(text.split("\n"), 1):
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError as exc:
                raise ValueError(f"line {number}: {exc}") from exc
    return out


def _parse_table(text: str, delimiter: str) -> list[dict]:
    previous = csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    try:
        rows = re.findall(r"[^\n]*\n|[^\n]+", text)  # keeps the newlines that quoted fields may hold
        return list(csv.DictReader(rows, delimiter=delimiter))
    finally:
        csv.field_size_limit(previous)


def _decode(data: bytes) -> str:
    """Text from bytes: UTF-8 with or without a byte order mark, or UTF-16 with one."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16", errors="replace")
    else:
        text = data.decode("utf-8-sig", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _read(path: Path) -> str:
    return _decode(path.read_bytes())


def _is_binary(head: bytes) -> bool:
    return b"\0" in head and head[:2] not in (b"\xff\xfe", b"\xfe\xff")


# ------------------------------------------------- directories and archives


def _load_dir(root: Path) -> dict[str, str]:
    def entries() -> Iterator[tuple[str, int, Callable[[int], bytes]]]:
        for name in _git_files(root) or _walk(root):
            file = root / name
            try:
                if file.is_file():
                    yield name, file.stat().st_size, lambda n, file=file: _read_bytes(file, n)
            except OSError:
                continue

    return _collect(root, entries())


def _load_zip(path: Path) -> dict[str, str]:
    with zipfile.ZipFile(path) as archive:
        members = [m for m in archive.infolist() if not m.is_dir()]
        members = [m for m in members if _wanted(m.filename.replace("\\", "/"), _VENDORED | {"__MACOSX"})]
        if any(m.flag_bits & 1 for m in members):
            raise ConfigError(f"{path}: the archive is encrypted")

        def reader(member: zipfile.ZipInfo) -> Callable[[int], bytes]:
            def read(limit: int) -> bytes:
                with archive.open(member) as handle:
                    return handle.read(limit)

            return read

        try:
            return _collect(path, ((m.filename.replace("\\", "/"), m.file_size, reader(m)) for m in members))
        except NotImplementedError as exc:
            raise ConfigError(f"{path}: {exc}") from exc


def _collect(source: Path, entries: Iterator[tuple[str, int, Callable[[int], bytes]]]) -> dict[str, str]:
    """Read text files from ``(name, size, read)`` entries, warning about what was too large."""
    out: dict[str, str] = {}
    large: list[str] = []
    total = 0
    for name, size, read in entries:
        if size > DIR_FILE_LIMIT:
            large.append(name)
            continue
        try:
            if _is_binary(read(2048)):
                continue
            data = read(DIR_FILE_LIMIT + 1)
        except OSError:
            continue
        # The declared size of an archive member can lie; the bytes read cannot.
        if len(data) > DIR_FILE_LIMIT:
            large.append(name)
            continue
        total += len(data)
        if source.is_file() and total > ARCHIVE_LIMIT:
            raise ConfigError(f"{source}: unpacks to more than {ARCHIVE_LIMIT:,} bytes")
        out[name] = _decode(data)
    if large:
        shown = ", ".join(large[:5]) + (f" and {len(large) - 5} more" if len(large) > 5 else "")
        warnings.warn(
            f"{source}: skipped {len(large)} file(s) over {DIR_FILE_LIMIT:,} bytes: {shown}. "
            "Pass such a file on its own to load it.",
            stacklevel=4,
        )
    if not out:
        raise ConfigError(f"{source}: no readable text files found")
    return out


def _read_bytes(path: Path, limit: int) -> bytes:
    with open(path, "rb") as handle:
        return handle.read(limit)


def _wanted(name: str, skip: set[str]) -> bool:
    parts = name.split("/")
    return not any(p.startswith(".") for p in parts) and not any(p in skip for p in parts[:-1])


def _walk(root: Path) -> list[str]:
    out = []
    for folder, dirs, files in os.walk(root):
        # Tools mark their caches (Rust's target/, for one) with this file.
        if "CACHEDIR.TAG" in files:
            dirs[:] = []
            continue
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        base = Path(folder).relative_to(root)
        out += [(base / name).as_posix() for name in sorted(files) if not name.startswith(".")]
    return out


def _git_files(root: Path) -> list[str]:
    """What git considers part of the project, or ``[]`` when that is unknown.

    A repository's own ignore rules separate source from build output far
    better than folder names do: ``target`` and ``.next`` are left out, while
    a tracked source folder that happens to be called ``build`` stays in.
    """
    if not any((folder / ".git").exists() for folder in (root.resolve(), *root.resolve().parents)):
        return []
    # A repository's own config can name a program for git to run; turn that off.
    command = ["git", "-c", "core.fsmonitor=false", "-C", str(root), "ls-files", "-z"]
    try:
        done = subprocess.run(
            [*command, "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    names = sorted(set(done.stdout.decode("utf-8", "surrogateescape").split("\0")) - {""})
    return [n for n in names if _wanted(n, _VENDORED)]
