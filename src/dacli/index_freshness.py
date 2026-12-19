"""Detect changes made to indexed files outside the running process (Issue #304).

The MCP server keeps its structure index in memory. The line ranges in that
index are valid only while the files on disk stay as they were when the index
was built. IndexFreshness remembers the state of every indexed file, so the
server can rebuild the index before it reads or writes through stale ranges.

Two checks with different cost and strength:

- is_stale() compares modification time and size of all files. It is cheap
  enough to run before every tool call.
- file_changed() compares the content of one file. It also catches a change
  that leaves size and modification time untouched, which matters before a
  write.
"""

import hashlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class FileState:
    """State of one file at the time it was indexed.

    Attributes:
        mtime_ns: Modification time in nanoseconds
        size: File size in bytes
        digest: SHA-256 of the file content, None if the content cannot be
                read (no permission, or the path is a directory)
    """

    mtime_ns: int
    size: int
    digest: str | None


def _resolved(file_path: Path) -> Path:
    """Return the resolved path, or the absolute path if it cannot be resolved.

    A symbolic link that points to itself cannot be resolved. Such an entry
    in the docs tree must not stop the server; it has no state and no content.
    """
    try:
        return file_path.resolve()
    except (OSError, RuntimeError):
        return file_path.absolute()


def _read_state(file_path: Path) -> FileState | None:
    """Return the current state of a file, or None if it does not exist."""
    try:
        stat = file_path.stat()
    except OSError:
        return None
    try:
        digest = hashlib.sha256(file_path.read_bytes()).hexdigest()
    except OSError:
        digest = None
    return FileState(mtime_ns=stat.st_mtime_ns, size=stat.st_size, digest=digest)


def _read_signature(file_path: Path) -> tuple[int, int] | None:
    """Return (mtime_ns, size) of a file, or None if it does not exist."""
    try:
        stat = file_path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


class IndexFreshness:
    """Remembers the file states an index was built from.

    Usage:
        seen = freshness.snapshot()   # before parsing
        build_index(...)
        freshness.record(seen)        # the index now reflects `seen`
        ...
        if freshness.is_stale():      # before using the index
            rebuild
    """

    def __init__(self, list_files: Callable[[], Iterable[Path]]) -> None:
        """Initialize the tracker.

        Args:
            list_files: Returns every file the index depends on right now.
        """
        self._list_files = list_files
        self._recorded: dict[Path, FileState | None] = {}

    def _current_files(self) -> set[Path]:
        return {_resolved(file_path) for file_path in self._list_files()}

    def snapshot(self) -> dict[Path, FileState | None]:
        """Capture the state of all files. Call this before parsing them.

        Taking the snapshot first means a change made while the files are
        being parsed shows up as stale on the next check instead of being lost.
        """
        return {file_path: _read_state(file_path) for file_path in self._current_files()}

    def record(self, snapshot: dict[Path, FileState | None]) -> None:
        """Remember `snapshot` as the state the index was built from.

        Files that became known only through parsing (include targets outside
        the scanned tree) are captured now.
        """
        recorded = dict(snapshot)
        for file_path in self._current_files():
            if file_path not in recorded:
                recorded[file_path] = _read_state(file_path)
        self._recorded = recorded

    def is_stale(self) -> bool:
        """Check whether any file was added, removed or modified since record()."""
        current = {file_path: _read_signature(file_path) for file_path in self._current_files()}
        recorded = {
            file_path: (state.mtime_ns, state.size) if state else None
            for file_path, state in self._recorded.items()
        }
        return current != recorded

    def file_changed(self, file_path: Path) -> bool:
        """Check whether the content of one file differs from what was indexed.

        A file that was not indexed or cannot be read counts as changed.
        """
        recorded = self._recorded.get(_resolved(file_path))
        current = _read_state(file_path)
        if recorded is None or current is None:
            return True
        if recorded.digest is None or current.digest is None:
            return True
        return current.digest != recorded.digest
