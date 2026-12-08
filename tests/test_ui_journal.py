"""The log window: Tools → Log…, the term field, the folder button."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

from containerhelper import i18n, journal  # noqa: E402
from containerhelper.journal import MAX_KEEP_DAYS, Journal  # noqa: E402
from containerhelper.ui.app import JOURNAL, MainWindow  # noqa: E402
from containerhelper.ui.journal_dialog import KEEP_DAYS_KEY  # noqa: E402
from containerhelper.ui.language import apply_language  # noqa: E402


class Fixture(unittest.TestCase):
    def setUp(self):
        self.addCleanup(apply_language, i18n.current())
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        self.window = MainWindow(data_dir=self.data)
        self.addCleanup(self.window.close)
        saved = journal.current()
        self.addCleanup(lambda: journal.set_current(saved))
        journal.set_current(None)
        self.dialog = self.window.build_journal_dialog()
        self.addCleanup(self.dialog.close)


class JournalDialogTests(Fixture):
    def test_the_item_is_in_the_tools_menu(self):
        action = self.window.commands[JOURNAL.id]
        self.assertIn(action, self.window._menus["menu.tools"].actions())

    def test_zero_keeps_everything_and_says_so(self):
        keep = self.dialog.keep
        self.assertEqual((keep.minimum(), keep.maximum()), (0, MAX_KEEP_DAYS))
        self.assertEqual(keep.value(), 0)
        self.assertEqual(keep.text(), keep.specialValueText())
        self.assertTrue(keep.specialValueText())

    def test_typing_deletes_nothing_until_the_window_closes(self):
        """Typed 30 passes through 3: a cleanup per keystroke would delete
        for good what was meant to be kept for a month."""
        running = Journal(self.data / "logs")
        journal.set_current(running)
        self.dialog.keep.lineEdit().selectAll()
        QTest.keyClicks(self.dialog.keep, "30")
        self.assertEqual(running.keep_days, 0)
        self.dialog.reject()
        self.assertEqual(running.keep_days, 30)

    def test_a_typed_term_is_stored_and_applied(self):
        running = Journal(self.data / "logs")
        journal.set_current(running)
        self.dialog.keep.lineEdit().setText("30")
        self.dialog.reject()
        self.assertEqual(self.window.settings.value(KEEP_DAYS_KEY, 0, type=int), 30)
        self.assertEqual(running.keep_days, 30)
        reopened = self.window.build_journal_dialog()
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.keep.value(), 30)

    def test_a_stored_term_out_of_range_is_held_to_it(self):
        self.window.settings.setValue(KEEP_DAYS_KEY, 9999)
        reopened = self.window.build_journal_dialog()
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.keep.value(), MAX_KEEP_DAYS)

    def test_the_folder_button_opens_the_logs_folder(self):
        opened: list[Path] = []
        self.dialog.open_folder = opened.append
        self.dialog.open_button.click()
        self.assertEqual(opened, [self.data / "logs"])
        self.assertTrue((self.data / "logs").is_dir())

    def test_the_language_switches(self):
        apply_language("en")
        _app.processEvents()
        self.assertEqual(self.dialog.windowTitle(), "Log")
        self.assertEqual(self.dialog.keep.specialValueText(), "forever")


if __name__ == "__main__":
    unittest.main()
