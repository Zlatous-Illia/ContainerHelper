"""Actions: the menu bar, context menus, keys, and one state per command."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt  # noqa: E402
from PySide6.QtGui import (  # noqa: E402
    QAction,
    QContextMenuEvent,
    QGuiApplication,
    QKeySequence,
)
from PySide6.QtWidgets import QApplication, QCheckBox, QWidget  # noqa: E402

_app = QApplication.instance() or QApplication([])

from containerhelper import i18n  # noqa: E402
from containerhelper.charts import point_key  # noqa: E402
from containerhelper.model import MIB  # noqa: E402
from containerhelper.records import Record, Store  # noqa: E402
from containerhelper.ui import (  # noqa: E402
    actions,
    calc_tab,
    calibration_tab,
    records_tab,
)
from containerhelper.ui.actions import (  # noqa: E402
    Actions,
    Spec,
    bind_button,
    bind_check,
    build_menu,
    mnemonic,
)
from containerhelper.ui.app import TAB_CALC, TAB_RECORDS, MainWindow  # noqa: E402
from containerhelper.ui.calibration_tab import RECOMMENDED_MIB  # noqa: E402
from containerhelper.ui.chart_window import (  # noqa: E402
    CHART_FORECAST,
    CHART_NTFS,
    CHART_SLACK,
    charts_of,
)
from containerhelper.ui.language import apply_language  # noqa: E402
from containerhelper.ui.record_dialog import RecordDialog  # noqa: E402
from tests.reference import HEADERS_AND_TAIL  # noqa: E402

#: A copy record whose prediction was checked: it is on the forecast chart.
CHECKED = Record(
    id="Checked",
    container_mib=2048,
    mounted_bytes=2048 * MIB - HEADERS_AND_TAIL,
    empty_free_bytes=2048 * MIB - HEADERS_AND_TAIL - 6 * MIB,
    file_bytes=1500 * MIB,
    file_count=40,
    left_bytes=400 * MIB,
    predicted_mib=2048,
    predicted_safety_mib=4,
)
#: A record with nothing a chart draws.
BARE = Record(id="Bare", container_mib=1024)


class MnemonicTests(unittest.TestCase):
    def test_the_letter_after_the_ampersand(self):
        self.assertEqual(mnemonic("&File"), "f")
        self.assertEqual(mnemonic("E&xit"), "x")
        self.assertEqual(mnemonic("文件(&F)"), "f")

    def test_a_doubled_ampersand_is_a_literal(self):
        self.assertEqual(mnemonic("Copy && paste"), "")
        self.assertEqual(mnemonic("A && &B"), "b")
        self.assertEqual(mnemonic("Plain"), "")


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.owner = QWidget()
        self.addCleanup(self.owner.deleteLater)
        self.commands = Actions(self.owner)

    def test_one_id_is_one_action(self):
        self.commands.add(Spec("action.records.edit"))
        with self.assertRaises(ValueError):
            self.commands.add(Spec("action.records.edit"))

    def test_text_comes_from_the_catalog_by_id(self):
        action = self.commands.add(Spec("action.records.edit", "records.edit.tip"))
        self.commands.retranslate()
        self.assertEqual(action.text(), i18n.tr("action.records.edit"))
        self.assertEqual(action.toolTip(), i18n.tr("records.edit.tip"))

    def test_a_slot_gets_no_checked_flag(self):
        """`triggered` carries a boolean; a slot without a parameter for it
        would fail, and one with a parameter would get False in it."""
        calls = []
        action = self.commands.add(Spec("action.records.edit"), lambda *args: calls.append(args))
        action.trigger()
        self.assertEqual(calls, [()])

    def test_a_scoped_key_lives_on_its_widget_only(self):
        table = QWidget(self.owner)
        action = self.commands.add(
            Spec("action.records.delete", keys=(QKeySequence.StandardKey.Delete,)),
            scope=table,
        )
        self.assertEqual(action.shortcutContext(), Qt.WidgetWithChildrenShortcut)
        self.assertIn(table, action.associatedObjects())
        self.assertNotIn(self.owner, action.associatedObjects())

    def test_a_button_follows_its_action(self):
        from PySide6.QtWidgets import QPushButton

        calls = []
        action = self.commands.add(Spec("action.records.edit"), lambda: calls.append(1))
        button = QPushButton(self.owner)
        bind_button(button, action)
        action.setEnabled(False)
        self.assertFalse(button.isEnabled())
        action.setEnabled(True)
        button.click()
        self.assertEqual(calls, [1])

    def test_a_check_box_and_its_action_are_one_state(self):
        box = QCheckBox(self.owner)
        heard = []
        box.toggled.connect(heard.append)
        action = self.commands.add(Spec("action.view.expand", checkable=True))
        bind_check(box, action)
        action.setChecked(True)
        self.assertTrue(box.isChecked())
        box.setChecked(False)
        self.assertFalse(action.isChecked())
        # Once per change, not echoed back.
        self.assertEqual(heard, [True, False])

    def test_hidden_entries_take_no_separator_with_them(self):
        first = self.commands.add(Spec("action.records.edit"))
        hidden = self.commands.add(Spec("action.records.copy"))
        hidden.setVisible(False)
        last = self.commands.add(Spec("action.records.show"))
        menu = build_menu(self.owner, [first, None, hidden, None, last])
        separators = [action for action in menu.actions() if action.isSeparator()]
        self.assertEqual(len(separators), 1)
        menu = build_menu(self.owner, [None, first, None])
        self.assertEqual(menu.actions(), [first])


class WindowFixture(unittest.TestCase):
    def setUp(self):
        self.addCleanup(apply_language, i18n.current())
        self.folder = Path(tempfile.mkdtemp())
        path = self.folder / "Records.json"
        Store(path=path, records=[CHECKED, BARE]).save()
        self.window = MainWindow(data_dir=self.folder)
        self.window.records_tab.report_error = lambda *_: None
        self.window.records_tab.load_from(path)
        self.window.show()
        _app.processEvents()

    def tearDown(self):
        for dialog in self.window.findChildren(RecordDialog):
            dialog.close()
        self.window.close()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def select_record(self, record: Record) -> None:
        table = self.window.records_tab.table
        for row in range(table.rowCount()):
            if table.item(row, 0).text() == record.name:
                table.selectRow(row)
                return
        self.fail(f"{record.name} is not in the table")


class MnemonicUniquenessTests(WindowFixture):
    """Within one menu a letter means one item, in every catalog. The
    context menus are checked whole, hidden items too: which of them is
    hidden depends on the row."""

    def menus(self):
        window = self.window
        found = {
            f"menu bar:{key}": menu.actions() for key, menu in window._menus.items()
        }
        found["menu bar"] = [menu.menuAction() for menu in window._menus.values()
                             if menu is not window._menus["menu.view.charts"]]
        records = window.records_tab
        found["records"] = records._menu_entries(QPoint())
        calc = window.calc_tab
        found["sources"] = calc._source_menu_entries(QPoint())
        found["breakdown"] = calc._breakdown_menu_entries(QPoint())
        calibration = window.calibration_tab.commands
        found["coverage"] = [
            calibration[spec.id]
            for spec in (
                calibration_tab.TAKE,
                calibration_tab.RETAKE,
                calibration_tab.RESET,
                calibration_tab.RESTORE,
                calibration_tab.SHOW,
            )
        ]
        found["slack"] = [calibration[calibration_tab.SHOW.id], calibration[calibration_tab.REMOVE.id]]
        found["tray"] = window.tray.menu.actions()
        return found

    def test_every_item_has_its_own_letter_in_every_language(self):
        for code in i18n.LANGUAGES:
            apply_language(code)
            _app.processEvents()
            for name, entries in self.menus().items():
                items = [entry for entry in entries if entry is not None and not entry.isSeparator()]
                letters = [mnemonic(item.text()) for item in items]
                with self.subTest(code=code, menu=name):
                    self.assertNotIn("", letters, [item.text() for item in items])
                    self.assertEqual(
                        len(set(letters)), len(letters), [item.text() for item in items]
                    )


class StateTests(WindowFixture):
    def test_row_actions_wait_for_a_row(self):
        records = self.window.records_tab
        records.table.clearSelection()
        for spec in (records_tab.EDIT, records_tab.DELETE, records_tab.DUPLICATE, records_tab.COPY):
            self.assertFalse(records.commands[spec.id].isEnabled())
        self.assertFalse(records._action_buttons[1][0].isEnabled())
        self.select_record(CHECKED)
        for spec in (records_tab.EDIT, records_tab.DELETE, records_tab.DUPLICATE, records_tab.COPY):
            self.assertTrue(records.commands[spec.id].isEnabled())
        self.assertTrue(records._action_buttons[1][0].isEnabled())

    def test_the_menu_bar_holds_the_tab_s_action_not_a_copy(self):
        """Disable all own measurements is greyed out in the Tools menu
        exactly when its button on the tab is."""
        tab = self.window.calibration_tab
        action = tab.commands[calibration_tab.RESET_ALL.id]
        self.assertIn(action, self.window._menus["menu.tools"].actions())
        self.assertFalse(tab.reset_all_button.isEnabled())
        self.assertFalse(action.isEnabled())
        size = RECOMMENDED_MIB[0]
        self.window.records_tab.store_calibration_point(
            Record(
                id="",
                container_mib=size,
                mounted_bytes=size * MIB - HEADERS_AND_TAIL,
                empty_free_bytes=size * MIB - 20 * MIB,
            )
        )
        self.assertTrue(action.isEnabled())
        self.assertTrue(tab.reset_all_button.isEnabled())

    def test_show_on_chart_only_for_what_a_chart_draws(self):
        records = self.window.records_tab
        self.select_record(BARE)
        self.assertFalse(records.commands[records_tab.SHOW.id].isEnabled())
        self.select_record(CHECKED)
        self.assertTrue(records.commands[records_tab.SHOW.id].isEnabled())

    def test_the_full_height_item_is_the_check_box(self):
        action = self.window.commands["action.view.expand"]
        action.trigger()
        self.assertTrue(self.window.expand_tables.isChecked())
        self.window.expand_tables.setChecked(False)
        self.assertFalse(action.isChecked())


class KeyTests(WindowFixture):
    def keyed(self):
        """Every action with a key, and the widgets that make it live."""
        for action in self.window.findChildren(QAction):
            if action.shortcuts():
                yield action

    def test_no_key_means_two_things_on_one_screen(self):
        """Qt fires neither of two live actions on one key. A window-wide
        key may repeat only on another tab, which is hidden while it is
        live, or in a narrower scope (a table's)."""
        tabs = {
            id(tab): tab_id
            for tab, tab_id in (
                (self.window.calc_tab, "calc"),
                (self.window.records_tab, "records"),
                (self.window.model_tab, "model"),
                (self.window.calibration_tab, "calibration"),
            )
        }
        live = []
        for action in self.keyed():
            if action.shortcutContext() != Qt.WindowShortcut:
                continue
            place = "window"
            for owner in action.associatedObjects():
                place = tabs.get(id(owner), place)
            for sequence in action.shortcuts():
                live.append((place, sequence.toString(), action.objectName()))
        for index, (place, key, name) in enumerate(live):
            for other_place, other_key, other in live[index + 1:]:
                if key == other_key and (place == other_place or "window" in (place, other_place)):
                    self.fail(f"{key}: {name} and {other}")

    def test_no_key_is_given_twice_in_one_table(self):
        scoped: dict[tuple[int, str], str] = {}
        for action in self.keyed():
            if action.shortcutContext() != Qt.WidgetWithChildrenShortcut:
                continue
            for owner in action.associatedObjects():
                for sequence in action.shortcuts():
                    slot = (id(owner), sequence.toString())
                    self.assertNotIn(slot, scoped, f"{slot[1]}: {scoped.get(slot)} and {action.objectName()}")
                    scoped[slot] = action.objectName()

    def test_delete_in_the_size_field_is_the_field_s(self):
        remove = self.window.calc_tab.commands[calc_tab.REMOVE.id]
        self.assertEqual(remove.shortcutContext(), Qt.WidgetWithChildrenShortcut)
        self.assertEqual(remove.associatedObjects(), [self.window.calc_tab.source_table])

    def test_standard_keys(self):
        actions = self.window.commands
        expected = {
            "action.file.pick": QKeySequence.StandardKey.Open,
            "action.file.new": QKeySequence.StandardKey.New,
        }
        for action_id, key in expected.items():
            with self.subTest(action_id):
                self.assertEqual(actions[action_id].shortcuts(), QKeySequence.keyBindings(key))
        records = self.window.records_tab.commands
        self.assertEqual(
            records[records_tab.DELETE.id].shortcuts(),
            QKeySequence.keyBindings(QKeySequence.StandardKey.Delete),
        )
        self.assertEqual(actions["action.view.records"].shortcut(), QKeySequence("Ctrl+2"))


class CommandTests(WindowFixture):
    def test_new_record_from_the_menu_shows_the_records_tab(self):
        self.window._select_tab(TAB_CALC)
        self.window.commands["action.file.new"].trigger()
        self.assertEqual(self.window.current_tab_id(), TAB_RECORDS)
        self.assertEqual(len(self.window.records_tab._creators), 1)

    def test_a_tab_by_its_number(self):
        self.window.commands["action.view.records"].trigger()
        self.assertEqual(self.window.current_tab_id(), TAB_RECORDS)

    def test_duplicate_stores_nothing_until_saved(self):
        records = self.window.records_tab
        self.select_record(CHECKED)
        original = records.store.records[0]
        dialog = records._duplicate()
        self.assertEqual(len(records.store.records), 2)
        copy = dialog.result_record()
        self.assertIsNot(copy, original)
        self.assertEqual(copy.container_mib, original.container_mib)
        self.assertEqual(copy.file_count, original.file_count)
        # The original's own: its name, its left space, its prediction. The
        # date is the window's: a new record is stamped when it opens.
        self.assertEqual(copy.id, "")
        for field in ("left_bytes", "predicted_mib", "predicted_safety_mib"):
            self.assertIsNone(getattr(copy, field))
        dialog.accept()
        self.assertEqual(len(records.store.records), 3)
        self.assertIs(records.store.records[0], original)

    def test_copy_row_is_the_row_as_shown(self):
        records = self.window.records_tab
        self.select_record(CHECKED)
        records.commands[records_tab.COPY.id].trigger()
        cells = QGuiApplication.clipboard().text().split("\t")
        self.assertEqual(len(cells), records.table.columnCount())
        self.assertEqual(cells[0], CHECKED.name)

    def test_copy_breakdown_is_a_table_with_its_header(self):
        calc = self.window.calc_tab
        calc.size_edit.setText("700 000 000")
        calc.recalculate()
        calc.commands[calc_tab.COPY_BREAKDOWN.id].trigger()
        lines = QGuiApplication.clipboard().text().split("\n")
        self.assertEqual(len(lines), calc.table.rowCount() + 1)
        self.assertEqual(lines[0].split("\t")[0], calc.table.horizontalHeaderItem(0).text())

    def test_nothing_to_copy_without_a_result(self):
        calc = self.window.calc_tab
        calc.size_edit.setText("")
        calc.recalculate()
        self.assertFalse(calc.commands[calc_tab.COPY_RESULT.id].isEnabled())
        self.assertFalse(calc.copy_button.isEnabled())

    def test_reveal_shows_the_selected_source(self):
        calc = self.window.calc_tab
        folder = Path(tempfile.mkdtemp())
        (folder / "a.bin").write_bytes(b"x" * 2048)
        calc._rescan([str(folder / "a.bin")])
        calc.source_table.selectRow(0)
        with mock.patch.object(calc_tab, "reveal") as reveal:
            calc.commands[calc_tab.REVEAL.id].trigger()
        reveal.assert_called_once_with(calc._scan.sources[0].path)

    def test_rescan_reads_the_sources_again(self):
        calc = self.window.calc_tab
        folder = Path(tempfile.mkdtemp())
        (folder / "a.bin").write_bytes(b"x" * 2048)
        calc._rescan([str(folder)])
        (folder / "b.bin").write_bytes(b"x" * 2048)
        calc.commands[calc_tab.RESCAN.id].trigger()
        self.assertEqual(calc.current_payload().file_count, 2)


class ShowOnChartTests(WindowFixture):
    def test_a_copy_record_on_the_forecast_chart(self):
        self.assertEqual(charts_of(CHECKED)[0], CHART_FORECAST)
        self.select_record(CHECKED)
        self.window.records_tab.commands[records_tab.SHOW.id].trigger()
        window = self.window._charts[CHART_FORECAST]
        self.assertTrue(window.isVisible())
        self.assertIn(CHECKED.name, window.detail.text())

    def test_a_window_without_the_point_is_passed_over(self):
        """A copy-slack measurement holds a prediction, but the forecast
        chart draws copy records only."""
        measurement = Record(
            id="",
            container_mib=1537,
            mounted_bytes=1537 * MIB - HEADERS_AND_TAIL,
            empty_free_bytes=1537 * MIB - 20 * MIB,
            file_bytes=500 * 1024,
            file_count=500,
            left_bytes=1400 * MIB,
            fileset="small-500",
            predicted_mib=1537,
            predicted_safety_mib=4,
        )
        self.window.records_tab.store_calibration_point(measurement)
        stored = self.window.records_tab.store.slack_measurements()[0]
        self.assertEqual(charts_of(stored)[0], CHART_FORECAST)
        self.window.show_point(charts_of(stored), point_key(stored))
        self.assertNotIn(CHART_FORECAST, self.window._charts)
        self.assertTrue(self.window._charts[CHART_SLACK].isVisible())

    def test_a_factory_row_on_the_ntfs_chart(self):
        tab = self.window.calibration_tab
        tab.resize(900, 900)
        row = tab.table.visualItemRect(tab.table.item(0, 0)).center()
        tab.menu_at(row)
        tab.commands[calibration_tab.SHOW.id].trigger()
        window = self.window._charts[CHART_NTFS]
        self.assertTrue(window.isVisible())
        self.assertTrue(window.detail.text())

    def test_a_bar_of_the_forecast_is_ringed_not_zoomed(self):
        """A quarter of a few records is narrower than one bar, and a bar
        cut off from its zero lies about its length."""
        self.select_record(CHECKED)
        self.window.records_tab.commands[records_tab.SHOW.id].trigger()
        window = self.window._charts[CHART_FORECAST]
        key = point_key(CHECKED)
        views = [view for view in window.views if view._find(key)]
        self.assertTrue(views)
        for view in views:
            self.assertEqual(view._marked, key)
            self.assertFalse(view.zoomed)

    def test_a_hidden_series_comes_back(self):
        self.select_record(CHECKED)
        self.window.records_tab.commands[records_tab.SHOW.id].trigger()
        window = self.window._charts[CHART_FORECAST]
        key = point_key(CHECKED)
        view = next(view for view in window.views if view._find(key))
        series, _point = view._find(key)
        view.reset_zoom()
        view.toggle_series(series.key)
        self.assertIn(series.key, view._hidden)
        self.assertTrue(window.select(key))
        self.assertNotIn(series.key, view._hidden)

    def test_the_ring_follows_a_click_and_leaves_with_the_point(self):
        self.select_record(CHECKED)
        self.window.records_tab.commands[records_tab.SHOW.id].trigger()
        window = self.window._charts[CHART_FORECAST]
        window._on_picked("elsewhere", "tip")
        self.assertTrue(all(view._marked == "elsewhere" for view in window.views))
        window._refresh_detail()
        self.assertTrue(all(view._marked is None for view in window.views))


class KeyboardMenuTests(WindowFixture):
    """The Menu key and Shift+F10 give a position in the table's own
    coordinates, the mouse in its viewport's: read as a click, the menu
    spoke of the row below the current one."""

    def open_from_keyboard(self, table) -> None:
        event = QContextMenuEvent(
            QContextMenuEvent.Reason.Keyboard, QPoint(5, 5), QPoint(5, 5)
        )
        with mock.patch.object(actions, "open_menu") as shown:
            QCoreApplication.sendEvent(table, event)
        self.assertTrue(shown.called)

    def test_the_current_row_of_a_table_that_selects_nothing(self):
        tab = self.window.calibration_tab
        tab.resize(900, 900)
        tab.table.setCurrentCell(2, 0)
        self.open_from_keyboard(tab.table)
        self.assertEqual(tab._menu_size, RECOMMENDED_MIB[2])

    def test_no_current_row_means_the_first(self):
        tab = self.window.calibration_tab
        tab.resize(900, 900)
        self.assertEqual(tab.table.currentRow(), -1)
        self.open_from_keyboard(tab.table)
        self.assertEqual(tab._menu_size, RECOMMENDED_MIB[0])
        self.assertEqual(tab.table.currentRow(), 0)
        self.assertFalse(tab.table.selectionModel().hasSelection())

    def test_a_mouse_menu_event_passes_the_filter(self):
        tab = self.window.calibration_tab
        event = QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, QPoint(5, 5), QPoint(5, 5)
        )
        with mock.patch.object(actions, "keyboard_position") as position:
            QCoreApplication.sendEvent(tab.table, event)
        position.assert_not_called()

    def test_a_mouse_click_is_left_to_the_viewport(self):
        tab = self.window.calibration_tab
        tab.resize(900, 900)
        row = tab.table.visualItemRect(tab.table.item(3, 0)).center()
        with mock.patch.object(actions, "open_menu"):
            tab.table.customContextMenuRequested.emit(row)
        self.assertEqual(tab._menu_size, RECOMMENDED_MIB[3])


class LanguageTests(WindowFixture):
    def test_menus_switch_with_the_rest(self):
        apply_language("en")
        _app.processEvents()
        titles = [menu.title() for menu in self.window._menus.values()]
        self.assertIn("&File", titles)
        self.assertEqual(
            self.window.records_tab.commands[records_tab.EDIT.id].text(), "&Edit…"
        )


if __name__ == "__main__":
    unittest.main()
