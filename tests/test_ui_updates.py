"""The update check in the window: the Help items, the settings, the answer."""

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QUrl  # noqa: E402
from PySide6.QtGui import QTextDocument  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

from containerhelper import __version__, i18n, updates  # noqa: E402
from containerhelper.ui import app as app_module  # noqa: E402
from containerhelper.ui.app import MainWindow  # noqa: E402
from containerhelper.ui.language import apply_language  # noqa: E402
from containerhelper.ui import update_check  # noqa: E402
from containerhelper.ui.update_check import UpdateDialog, open_https  # noqa: E402
from tests.test_updates import answer  # noqa: E402

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.addCleanup(apply_language, i18n.current())
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.window = MainWindow(data_dir=Path(folder.name))
        self.told: list[tuple[str, str]] = []
        self.window.inform = lambda title, text: self.told.append((title, text))
        self.asked: list[str] = []
        self.reply = answer("v99.0.0")
        self.window.update_check.fetch = self.fetch

    def tearDown(self):
        # A check started and not waited for must not answer a closed window.
        self.window.update_check.wait(5)
        _app.processEvents()
        for dialog in self.window.findChildren(UpdateDialog):
            dialog.close()
        self.window.close()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def fetch(self, current: str) -> bytes:
        self.asked.append(current)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def run_check(self, manual: bool) -> None:
        """The check as the window starts it, waited out."""
        self.window.update_check.start(manual)
        self.window.update_check.wait(5)
        _app.processEvents()

    def dialog(self) -> UpdateDialog | None:
        found = [d for d in self.window.findChildren(UpdateDialog) if d.isVisible()]
        return found[0] if found else None

    def setting(self, key):
        return self.window.settings.value(key)


class HiddenTests(Fixture):
    """Started hidden in the tray, the automatic check pops nothing up: the
    release waits until the window is shown."""

    def test_the_release_waits_for_the_window(self):
        self.window.tray_available = lambda: True
        self.run_check(manual=False)
        self.assertIsNone(self.dialog())
        self.window.bring_up()
        self.assertIsNotNone(self.dialog())


class MenuTests(Fixture):
    def test_help_holds_the_check_and_the_switch(self):
        texts = [a.text() for a in self.window._menus["menu.help"].actions()]
        self.assertIn(i18n.tr(app_module.CHECK_UPDATES.id), texts)
        self.assertIn(i18n.tr(app_module.AUTO_UPDATES.id), texts)

    def test_the_automatic_check_is_off_by_default(self):
        self.assertFalse(self.window.commands[app_module.AUTO_UPDATES.id].isChecked())
        self.assertFalse(self.window.check_updates_if_due(NOW))
        self.assertEqual(self.asked, [])

    def test_the_switch_is_stored(self):
        self.window.commands[app_module.AUTO_UPDATES.id].setChecked(True)
        self.assertTrue(self.window.settings.value(app_module.UPDATES_AUTO_KEY, type=bool))

    def test_about_names_the_version(self):
        shown = []
        original = app_module.QMessageBox.about
        app_module.QMessageBox.about = lambda parent, title, text: shown.append(text)
        try:
            self.window._show_about()
        finally:
            app_module.QMessageBox.about = original
        self.assertIn(__version__, shown[0])


class ManualTests(Fixture):
    def test_newer_opens_the_notes(self):
        self.run_check(manual=True)
        dialog = self.dialog()
        self.assertIsNotNone(dialog)
        self.assertIn("99.0.0", dialog.header.text())
        self.assertIn("Fewer surprises", dialog.notes.toPlainText())
        self.assertEqual(self.asked, [__version__])

    def test_up_to_date_is_said(self):
        self.reply = answer(f"v{__version__}")
        self.run_check(manual=True)
        self.assertIsNone(self.dialog())
        self.assertEqual(len(self.told), 1)
        self.assertIn(__version__, self.told[0][1])

    def test_no_release_and_failure_are_said(self):
        for reply in (updates.NoRelease(), OSError("no route to host")):
            self.told.clear()
            self.reply = reply
            self.run_check(manual=True)
            with self.subTest(reply=type(reply).__name__):
                self.assertEqual(len(self.told), 1)
        self.assertIn("no route to host", self.told[0][1])

    def test_a_second_window_is_not_opened(self):
        self.run_check(manual=True)
        self.run_check(manual=True)
        self.assertEqual(len(self.window.findChildren(UpdateDialog)), 1)


class NotesTests(Fixture):
    def notes_for(self, body: str) -> UpdateDialog:
        self.reply = answer("v99.0.0", body=body)
        self.run_check(manual=True)
        return self.dialog()

    def test_html_is_not_rendered(self):
        dialog = self.notes_for('Text <b>bold</b> <img src="file://host/share/x.png">')
        # Shown as the characters it is, not as markup: rendered, the tags
        # would vanish from the plain text.
        self.assertIn("<b>bold</b>", dialog.notes.toPlainText())
        self.assertIn("<img", dialog.notes.toPlainText())

    def test_nothing_is_loaded_by_itself(self):
        dialog = self.notes_for("![x](file:////host/share/x.png)")
        url = QUrl("file:////host/share/x.png")
        self.assertIsNone(dialog.notes.loadResource(QTextDocument.ResourceType.ImageResource, url))

    def test_only_https_links_open(self):
        for link in ("ms-msdt:/id", "search-ms:query=x", "file:///C:/Windows", "http://example.com"):
            with self.subTest(link=link):
                self.assertFalse(open_https(QUrl(link)))

    def test_notes_survive_a_language_switch(self):
        dialog = self.notes_for("- Faster.")
        apply_language("en")
        _app.processEvents()
        self.assertIn("Faster", dialog.notes.toPlainText())

    def test_a_broken_check_does_not_kill_the_menu_item(self):
        original = update_check.updates.check

        def broken(*_):
            raise RuntimeError("boom")

        update_check.updates.check = broken
        try:
            with self.assertRaises(RuntimeError):
                self.window.update_check.run()
        finally:
            update_check.updates.check = original
        self.assertFalse(self.window.update_check.running())


class AutomaticTests(Fixture):
    def setUp(self):
        super().setUp()
        self.window.commands[app_module.AUTO_UPDATES.id].setChecked(True)

    def start_if_due(self, now=NOW) -> bool:
        started = self.window.check_updates_if_due(now)
        if started:
            self.run_check(manual=False)
        return started

    def test_once_a_day(self):
        self.assertTrue(self.start_if_due())
        # The stored time is the real one; a day later by it is due again.
        last = datetime.fromisoformat(self.setting(app_module.UPDATES_LAST_KEY))
        self.assertFalse(self.window.check_updates_if_due(last + timedelta(hours=1)))
        self.assertTrue(self.window.check_updates_if_due(last + timedelta(days=1)))

    def test_each_version_is_shown_once(self):
        self.start_if_due()
        self.assertIsNotNone(self.dialog())
        self.dialog().close()
        self.window.settings.remove(app_module.UPDATES_LAST_KEY)
        self.start_if_due()
        self.assertIsNone(self.dialog())
        # From the menu it is shown again: a person asked.
        self.run_check(manual=True)
        self.assertIsNotNone(self.dialog())

    def test_silent_about_anything_else(self):
        for reply in (answer(f"v{__version__}"), updates.NoRelease(), OSError("offline")):
            self.reply = reply
            self.window.settings.remove(app_module.UPDATES_LAST_KEY)
            self.start_if_due()
        self.assertEqual(self.told, [])
        self.assertIsNone(self.dialog())

    def test_an_unreadable_stored_time_counts_as_never(self):
        self.window.settings.setValue(app_module.UPDATES_LAST_KEY, "yesterday")
        self.assertTrue(self.start_if_due())


class LanguageTests(Fixture):
    def test_the_dialog_switches(self):
        self.run_check(manual=True)
        dialog = self.dialog()
        apply_language("en")
        _app.processEvents()
        self.assertEqual(dialog.windowTitle(), "Update available")
        self.assertEqual(dialog.open_button.text(), "Open release page")
        self.assertIn("99.0.0", dialog.header.text())


if __name__ == "__main__":
    unittest.main()
