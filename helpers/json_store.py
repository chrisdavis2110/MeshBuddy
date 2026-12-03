"""
Safe JSON file storage shared by the bot, the MQTT thread, the node watcher,
and the standalone scripts (node_watcher.py --watch, meshupdater.py).

Guarantees:
- Writes are atomic (temp file in the same directory + os.replace), so a reader
  never sees a half-written file.
- Read-modify-write goes through ``update_json``, which holds a per-file lock for
  the whole cycle. The lock covers threads in this process and, where fcntl is
  available, other processes (via an advisory flock on ``<file>.lock``).
- A file that exists but cannot be parsed raises ``JsonStoreError`` instead of
  being treated as empty, so callers can never overwrite real data with ``[]``.

Do not ``await`` inside ``file_lock`` / ``update_json``: the lock is per-thread
re-entrant, so two coroutines on the event loop would not exclude each other,
and holding it across an await would stall the other threads.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
from datetime import datetime
from typing import Any, Callable, Iterator

try:
    import fcntl  # POSIX only
except ImportError:  # pragma: no cover - Windows
    fcntl = None

logger = logging.getLogger(__name__)


class JsonStoreError(Exception):
    """Raised when a JSON file exists but cannot be read or parsed."""


_registry_lock = threading.Lock()
_thread_locks: dict[str, threading.RLock] = {}
_held = threading.local()  # per-thread {path: depth} for flock re-entrancy


def empty_doc() -> dict[str, Any]:
    """The standard ``{"timestamp", "data": []}`` document used by every data file."""
    return {"timestamp": datetime.now().isoformat(), "data": []}


def _abspath(path: str) -> str:
    return os.path.abspath(path)


def _thread_lock(path: str) -> threading.RLock:
    with _registry_lock:
        lock = _thread_locks.get(path)
        if lock is None:
            lock = _thread_locks[path] = threading.RLock()
        return lock


@contextlib.contextmanager
def file_lock(path: str) -> Iterator[None]:
    """Exclusive lock on ``path`` across threads and (on POSIX) processes. Re-entrant per thread."""
    path = _abspath(path)
    with _thread_lock(path):
        depth = getattr(_held, "paths", None)
        if depth is None:
            depth = _held.paths = {}
        if depth.get(path) or fcntl is None:
            depth[path] = depth.get(path, 0) + 1
            try:
                yield
            finally:
                depth[path] -= 1
            return

        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            depth[path] = 1
            try:
                yield
            finally:
                depth[path] = 0
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def read_json(path: str, default: Callable[[], Any] | None = empty_doc) -> Any:
    """
    Read and parse ``path``.

    Missing or zero-byte file -> ``default()`` (or None if ``default`` is None).
    Unreadable or invalid JSON -> raises ``JsonStoreError`` (never silently empty).
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        return default() if default else None
    except OSError as e:
        raise JsonStoreError(f"Could not read {path}: {e}") from e

    if not content.strip():
        return default() if default else None
    try:
        return json.loads(content)
    except json.JSONDecodeError as e:
        raise JsonStoreError(f"{path} contains invalid JSON ({e}); refusing to treat it as empty") from e


def write_json(path: str, data: Any) -> None:
    """Atomically replace ``path`` with ``data`` serialized as JSON."""
    path = _abspath(path)
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=f".{os.path.basename(path)}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        # mkstemp creates 0600; keep the existing file's mode, else a normal 0644.
        try:
            os.chmod(tmp_path, os.stat(path).st_mode & 0o777)
        except FileNotFoundError:
            os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)
        raise


@contextlib.contextmanager
def update_json(path: str, default: Callable[[], Any] = empty_doc) -> Iterator[Any]:
    """
    Locked read-modify-write::

        with update_json("removedNodes.json") as doc:
            doc["data"].append(node)

    The document is written back only if the block exits normally and the content
    changed; ``doc["timestamp"]`` is refreshed on write when present. If the file
    is corrupt, ``JsonStoreError`` is raised before the block runs and nothing is written.
    """
    with file_lock(path):
        doc = read_json(path, default=default)
        if isinstance(doc, dict):
            doc.setdefault("data", [])
        before = json.dumps(doc, sort_keys=True)
        yield doc
        if json.dumps(doc, sort_keys=True) != before:
            if isinstance(doc, dict) and "timestamp" in doc:
                doc["timestamp"] = datetime.now().isoformat()
            write_json(path, doc)


def quarantine_corrupt(path: str) -> str | None:
    """Move an unparseable file aside (``<path>.corrupt-<ts>``) so it is kept for recovery. Returns the new path."""
    if not os.path.exists(path):
        return None
    dest = f"{path}.corrupt-{datetime.now().strftime('%Y%m%d%H%M%S')}"
    os.replace(path, dest)
    logger.error("Moved unreadable %s to %s; starting with an empty file", path, dest)
    return dest
