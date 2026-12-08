"""Actions: one `QAction` per command, found by id.

A command lives in one place and shows up in several: a button on a tab, the
tab's context menu, the menu bar, a key. All of them hold the same `QAction`,
so "available" is one state, not a copy per place that someone forgets to
update — a button enabled while the same item in the menu is greyed out says
two different things about one command.

The id is the catalog key of the action's menu text. One name per idea: the
key already is stable and unique, and the shortcuts, when a person can
change them, will be stored by it.

Text and tooltips are set in `Actions.retranslate`, which the owner calls
from its own `retranslate`. The text carries a mnemonic (`&`): a menu's
letters must not repeat, in any language, and `tests/test_ui_actions.py`
checks every menu in every catalog.

A shortcut is scoped. One given to an action of a tab is live only while the
tab is shown (Qt skips actions of hidden widgets); one given to an action of
a table (`scope`) only while the table has the focus. That is what lets
Delete remove a record on Records and a source on Calculation, and keeps
Delete in a text field a text-field key. An action in the menu bar is live
on every tab: a scoped key does not go there.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterator, Sequence

from PySide6.QtCore import QEvent, QItemSelectionModel, QObject, QPoint, Qt
from PySide6.QtGui import QAction, QContextMenuEvent, QKeySequence
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QAbstractScrollArea,
    QCheckBox,
    QMenu,
    QWidget,
)

from ..i18n import tr

#: A key: one of Qt's standard ones (Copy, Delete — the platform decides the
#: keys) or a portable string ("Ctrl+1") where Qt has no standard one.
Key = QKeySequence.StandardKey | str


@dataclass(frozen=True)
class Spec:
    """What an action is, apart from what it does."""

    #: The catalog key of the menu text, and the action's id.
    id: str
    #: The catalog key of the tooltip; empty for none. A menu item's text is
    #: usually all there is to say, and a tooltip that retells it is noise.
    tip: str = ""
    keys: tuple[Key, ...] = ()
    checkable: bool = False


def sequences(keys: Sequence[Key]) -> list[QKeySequence]:
    found: list[QKeySequence] = []
    for key in keys:
        if isinstance(key, QKeySequence.StandardKey):
            found.extend(QKeySequence.keyBindings(key))
        else:
            found.append(QKeySequence(key))
    return found


class Actions:
    """One owner's actions by id."""

    def __init__(self, owner: QWidget) -> None:
        self._owner = owner
        self._actions: dict[str, QAction] = {}
        self._specs: dict[str, Spec] = {}

    def add(
        self,
        spec: Spec,
        slot: Callable[..., object] | None = None,
        scope: QWidget | None = None,
    ) -> QAction:
        """Make the action. `scope` narrows its keys to one widget's focus.

        Without a scope the action is added to the owner, so its keys are
        live while the owner is shown. A checkable action calls the slot
        with its new state; any other calls it with nothing — `triggered`
        carries a boolean, and a slot without a parameter for it would get
        it in its first name.
        """
        if spec.id in self._actions:
            raise ValueError(f"action {spec.id} is already registered")
        action = QAction(self._owner)
        action.setObjectName(spec.id)
        action.setCheckable(spec.checkable)
        action.setShortcuts(sequences(spec.keys))
        if spec.keys:
            if scope is not None:
                action.setShortcutContext(Qt.WidgetWithChildrenShortcut)
            (scope or self._owner).addAction(action)
        if slot is not None:
            if spec.checkable:
                action.toggled.connect(slot)
            else:
                action.triggered.connect(lambda _checked=False: slot())
        self._actions[spec.id] = action
        self._specs[spec.id] = spec
        return action

    def __getitem__(self, action_id: str) -> QAction:
        return self._actions[action_id]

    def __iter__(self) -> Iterator[QAction]:
        return iter(self._actions.values())

    def retranslate(self) -> None:
        for action_id, action in self._actions.items():
            spec = self._specs[action_id]
            action.setText(tr(spec.id))
            if spec.tip:
                action.setToolTip(tr(spec.tip))


def bind_button(button: QAbstractButton, action: QAction) -> None:
    """Let a button press the action and follow its "available".

    The button keeps its own caption: a button's text has neither the
    mnemonic nor the ellipsis of a menu item, and the row of buttons is
    measured by it.
    """
    button.clicked.connect(lambda _checked=False: action.trigger())

    def follow() -> None:
        button.setEnabled(action.isEnabled())

    action.changed.connect(follow)
    follow()


def bind_check(box: QCheckBox, action: QAction) -> None:
    """Keep a check box and a checkable action in one state.

    Each sets the other only when they differ, so the pair does not echo,
    and the box's own `toggled` handler runs once per change.
    """
    action.setChecked(box.isChecked())
    box.toggled.connect(
        lambda checked: action.isChecked() != checked and action.setChecked(checked)
    )
    action.toggled.connect(
        lambda checked: box.isChecked() != checked and box.setChecked(checked)
    )


#: A separator in a list of menu entries.
SEPARATOR = None

Entries = Sequence["QAction | None"]


def build_menu(parent: QWidget, entries: Entries) -> QMenu:
    """A menu of the entries; hidden actions take no separator with them.

    Separators are collapsed where nothing visible stands between them, so
    a menu whose middle group is hidden for this row does not show two lines
    in a row.
    """
    menu = QMenu(parent)
    menu.setToolTipsVisible(True)
    pending = False
    for entry in entries:
        if entry is SEPARATOR:
            pending = bool(menu.actions())
            continue
        if not entry.isVisible():
            continue
        if pending:
            menu.addSeparator()
            pending = False
        menu.addAction(entry)
    return menu


def open_menu(menu: QMenu, where: QPoint) -> None:
    """Show a context menu and wait for it. Replaced in tests: a shown menu
    blocks until it is closed, and a test has nothing to close it with."""
    menu.exec(where)


def attach_menu(
    widget: QWidget, entries: Callable[[QPoint], Entries]
) -> Callable[[QPoint], QMenu]:
    """Give a widget a context menu built at each showing.

    `entries` gets the click position (in a table, its viewport's
    coordinates, as `rowAt` wants them) and is
    where the owner brings the actions up to date for what was clicked. The
    returned function builds the menu without showing it: that is what the
    tests call, since a shown menu would block them.
    """

    def menu_at(position: QPoint) -> QMenu:
        return build_menu(widget, entries(position))

    # A table reports the click in its viewport's coordinates, not its own:
    # mapped from the table itself, the menu would open a header too high.
    origin = widget.viewport() if isinstance(widget, QAbstractScrollArea) else widget

    def show(position: QPoint) -> None:
        menu = menu_at(position)
        if menu.actions():
            open_menu(menu, origin.mapToGlobal(position))
        menu.deleteLater()

    widget.setContextMenuPolicy(Qt.CustomContextMenu)
    widget.customContextMenuRequested.connect(show)
    KeyboardMenu(widget, show)
    return menu_at


def keyboard_position(widget: QWidget) -> QPoint:
    """Where a menu opened from the keyboard is about, in `attach_menu`'s
    coordinates: the current row of a view, the middle of anything else.

    A view without a current row gets the first one as current, not as
    selected: the focus frame then shows which row the menu speaks of, and
    a table that selects nothing still selects nothing.
    """
    if not isinstance(widget, QAbstractItemView):
        return widget.rect().center()
    index = widget.currentIndex()
    model = widget.model()
    if not index.isValid() and model is not None and model.rowCount() > 0:
        index = model.index(0, 0)
        widget.selectionModel().setCurrentIndex(index, QItemSelectionModel.NoUpdate)
    if not index.isValid():
        return QPoint(0, 0)
    widget.scrollTo(index)
    return widget.visualRect(index).center()


class KeyboardMenu(QObject):
    """Opens a widget's context menu from the keyboard at the right row.

    The Menu key and Shift+F10 reach a table with a position in the table's
    own coordinates — Qt takes it from the current cell plus the header —
    while a mouse click comes in the viewport's. Read as a click, the
    keyboard menu spoke of the row below the current one, and in a table
    without a current row, of whichever row stood in the middle.
    """

    def __init__(self, widget: QWidget, show: Callable[[QPoint], None]) -> None:
        super().__init__(widget)
        self._widget = widget
        self._show = show
        widget.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 — Qt's name
        if (
            event.type() == QEvent.Type.ContextMenu
            and event.reason() == QContextMenuEvent.Reason.Keyboard
        ):
            self._show(keyboard_position(self._widget))
            return True
        return False


def mnemonic(text: str) -> str:
    """The mnemonic letter of a menu text, lower-cased; empty for none.

    `&&` is a literal ampersand, not a mnemonic.
    """
    index = 0
    while index < len(text) - 1:
        if text[index] == "&":
            if text[index + 1] != "&":
                return text[index + 1].lower()
            index += 1
        index += 1
    return ""
