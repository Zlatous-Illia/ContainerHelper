"""One window per data folder.

Two copies of the program on one data folder write over each other's
`Records.json`, and both take up the same collection job at their start: one
carries its measurements while the other archives it. The second launch
therefore does not open a window; it asks the first one to show its own and
exits.

Who is first is decided by a file, not by the socket: the first copy holds
`instance.lock` in the data folder open without sharing for its whole life,
and Windows lets go of it however the process ends — the same sign of life
the collection worker gives. Two launches in the same millisecond cannot both
win it. A `QLocalServer` named after the folder is only the way to say "show
yourself"; on Windows two servers may listen on one name, so it could not
decide who is first on its own.

Copies on different data folders are left alone: they share nothing.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from .. import system

LOCK_NAME = "instance.lock"
#: How long a second launch waits for the first one's server, in ms. The
#: first one may be busy painting; this is the second launch's whole life.
CONNECT_MS = 2000


def server_name(data_dir: Path) -> str:
    """The server's name for the data folder: the same folder, the same
    name, whichever way its path was written."""
    key = os.path.normcase(os.path.abspath(data_dir))
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"ContainerHelper-{digest}"


def tell_first(data_dir: Path) -> bool:
    """Ask the copy that holds the folder to show its window. False — it
    could not be reached (another user's, or still starting).

    The connection is the whole message: there is only one thing a second
    launch has to say, and a payload could be lost when the second launch
    hangs up before the first one has read it.
    """
    socket = QLocalSocket()
    socket.connectToServer(server_name(data_dir))
    if not socket.waitForConnected(CONNECT_MS):
        return False
    socket.disconnectFromServer()
    return True


class SingleInstance(QObject):
    """The data folder's claim, held while this copy lives."""

    #: A second launch asked for the window.
    activated = Signal()

    def __init__(self, data_dir: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.data_dir = Path(data_dir)
        self._handle: int | None = None
        self._server: QLocalServer | None = None
        #: Why the folder is not guarded, for the log: the claim comes
        #: before the log is started. Empty — guarded.
        self.unguarded = ""

    def claim(self) -> bool:
        """Take the folder. False — another copy holds it.

        A lock file that cannot be made for another reason (a folder gone
        read-only since it was checked) is not taken for another copy: the
        program starts, unguarded, rather than not at all.
        """
        path = self.data_dir / LOCK_NAME
        self._handle = system.hold_file(path)
        if self._handle is None:
            if system.is_held(path):
                return False
            self.unguarded = f"single instance not guarded: {path} cannot be held"
            return True
        server = QLocalServer(self)
        # Only this user's processes may connect: another user on the same
        # machine has nothing to say to this window.
        server.setSocketOptions(QLocalServer.UserAccessOption)
        name = server_name(self.data_dir)
        if not server.listen(name):
            # A server left behind by a crash (a socket file off Windows).
            QLocalServer.removeServer(name)
            if not server.listen(name):
                self.unguarded = f"single instance server not started: {server.errorString()}"
                return True
        server.newConnection.connect(self._on_connection)
        self._server = server
        return True

    def release(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        system.release_file(self._handle)
        self._handle = None

    def _on_connection(self) -> None:
        server = self._server
        while server is not None and server.hasPendingConnections():
            socket = server.nextPendingConnection()
            socket.disconnected.connect(socket.deleteLater)
            socket.disconnectFromServer()
        self.activated.emit()
