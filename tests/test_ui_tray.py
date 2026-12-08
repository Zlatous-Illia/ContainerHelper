"""The tray, one window per data folder, and starting with Windows."""

import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

from containerhelper import jobs, system  # noqa: E402
from containerhelper.collect import Step  # noqa: E402
from containerhelper.jobs import JobFiles  # noqa: E402
from containerhelper.ui import app as app_module  # noqa: E402
from containerhelper.ui.app import (  # noqa: E402
    AUTOSTART,
    EXIT_ON_CLOSE,
    TRAY_ARGUMENT,
    TRAY_COLLECT,
    TRAY_STOP,
    MainWindow,
    autostart_command,
    open_window,
)
from containerhelper.ui.collect_dialog import (  # noqa: E402
    CLOSE_BACKGROUND,
    CLOSE_STOP,
    PATH_KEY,
)
from containerhelper.ui.instance import SingleInstance, tell_first  # noqa: E402
from containerhelper.veracrypt import SIGNER  # noqa: E402

from tests.test_ui_collect import TINY, InProcessWorker, drain  # noqa: E402
from tests.test_veracrypt import Fake, make_install  # noqa: E402


def wait_for(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        _app.processEvents()
        time.sleep(0.01)
    return condition()


class Folder(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir()


class SingleInstanceTests(Folder):
    """A second copy on one data folder does not open a window."""

    def claimed(self, folder):
        instance = SingleInstance(folder)
        self.addCleanup(instance.release)
        return instance, instance.claim()

    def test_the_second_claim_on_a_folder_fails(self):
        _first, first = self.claimed(self.data)
        _second, second = self.claimed(self.data)
        self.assertTrue(first)
        self.assertFalse(second)

    def test_another_folder_is_another_claim(self):
        other = self.root / "other"
        other.mkdir()
        self.assertTrue(self.claimed(self.data)[1])
        self.assertTrue(self.claimed(other)[1])

    def test_a_released_folder_can_be_claimed_again(self):
        first, _ = self.claimed(self.data)
        first.release()
        self.assertTrue(self.claimed(self.data)[1])

    def test_the_second_launch_raises_the_first_window(self):
        first, _ = self.claimed(self.data)
        raised = []
        first.activated.connect(lambda: raised.append(True))
        self.assertTrue(tell_first(self.data))
        self.assertTrue(wait_for(lambda: raised))

    def test_nobody_to_tell_is_said(self):
        self.assertFalse(tell_first(self.data))


class OpenWindowTests(Folder):
    """Review of 3c, Q1: two copies would both take up one collection job —
    one carrying it while the other archives it. The second never gets as far
    as the survey."""

    def setUp(self):
        super().setUp()
        self.surveyed = []
        real = jobs.survey

        def survey(data_dir):
            # Windows of earlier tests may still have their survey pending.
            if data_dir == self.data:
                self.surveyed.append(data_dir)
            return real(data_dir)

        patcher = mock.patch.object(jobs, "survey", survey)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.told = []

    def open(self, argv=()):
        window = open_window(
            self.data, list(argv), inform=lambda title, text: self.told.append(text)
        )
        if window is not None:
            self.addCleanup(window.close)
        return window

    def test_only_the_first_copy_takes_up_the_jobs(self):
        first = self.open()
        self.assertIsNotNone(first)
        raised = []
        first.findChild(SingleInstance).activated.connect(lambda: raised.append(True))
        self.assertTrue(wait_for(lambda: self.surveyed))

        self.assertIsNone(self.open())
        self.assertTrue(wait_for(lambda: raised))
        _app.processEvents()
        self.assertEqual(len(self.surveyed), 1)
        self.assertEqual(self.told, [])

    def test_a_start_with_windows_asks_nothing_of_the_first(self):
        self.assertIsNotNone(self.open())
        with mock.patch.object(app_module, "tell_first") as tell:
            self.assertIsNone(self.open([TRAY_ARGUMENT]))
        tell.assert_not_called()

    def test_a_first_copy_that_does_not_answer_is_said(self):
        holder = SingleInstance(self.data)
        self.addCleanup(holder.release)
        holder.claim()
        with mock.patch.object(app_module, "tell_first", return_value=False):
            self.assertIsNone(self.open())
        self.assertEqual(len(self.told), 1)
        self.assertIn(str(self.data), self.told[0])

    def test_a_closed_window_lets_the_folder_go(self):
        self.open().close()
        self.assertIsNotNone(self.open())


class TrayWindow(Folder):
    def setUp(self):
        super().setUp()
        self.window = MainWindow(data_dir=self.data)
        self.addCleanup(self.end_window)
        self.window.tray_available = lambda: True
        self.notes = []
        self.window.notify = lambda title, text: self.notes.append((title, text))
        self.quit = []
        self.window.quitRequested.connect(lambda: self.quit.append(True))

    def end_window(self):
        """Close for good: hidden to the tray, the window and a dialog it
        keeps would follow a job into the next test."""
        window = self.window
        if window._collect is not None:
            window._collect.ask_close = lambda: CLOSE_BACKGROUND
            window._collect.let_go()
        window._quitting = True
        window.close()
        window.deleteLater()


class CloseTests(TrayWindow):
    def test_closing_hides_to_the_tray_and_says_so_once(self):
        self.window.show()
        self.window.close()
        self.assertFalse(self.window.isVisible())
        self.assertEqual(self.quit, [])
        self.window.show()
        self.window.close()
        self.assertEqual(len(self.notes), 1)

    def test_the_tray_brings_it_back(self):
        self.window.close()
        self.window.bring_up()
        self.assertTrue(self.window.isVisible())

    def test_exit_on_close_quits(self):
        self.window.commands[EXIT_ON_CLOSE.id].setChecked(True)
        self.window.close()
        self.assertEqual(self.quit, [True])
        self.assertTrue(self.window.settings.value("window/exit_on_close", type=bool))

    def test_exit_quits_even_with_the_tray(self):
        self.window.quit_program()
        self.assertEqual(self.quit, [True])

    def test_without_a_tray_closing_quits(self):
        self.window.tray_available = lambda: False
        self.window.close()
        self.assertEqual(self.quit, [True])


class CollectionTests(TrayWindow):
    """A collection left in the background is followed from the tray."""

    def setUp(self):
        super().setUp()
        veracrypt = make_install(
            self.root / "VeraCrypt", "VeraCrypt Format.exe", "VeraCrypt.exe"
        )
        self.window.settings.setValue(PATH_KEY, str(veracrypt))
        self.worker = InProcessWorker(Fake())
        self.worker.gate = threading.Event()
        self.addCleanup(self.worker.join)
        self.addCleanup(self.worker.gate.set)
        self.choice = CLOSE_BACKGROUND
        self.window.show_collect_dialog = self.start_and_leave
        self.window.confirm = lambda *_: True

    def start_and_leave(self, dialog):
        """What a person does: Start, then close the dialog, choosing."""
        # The empty volumes only: the window offers the file sets too.
        dialog.steps = lambda: [Step(mib) for mib in TINY]
        dialog._workdir = self.root
        dialog.launch_worker = self.worker
        dialog.is_admin = lambda: True
        dialog.file_signer = lambda path: SIGNER
        dialog.confirm = lambda *_: True
        dialog.ask_close = lambda: self.choice
        dialog.show()
        if not dialog.running():
            dialog._start()
        dialog.reject()

    def test_the_background_hides_the_dialog_and_follows_on(self):
        self.window._collect_points()
        dialog = self.window._collect
        self.assertIsNotNone(dialog)
        self.assertFalse(dialog.isVisible())
        self.assertTrue(dialog.running())
        self.assertTrue(self.window.commands[TRAY_COLLECT.id].isEnabled())
        self.assertTrue(self.window.commands[TRAY_STOP.id].isEnabled())

        self.worker.gate.set()
        drain(dialog)
        # The measurements arrived while the dialog was hidden, and the end
        # is told from the tray.
        points = self.window.records_tab.store.calibration_points()
        self.assertEqual(sorted(record.container_mib for record in points), list(TINY))
        self.assertEqual(len(self.notes), 1)
        self.assertIn("закончен", self.notes[0][0])
        self.assertIsNone(self.window._collect)
        self.assertFalse(self.window.commands[TRAY_COLLECT.id].isEnabled())

    def test_the_tray_shows_the_same_dialog_again(self):
        self.window._collect_points()
        dialog = self.window._collect
        shown = []
        self.window.show_collect_dialog = shown.append
        self.window.commands[TRAY_COLLECT.id].trigger()
        self.assertEqual(shown, [dialog])

    def test_stop_from_the_tray_asks_the_worker_to_stop(self):
        self.window._collect_points()
        job = JobFiles(self.worker.plans[0].directory)
        self.window.commands[TRAY_STOP.id].trigger()
        self.assertTrue(job.cancel_requested())
        self.assertFalse(self.window.commands[TRAY_STOP.id].isEnabled())

    def test_without_the_tray_the_background_lets_the_job_go(self):
        self.window.commands[EXIT_ON_CLOSE.id].setChecked(True)
        self.window._collect_points()
        self.assertIsNone(self.window._collect)
        self.assertTrue(jobs.live_jobs(self.data))

    def quit_with(self, choice):
        self.window._collect_points()
        dialog = self.window._collect
        asked = []
        dialog.ask_close = lambda: asked.append(dialog.keep_in_background()) or choice
        self.window.quit_program()
        return dialog, asked

    def test_exit_mid_collection_can_leave_it_running(self):
        dialog, asked = self.quit_with(CLOSE_BACKGROUND)
        # Asked as without the tray: the program is going.
        self.assertEqual(asked, [False])
        self.assertEqual(self.quit, [True])
        self.assertFalse(dialog.running())
        job = JobFiles(self.worker.plans[0].directory)
        self.assertFalse(job.cancel_requested())

    def test_exit_mid_collection_can_stop_it(self):
        self.quit_with(CLOSE_STOP)
        self.assertEqual(self.quit, [True])
        self.assertTrue(JobFiles(self.worker.plans[0].directory).cancel_requested())

    def test_a_stop_waited_for_in_front_of_the_dialog_is_not_told(self):
        self.choice = CLOSE_STOP
        self.window.show_collect_dialog = self.start_and_stop
        self.window._collect_points()
        self.assertEqual(self.notes, [])
        self.assertIsNone(self.window._collect)

    def start_and_stop(self, dialog):
        self.start_and_leave(dialog)
        self.assertTrue(dialog.isVisible())
        self.worker.gate.set()
        drain(dialog)
        self.assertFalse(dialog.isVisible())

    def test_the_tray_does_not_open_the_shown_dialog_twice(self):
        self.window._collect_points()
        dialog = self.window._collect
        dialog.show()
        shown = []
        self.window.show_collect_dialog = shown.append
        self.window.commands[TRAY_COLLECT.id].trigger()
        self.assertEqual(shown, [])

    def test_a_hidden_start_follows_a_live_job_hidden(self):
        self.window.commands[EXIT_ON_CLOSE.id].setChecked(True)
        self.window._collect_points()  # left to run without the window
        self.window.commands[EXIT_ON_CLOSE.id].setChecked(False)
        shown = []
        self.window.show_collect_dialog = shown.append
        self.assertFalse(self.window.isVisible())
        self.window.resume_jobs()
        self.assertEqual(shown, [])
        self.assertTrue(self.window._collect.running())
        self.assertTrue(self.window.commands[TRAY_COLLECT.id].isEnabled())

    def test_a_hidden_start_tells_the_carried_from_the_tray(self):
        self.window.commands[EXIT_ON_CLOSE.id].setChecked(True)
        self.window._collect_points()  # left to run without the window
        self.worker.gate.set()
        self.worker.join()
        self.window.commands[EXIT_ON_CLOSE.id].setChecked(False)
        told = []
        self.window.inform = lambda *args: told.append(args)
        self.window.resume_jobs()
        self.assertEqual(told, [])
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(len(self.window.records_tab.store.calibration_points()), len(TINY))

    def test_exit_mid_collection_can_be_called_off(self):
        dialog, _asked = self.quit_with(None)
        self.assertEqual(self.quit, [])
        self.assertTrue(dialog.running())
        # The close from the cleanup must not ask again.
        dialog.ask_close = lambda: CLOSE_BACKGROUND


class AutostartTests(TrayWindow):
    def setUp(self):
        super().setUp()
        self.written = []
        self.stored = None
        self.window.read_autostart = lambda: self.stored
        self.window.write_autostart = self.write

    def write(self, command):
        self.written.append(command)
        self.stored = command
        return True

    def action(self):
        self.window._refresh_autostart()
        return self.window.commands[AUTOSTART.id]

    def test_ticked_when_it_starts_this_copy(self):
        self.stored = self.window.autostart_command()
        self.assertTrue(self.action().isChecked())

    def test_another_copy_is_named_not_ticked(self):
        self.stored = r'"D:\Old\ContainerHelper.exe" --tray'
        action = self.action()
        self.assertFalse(action.isChecked())
        self.assertIn(r"D:\Old\ContainerHelper.exe", action.toolTip())

    def test_ticking_points_it_here_and_unticking_removes_it(self):
        action = self.action()
        action.setChecked(True)
        action.setChecked(False)
        self.assertEqual(self.written, [self.window.autostart_command(), None])

    def test_a_refused_write_is_said_and_the_tick_follows_the_registry(self):
        errors = []
        self.window.records_tab.report_error = lambda *args: errors.append(args)
        self.window.write_autostart = lambda command: False
        action = self.action()
        action.setChecked(True)
        self.assertEqual(len(errors), 1)
        self.assertFalse(action.isChecked())

    def test_the_command_starts_hidden_on_this_data_folder(self):
        command = autostart_command(self.data)
        self.assertIn(TRAY_ARGUMENT, command)
        self.assertIn(subprocess.list2cmdline(["--data", str(self.data)]), command)
        # From the sources the package is put on the path by the command.
        self.assertIn("runpy", command)


@unittest.skipUnless(system.IS_WINDOWS, "the Run key")
class RunKeyTests(unittest.TestCase):
    """Against a key of the tests' own: the real Run key is not touched."""

    KEY = r"Software\ContainerHelper-tests\Run"

    def setUp(self):
        import winreg

        from containerhelper.system import windows

        patcher = mock.patch.object(windows, "RUN_KEY", self.KEY)
        patcher.start()
        self.addCleanup(patcher.stop)

        def remove():
            for key in (self.KEY, r"Software\ContainerHelper-tests"):
                try:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
                except OSError:
                    pass

        self.addCleanup(remove)

    def test_written_read_and_removed(self):
        self.assertIsNone(system.autostart_command())
        self.assertTrue(system.set_autostart('"C:\\A B\\x.exe" --tray'))
        self.assertEqual(system.autostart_command(), '"C:\\A B\\x.exe" --tray')
        self.assertTrue(system.set_autostart(None))
        self.assertIsNone(system.autostart_command())
        # Removing what is not there is no failure.
        self.assertTrue(system.set_autostart(None))


if __name__ == "__main__":
    unittest.main()
