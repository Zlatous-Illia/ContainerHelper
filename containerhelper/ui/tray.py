"""The icon in the notification area.

The window closes to it, a collection left in the background is followed
from it, and the end of that collection is told through it. Its menu holds
the window's own actions, not copies: Stop collection greyed out in the menu
bar is greyed out here too.

Under `QT_QPA_PLATFORM=offscreen` there is no notification area at all, so
the window asks whether there is one through a replaceable function, and a
test that wants the tray says yes; the icon itself is never shown there.
"""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication, QMenu, QStyle, QSystemTrayIcon

from .actions import Entries, build_menu


class Tray(QObject):
    """The icon, its menu, and its messages."""

    def __init__(
        self,
        entries: Entries,
        on_activate: Callable[[], None],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        # No icon of our own yet: a disk from the style, so that the tray
        # has something to draw.
        icon = QApplication.style().standardIcon(QStyle.SP_DriveHDIcon)
        self.icon = QSystemTrayIcon(icon, self)
        self.menu = build_menu(None, entries)
        self.icon.setContextMenu(self.menu)
        self.icon.activated.connect(
            lambda reason: reason
            in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick)
            and on_activate()
        )

    def show(self) -> None:
        self.icon.show()

    def hide(self) -> None:
        self.icon.hide()

    def set_tooltip(self, text: str) -> None:
        self.icon.setToolTip(text)

    def notify(self, title: str, text: str) -> None:
        self.icon.showMessage(title, text, QSystemTrayIcon.Information)
