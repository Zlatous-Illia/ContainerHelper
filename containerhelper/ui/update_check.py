"""The update check in the window: the background request and the answer.

What the answer means is decided in `updates`; here it is only carried off
the window's thread and shown.
"""

from __future__ import annotations

import threading
from typing import Callable

from PySide6.QtCore import QEvent, QObject, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QTextDocument
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .. import updates
from ..i18n import tr
from .language import repeated_change


class UpdateCheck(QObject):
    """Asks GitHub in a thread of its own and reports with `finished`.

    A plain daemon thread, not a `QThread`: a request that is still waiting
    on the network when the program closes must not hold it open, nor end
    in "QThread destroyed while running". Nothing is written by the thread;
    the signal crosses to the window's thread queued.
    """

    #: The outcome and whether a person asked for it from the menu.
    finished = Signal(object, bool)

    def __init__(self, current: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.current = current
        #: The network call, substituted in tests.
        self.fetch: Callable[[str], bytes] = updates.fetch_latest
        self._running = False
        self._manual = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def running(self) -> bool:
        return self._running

    def start(self, manual: bool) -> None:
        """Start a check. One at a time: a second request while the first is
        on its way only makes sure its answer is shown if a person asked."""
        with self._lock:
            self._manual = self._manual or manual
            if self._running:
                return
            self._running = True
        self._thread = threading.Thread(target=self.run, name="update-check", daemon=True)
        self._thread.start()

    def wait(self, timeout: float) -> None:
        """Wait for the thread to end: its answer is posted to the window's
        thread by then, and the next `processEvents` delivers it."""
        if self._thread is not None:
            self._thread.join(timeout)

    def run(self) -> None:
        """The check itself; `start` runs it in the background, a test may
        call it directly."""
        outcome = updates.Outcome(updates.FAILED, error="the check broke off")
        try:
            outcome = updates.check(self.current, self.fetch)
        finally:
            # Whatever happened, the next click from the menu must start a
            # check, not wait for one that died.
            with self._lock:
                manual = self._manual
                self._manual = False
                self._running = False
        try:
            self.finished.emit(outcome, manual)
        except RuntimeError:
            # The window closed while the request was on its way.
            pass


class NotesBrowser(QTextBrowser):
    """Release notes from the network: shown, never followed by themselves.

    A `QTextBrowser` loads an image source on its own, and on Windows a
    `file://host/share` source opens an SMB connection — the person's
    password hash goes to whoever wrote the notes, without a click. So it
    loads nothing at all, HTML in the Markdown is not rendered, and a link
    opens in the browser on a click only if it is `https:`: a Windows
    protocol handler (`ms-msdt:`, `search-ms:`) is not something release
    notes get to launch.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setOpenLinks(False)
        self.anchorClicked.connect(open_https)

    def loadResource(self, kind, name):  # noqa: N802 - Qt's name
        return None

    def show_markdown(self, text: str) -> None:
        # The document's own call: the widget's takes no dialect.
        self.document().setMarkdown(
            text,
            QTextDocument.MarkdownFeature(
                QTextDocument.MarkdownFeature.MarkdownDialectGitHub.value
                | QTextDocument.MarkdownFeature.MarkdownNoHTML.value
            ),
        )


def open_https(url: QUrl) -> bool:
    """Open a link in the browser if it is https; True if it was opened."""
    if url.scheme() != "https":
        return False
    QDesktopServices.openUrl(url)
    return True


class UpdateDialog(QDialog):
    """A newer release: its version, its notes and the way to its page.

    Modeless: the notes are something to read alongside the work, not a
    question that must be answered first.
    """

    def __init__(self, release: updates.Release, current: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.release = release
        self.current = current
        self.resize(560, 420)

        layout = QVBoxLayout(self)
        self.header = QLabel()
        self.header.setWordWrap(True)
        layout.addWidget(self.header)

        self.notes = NotesBrowser()
        layout.addWidget(self.notes, 1)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Close)
        # Our own caption, so added with a role: a standard button would get
        # its stock caption back on every language change.
        self.open_button = self.buttons.addButton("", QDialogButtonBox.AcceptRole)
        self.buttons.accepted.connect(self._open_page)
        self.buttons.rejected.connect(self.close)
        layout.addWidget(self.buttons)

        self._show_notes()
        self.retranslate()

    def show_release(self, release: updates.Release) -> None:
        """Put another release in an open window instead of a second one."""
        self.release = release
        self._show_notes()
        self.retranslate()

    def _show_notes(self) -> None:
        """The notes are data, set once per release: set again on a
        language switch, they would lose the scroll and the selection."""
        self.notes.show_markdown(self.release.notes.strip())

    def retranslate(self) -> None:
        self.setWindowTitle(tr("updates.newer.title"))
        self.header.setText(
            tr("updates.newer.text", new=self.release.name, current=self.current)
        )
        if not self.release.notes.strip():
            self.notes.setPlainText(tr("updates.newer.no_notes"))
        self.open_button.setText(tr("updates.newer.open"))

    def _open_page(self) -> None:
        """The page is where the download is; the window has said its piece."""
        open_https(QUrl(self.release.url))
        self.close()

    def event(self, event) -> bool:
        if repeated_change(self, event):
            return True
        return super().event(event)

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
        super().changeEvent(event)
