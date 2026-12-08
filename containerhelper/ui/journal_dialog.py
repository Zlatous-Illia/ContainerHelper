"""The log window: where the log files are and how long they are kept.

The term is a number a person types or steps, zero to `MAX_KEEP_DAYS`, not a
list of ready values: only the person knows how far back they may need to
look. Zero keeps every file, and it is the default — a log trimmed without
being asked loses exactly the day someone comes looking for.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from PySide6.QtCore import QEvent, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .. import journal
from ..i18n import tr
from .language import repeated_change

#: The term in `settings.ini`, in days; zero or absent keeps everything.
KEEP_DAYS_KEY = "journal/keep_days"


def stored_keep_days(settings) -> int:
    """The term from the settings, held to what the window can show."""
    days = settings.value(KEEP_DAYS_KEY, 0, type=int) if settings is not None else 0
    return max(0, min(days, journal.MAX_KEEP_DAYS))


class JournalDialog(QDialog):
    def __init__(
        self, directory: Path, settings=None, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self._directory = Path(directory)
        self._settings = settings
        #: Replaceable: a test must not open Explorer.
        self.open_folder: Callable[[Path], object] = lambda path: QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(path))
        )

        layout = QVBoxLayout(self)
        self.about_label = QLabel()
        self.about_label.setWordWrap(True)
        layout.addWidget(self.about_label)

        folder_row = QHBoxLayout()
        self.folder_label = QLabel()
        self.folder_label.setWordWrap(True)
        folder_row.addWidget(self.folder_label, 1)
        self.open_button = QPushButton()
        self.open_button.clicked.connect(lambda _checked=False: self._open())
        folder_row.addWidget(self.open_button)
        layout.addLayout(folder_row)

        keep_row = QHBoxLayout()
        self.keep_label = QLabel()
        keep_row.addWidget(self.keep_label)
        self.keep = QSpinBox()
        # Zero shows as a word: "0 days" reads as "delete everything".
        self.keep.setRange(0, journal.MAX_KEEP_DAYS)
        self.keep.setValue(stored_keep_days(settings))
        # The term takes effect when the window closes, not as it is typed:
        # typing 30 passes through 3, and a cleanup at 3 deletes for good
        # what the person meant to keep for a month.
        self.keep.setKeyboardTracking(False)
        self.finished.connect(lambda _result: self._apply())
        self.keep_label.setBuddy(self.keep)
        keep_row.addWidget(self.keep)
        keep_row.addStretch(1)
        layout.addLayout(keep_row)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Close)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        self.retranslate()

    def retranslate(self) -> None:
        self.setWindowTitle(tr("journal.dialog.title"))
        self.about_label.setText(tr("journal.dialog.about"))
        self.folder_label.setText(
            tr("journal.dialog.folder", path=str(self._directory))
        )
        self.open_button.setText(tr("journal.dialog.open"))
        self.keep_label.setText(tr("journal.dialog.keep"))
        self.keep.setSpecialValueText(tr("journal.dialog.keep.forever"))
        self.keep.setToolTip(tr("journal.dialog.keep.tip"))

    def event(self, event) -> bool:
        if repeated_change(self, event):
            return True
        return super().event(event)

    def changeEvent(self, event) -> None:  # noqa: N802 — Qt's name
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
        super().changeEvent(event)

    def _open(self) -> None:
        # The folder appears with the first line; before that there is
        # nothing to open, and Explorer would say so less kindly.
        self._directory.mkdir(parents=True, exist_ok=True)
        self.open_folder(self._directory)

    def _apply(self) -> None:
        """Store the term and apply it: a shorter one cleans up now."""
        self.keep.interpretText()
        days = self.keep.value()
        if days == stored_keep_days(self._settings):
            return
        if self._settings is not None:
            self._settings.setValue(KEEP_DAYS_KEY, days)
            self._settings.sync()
        running = journal.current()
        if running is not None:
            running.set_keep_days(days)
            running.write(f"log kept for {days} days" if days else "log kept forever")
