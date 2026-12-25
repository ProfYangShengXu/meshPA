"""A directory is the outbox: one file per notification, plus a ``.sent/`` mark.

Order matters.  A notification is written to disk **before** any channel is
called, so a crash can at worst lose a send that was never made; it can never
record a send that did not happen.  The sent mark is a second file move, so the
window between "channel accepted it" and "we recorded it" is a duplicate, not a
loss: at-least-once delivery, with the packet's idempotency key telling the
reader it is the same notice.

The idempotency key is the file name, not the ``.sent`` marker.  A crash after
a successful send but before the move leaves the packet pending, and the next
run will send it again; if the notification ever has to be deduplicated
downstream, the key in the body is what does it.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from ..core.notify import Packet


class OutboxError(ValueError):
    """The outbox directory contains something this code cannot read."""


class FileOutbox:
    """Queue rendered notifications as files, and remember what was sent."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.sent_dir = self.root / ".sent"

    # -- paths ---------------------------------------------------------------

    def packet_path(self, key: str) -> Path:
        return self.root / f"{key}.json"

    def body_path(self, key: str) -> Path:
        return self.root / f"{key}.body"

    def sent_path(self, key: str) -> Path:
        return self.sent_dir / f"{key}.json"

    def is_sent(self, key: str) -> bool:
        return self.sent_path(key).is_file()

    def has_pending(self, key: str) -> bool:
        return self.packet_path(key).is_file()

    # -- writing -------------------------------------------------------------

    def put(self, packet: Packet) -> bool:
        """Queue ``packet`` once.  Return True only when it was newly written.

        The body file is committed first and the JSON second: the JSON is the
        commit marker, so a crash between the two leaves a stray body that the
        next ``put`` overwrites instead of a pending record with no body.
        """

        key = packet.key
        if self.is_sent(key) or self.has_pending(key):
            return False
        self.root.mkdir(parents=True, exist_ok=True)
        self._atomic_write(self.body_path(key), packet.body.encode("utf-8"))
        self._atomic_write(
            self.packet_path(key),
            json.dumps(packet.to_dict(), ensure_ascii=False, indent=2).encode("utf-8"),
        )
        return True

    def mark_sent(self, packet: Packet) -> None:
        """Move a packet into ``.sent/``.  The JSON moves last: it is the mark."""

        key = packet.key
        self.sent_dir.mkdir(parents=True, exist_ok=True)
        body = self.body_path(key)
        if body.is_file():
            os.replace(body, self.sent_dir / f"{key}.body")
        os.replace(self.packet_path(key), self.sent_path(key))

    # -- reading -------------------------------------------------------------

    def pending(self) -> list[Packet]:
        """Every packet waiting to be sent, oldest name first."""

        if not self.root.is_dir():
            return []
        packets: list[Packet] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                packets.append(Packet.from_dict(data))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise OutboxError(f"corrupt outbox entry {path}: {exc}") from exc
        return packets

    # -- atomicity -----------------------------------------------------------

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        """Write ``data`` to ``path`` so a reader never sees half a file.

        The temporary file is created in the destination directory: ``os.replace``
        is only atomic within one filesystem.  ``fsync`` is issued on the file
        so the bytes survive a crash, and on the directory so the rename does.
        """

        descriptor, temporary = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        _fsync_dir(path.parent)


def _fsync_dir(directory: Path) -> None:
    """Make the rename durable.  Best effort on filesystems that refuse it."""

    try:
        descriptor = os.open(str(directory), os.O_RDONLY)
    except OSError:  # pragma: no cover - some filesystems do not allow this
        return
    try:
        os.fsync(descriptor)
    except OSError:  # pragma: no cover - Windows and some network mounts
        pass
    finally:
        os.close(descriptor)


__all__ = ["FileOutbox", "OutboxError"]
