"""The automatic collection dialog: finding VeraCrypt, the plan, the run."""

import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

_settings_dir = tempfile.mkdtemp(prefix="containerhelper-settings-")
QSettings.setDefaultFormat(QSettings.IniFormat)
QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, _settings_dir)

from containerhelper.collect import (  # noqa: E402
    PHASE_CLEANUP,
    PHASE_CREATE,
    PHASE_MOUNT,
    PHASE_WRITE,
    SELF_CHECK_MIB,
    Collector,
    Progress,
    Step,
)
from containerhelper.model import MIB  # noqa: E402
from containerhelper.records import Record, Store  # noqa: E402
from containerhelper.veracrypt import VeraCrypt, install_at  # noqa: E402
from containerhelper.ui.app import MainWindow  # noqa: E402
from containerhelper.ui.collect_dialog import (  # noqa: E402
    PATH_KEY,
    CollectDialog,
    CollectWorker,
)

from tests.test_veracrypt import Fake, make_install

#: Tiny sizes: the dialog does not care what they are, and the files created
#: are real — gigabyte ones have no business here.
TINY = (1, 2, 4)


class DialogFixture(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.folder = Path(self._dir.name)
        self.veracrypt_dir = make_install(
            self.folder / "VeraCrypt", "VeraCrypt Format.exe", "VeraCrypt.exe"
        )
        self.settings = QSettings(
            str(self.folder / "settings.ini"), QSettings.IniFormat
        )
        self.errors = []
        self.chosen = ""

    def tearDown(self):
        self._dir.cleanup()

    def dialog(self, sizes=TINY, covered=()):
        """A dialog that already knows VeraCrypt, as after the first choice."""
        self.settings.setValue(PATH_KEY, str(self.veracrypt_dir))
        dialog = CollectDialog(sizes=sizes, covered=covered, settings=self.settings)
        dialog.report_error = lambda title, text: self.errors.append((title, text))
        dialog.confirm = lambda *_: True
        dialog.ask_directory = lambda *_: self.chosen
        dialog.is_admin = lambda: True
        dialog._workdir = self.folder
        return dialog

    def blind(self, **kwargs):
        """A dialog that finds VeraCrypt nowhere."""
        dialog = CollectDialog(
            sizes=kwargs.pop("sizes", TINY), settings=self.settings, **kwargs
        )
        dialog.report_error = lambda title, text: self.errors.append((title, text))
        dialog.confirm = lambda *_: True
        dialog.ask_directory = lambda *_: self.chosen
        dialog.find_install = lambda extra=(): None
        dialog._install = None
        dialog._refresh_install()
        dialog._workdir = self.folder
        return dialog


class DiscoveryTests(DialogFixture):
    """Standard places are searched automatically; the rest is asked for."""

    def test_a_missing_veracrypt_names_both_standard_places(self):
        dialog = self.blind()
        text = dialog.install_label.text()
        self.assertIn(r"C:\Program Files\VeraCrypt", text)
        self.assertIn(r"C:\Program Files (x86)\VeraCrypt", text)

    def test_nothing_starts_without_veracrypt(self):
        dialog = self.blind()
        self.assertFalse(dialog.start_button.isEnabled())

    def test_a_named_folder_is_accepted_and_remembered(self):
        dialog = self.blind()
        self.chosen = str(self.veracrypt_dir)
        dialog._choose_install()

        self.assertIsNotNone(dialog._install)
        self.assertIn(str(self.veracrypt_dir), dialog.install_label.text())
        self.assertTrue(dialog.start_button.isEnabled())
        self.assertEqual(self.settings.value(PATH_KEY, "", type=str), str(self.veracrypt_dir))

    def test_a_folder_without_binaries_is_refused_with_a_reason(self):
        dialog = self.blind()
        self.chosen = str(self.folder / "пусто")
        (self.folder / "пусто").mkdir()
        dialog._choose_install()

        self.assertIsNone(dialog._install)
        self.assertEqual(len(self.errors), 1)
        self.assertIn("VeraCrypt Format.exe", self.errors[0][1])

    def test_the_remembered_folder_is_used_next_time(self):
        self.settings.setValue(PATH_KEY, str(self.veracrypt_dir))
        dialog = CollectDialog(sizes=TINY, settings=self.settings)
        self.assertIsNotNone(dialog._install)
        self.assertEqual(dialog._install.directory, self.veracrypt_dir)

    def test_cancelling_the_folder_dialog_changes_nothing(self):
        dialog = self.blind()
        self.chosen = ""
        dialog._choose_install()
        self.assertIsNone(dialog._install)
        self.assertEqual(self.errors, [])


class ScopeTests(DialogFixture):
    def test_only_missing_skips_what_is_already_measured(self):
        dialog = self.dialog(covered=(2,))
        dialog.with_self_check.setChecked(False)
        self.assertEqual(
            [step.container_mib for step in dialog.steps()], [1, 4]
        )

    def test_everything_measures_every_size(self):
        dialog = self.dialog(covered=(2,))
        dialog.with_self_check.setChecked(False)
        dialog.everything.setChecked(True)
        self.assertEqual(
            [step.container_mib for step in dialog.steps()], list(TINY)
        )

    def test_the_self_check_adds_two_steps_of_its_own(self):
        dialog = self.dialog()
        self.assertTrue(dialog.with_self_check.isChecked())
        first_two = dialog.steps()[:2]
        self.assertTrue(all(step.self_check for step in first_two))
        self.assertTrue(all(step.container_mib == SELF_CHECK_MIB for step in first_two))

    def test_the_counts_are_written_on_the_buttons(self):
        dialog = self.dialog(covered=(2,))
        self.assertIn("(2)", dialog.only_missing.text())
        self.assertIn("(3)", dialog.everything.text())

    def test_nothing_left_to_measure_disables_the_start(self):
        dialog = self.dialog(sizes=(1,), covered=(1,))
        dialog.with_self_check.setChecked(False)
        self.assertFalse(dialog.start_button.isEnabled())
        self.assertIn("уже закрыты", dialog.scope_summary.text())


class RightsTests(DialogFixture):
    def test_an_elevated_run_hides_the_offer(self):
        dialog = self.dialog()
        dialog.is_admin = lambda: True
        dialog._refresh_rights()
        self.assertFalse(dialog.elevate_button.isVisible())
        self.assertIn("с правами администратора", dialog.rights_label.text())

    def test_without_rights_the_offer_is_there_with_a_reason(self):
        dialog = self.dialog()
        dialog.is_admin = lambda: False
        dialog._refresh_rights()
        self.assertIn("Прав администратора нет", dialog.rights_label.text())
        self.assertIn("подтверждение на каждый контейнер", dialog.rights_label.text())

    def test_a_refused_elevation_is_reported(self):
        dialog = self.dialog()
        dialog.relaunch = lambda data_dir: False
        dialog._elevate()
        self.assertEqual(len(self.errors), 1)

    def test_a_successful_elevation_asks_the_window_to_close(self):
        """Two copies in one data folder would write over each other."""
        dialog = self.dialog()
        dialog.relaunch = lambda data_dir: True
        asked = []
        dialog.relaunchRequested.connect(lambda: asked.append(True))
        dialog._elevate()
        self.assertEqual(asked, [True])


class WorkerTests(unittest.TestCase):
    """Steps run on their own; cancelling takes effect between them."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.workdir = Path(self._dir.name)
        folder = make_install(
            self.workdir / "VeraCrypt", "VeraCrypt Format.exe", "VeraCrypt.exe"
        )
        self.fake = Fake()
        self.collector = Collector(
            veracrypt=VeraCrypt(
                install=install_at(folder),
                run=self.fake.run,
                pause=self.fake.pause,
                volumes=self.fake.volumes(),
            ),
            workdir=self.workdir,
            steps=[Step(mib) for mib in TINY],
        )
        self.started = []
        self.finished = []
        self.reason = None

    def tearDown(self):
        self._dir.cleanup()

    def worker(self):
        worker = CollectWorker(self.collector)
        worker.stepStarted.connect(lambda index, title: self.started.append(index))
        worker.stepFinished.connect(self.finished.append)
        worker.done.connect(lambda reason: setattr(self, "reason", reason))
        return worker

    def test_every_step_runs_in_order(self):
        self.worker().run()
        self.assertEqual(self.started, [0, 1, 2])
        self.assertEqual(len(self.finished), 3)
        self.assertEqual(self.reason, "")

    def test_stopping_before_the_first_step_runs_nothing(self):
        worker = self.worker()
        worker.stop()
        worker.run()
        self.assertEqual(self.finished, [])
        self.assertIn("Остановлено", self.reason)

    def test_a_fatal_step_ends_the_run(self):
        self.collector.steps = [Step(1, self_check=True), Step(2)]
        self.fake.broken.add("create")
        self.worker().run()
        self.assertEqual(len(self.finished), 1)
        self.assertTrue(self.reason)

    def test_orphans_are_reported_before_the_run(self):
        (self.workdir / "containerhelper-calibration-99.hc").write_bytes(b"")
        notes = []
        worker = self.worker()
        worker.note.connect(notes.append)
        worker.run()
        self.assertTrue(any("прерванного сбора" in note for note in notes))


class RunTests(DialogFixture):
    """A full pass through a real thread: measurements reach the outside."""

    def running_dialog(self):
        dialog = self.dialog()
        dialog.with_self_check.setChecked(False)
        fake = Fake()
        dialog.make_veracrypt = lambda install: VeraCrypt(
            install=install,
            run=fake.run,
            pause=fake.pause,
            volumes=fake.volumes(),
        )
        return dialog

    def drain(self, dialog, seconds=10.0):
        deadline = time.monotonic() + seconds
        while dialog.running() and time.monotonic() < deadline:
            _app.processEvents()
        _app.processEvents()

    def test_a_whole_run_hands_every_measurement_outwards(self):
        dialog = self.running_dialog()
        measured = []
        dialog.pointMeasured.connect(measured.append)

        dialog._start()
        self.drain(dialog)

        self.assertEqual([record.container_mib for record in measured], list(TINY))
        self.assertTrue(all(record.filesystem == "NTFS" for record in measured))
        # The bar counts bytes, not steps: there is no step count left to
        # compare its value with, but it is bound to reach the end.
        self.assertEqual(dialog.progress.value(), dialog.progress.maximum())
        self.assertIn("Готово", dialog.log.toPlainText())

    def test_a_second_run_starts_the_bar_from_zero(self):
        """The step number of the last run must not carry over.

        The clock ticks before the first step reports, and an old index would
        put the bar near the end of the new run and keep it there.
        """
        dialog = self.running_dialog()
        dialog._start()
        self.drain(dialog)
        self.assertGreater(dialog._index, 0)
        dialog._start()
        self.assertEqual(dialog._index, 0)
        dialog._tick()
        self.assertLess(dialog.progress.value(), dialog.progress.maximum())
        self.drain(dialog)

    def test_a_run_locks_its_scope_and_cannot_start_twice(self):
        """A scope click mid-run enabled Start, and a second run began.

        The run is not drained before the checks: its end comes through the
        event queue, so until then the dialog is running.
        """
        dialog = self.running_dialog()
        dialog._start()
        thread = dialog._thread
        maximum = dialog.progress.maximum()

        self.assertFalse(dialog.scope_group.isEnabled())
        self.assertFalse(dialog.workdir_button.isEnabled())
        dialog.want_ntfs.setChecked(False)
        self.assertFalse(dialog.start_button.isEnabled())
        self.assertEqual(dialog.progress.maximum(), maximum)
        dialog._start()
        self.assertIs(dialog._thread, thread)

        dialog.want_ntfs.setChecked(True)
        self.drain(dialog)
        self.assertTrue(dialog.scope_group.isEnabled())
        self.assertTrue(dialog.workdir_button.isEnabled())

    def test_start_stays_off_after_a_run_with_nothing_left_to_plan(self):
        dialog = self.running_dialog()
        dialog._start()
        dialog._scope_steps = ()
        self.drain(dialog)
        self.assertFalse(dialog.start_button.isEnabled())

    def test_the_note_says_where_the_numbers_came_from(self):
        dialog = self.running_dialog()
        measured = []
        dialog.pointMeasured.connect(measured.append)

        dialog._start()
        self.drain(dialog)

        self.assertIn("Автоматический сбор", measured[0].shown_note)
        self.assertEqual(measured[0].note, "")

    def test_buttons_come_back_after_the_run(self):
        dialog = self.running_dialog()
        dialog._start()
        self.drain(dialog)
        self.assertTrue(dialog.start_button.isEnabled())
        self.assertFalse(dialog.stop_button.isEnabled())

    def test_an_unwritable_folder_stops_before_anything_is_created(self):
        dialog = self.running_dialog()
        dialog._workdir = Path("Z:/нет такого пути/и не будет")
        dialog._start()
        self.assertFalse(dialog.running())
        self.assertEqual(len(self.errors), 1)


class TabTests(unittest.TestCase):
    """The button on the Calibration tab carries the request to the window."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.window = MainWindow(data_dir=Path(self._dir.name))

    def tearDown(self):
        self.window.close()
        self._dir.cleanup()

    def test_the_tab_offers_automatic_collection(self):
        button = self.window.calibration_tab.collect_button
        self.assertIn("автоматически", button.text())

    def test_pressing_it_reaches_the_window(self):
        # The regular receiver is disconnected: it raises a modal window, and
        # the test has nothing to close it with.
        self.window.calibration_tab.collectRequested.disconnect()
        asked = []
        self.window.calibration_tab.collectRequested.connect(lambda: asked.append(True))
        self.window.calibration_tab.collect_button.click()
        self.assertEqual(asked, [True])

    def test_an_unreadable_store_does_not_start_a_collection(self):
        """Its measurements would be refused at every save and then lost."""
        errors = []
        self.window.records_tab.report_error = lambda *args: errors.append(args)
        self.window.records_tab.store = Store(
            path=Path(self._dir.name) / "Records.json", unreadable="damaged"
        )
        built = []
        self.window.build_collect_dialog = lambda: built.append(True)
        self.window._collect_points()
        self.assertEqual(built, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("damaged", errors[0][1])

    def test_the_window_hands_the_dialog_its_store_and_data_folder(self):
        dialog = self.window.build_collect_dialog()
        self.assertEqual(dialog._data_dir, self.window.data_dir)

        record = Record(
            id="Снято",
            container_mib=1024,
            cluster_bytes=4096,
            mounted_bytes=1_073_475_584,
            empty_free_bytes=1_055_596_544,
        )
        dialog.pointMeasured.emit(record)
        self.assertEqual(
            [item.id for item in self.window.records_tab.store.calibration], ["Снято"]
        )

    def test_covered_sizes_come_from_the_measurements_file(self):
        self.window.records_tab.store.calibration = [
            Record(id="Своя", container_mib=1024, mounted_bytes=1, empty_free_bytes=0),
            Record(
                id="Отключённая",
                container_mib=2048,
                mounted_bytes=2,
                empty_free_bytes=1,
                disabled=True,
            ),
        ]
        self.assertEqual(self.window.covered_sizes(), [1024])


class ClockTests(DialogFixture):
    """The clock runs by itself, not only when a step reports on itself.

    Progress comes from the step, and during container creation, formatting
    and mounting there is none at all: the time froze for minutes — exactly
    when it was needed as the only sign that the program was alive.
    """

    def running(self):
        dialog = self.dialog()
        dialog._weights = [1024, 2048]
        dialog._before = [0, 1024, 3072]
        dialog._total_weight = 3072
        dialog.progress.setMaximum(3072)
        dialog._started = time.monotonic() - 60
        dialog._set_phase("создание контейнера")
        dialog._phase_started = time.monotonic() - 30
        return dialog

    def test_the_label_ticks_without_any_progress(self):
        dialog = self.running()
        dialog._show_progress()
        first = dialog.progress_label.text()
        dialog._started -= 5
        dialog._phase_started -= 5
        dialog._show_progress()
        self.assertNotEqual(dialog.progress_label.text(), first)

    def test_the_phase_carries_its_own_clock(self):
        dialog = self.running()
        dialog._show_progress()
        self.assertIn("фаза 0:30", dialog.progress_label.text())
        self.assertIn("прошло 1:00", dialog.progress_label.text())

    def test_a_new_phase_restarts_its_clock(self):
        dialog = self.running()
        dialog._set_phase("монтирование")
        dialog._show_progress()
        self.assertIn("фаза 0:00", dialog.progress_label.text())

    def test_the_detail_does_not_restart_the_phase_clock(self):
        """The bytes within a write change ten times a second."""
        dialog = self.running()
        dialog._set_phase("запись файлов", "файлов 1 из 10")
        started = dialog._phase_started
        dialog._set_phase("запись файлов", "файлов 2 из 10")
        self.assertEqual(dialog._phase_started, started)

    def test_the_timer_runs_only_while_the_run_does(self):
        dialog = self.running()
        self.assertFalse(dialog._clock.isActive())
        dialog._clock.start()
        dialog._on_done("")
        self.assertFalse(dialog._clock.isActive())
        self.assertEqual(dialog.progress_label.text(), "")



class ProgressBarTests(DialogFixture):
    """The bar moves inside a step, not only when a step ends.

    Creating, mounting and unmounting report nothing, and with a zero share
    there the bar stood still through every empty volume and then jumped.
    """

    def running(self):
        dialog = self.dialog()
        dialog._phases = [
            {PHASE_CREATE: 100 * MIB, PHASE_MOUNT: 100 * MIB, PHASE_CLEANUP: 100 * MIB},
            {
                PHASE_CREATE: 100 * MIB,
                PHASE_MOUNT: 100 * MIB,
                PHASE_WRITE: 400 * MIB,
                PHASE_CLEANUP: 100 * MIB,
            },
        ]
        dialog._weights = [300 * MIB, 700 * MIB]
        dialog._before = [0, 300 * MIB, 1000 * MIB]
        dialog._total_weight = 1000 * MIB
        dialog.progress.setMaximum(1000)
        dialog._rate = 100.0 * MIB
        dialog._started = time.monotonic() - 60
        dialog._on_step_started(0, "")
        return dialog

    def enter(self, dialog, phase, seconds_ago=0.0):
        dialog._set_phase(phase)
        dialog._phase_started = time.monotonic() - seconds_ago
        dialog._advance()

    def test_a_silent_phase_moves_the_bar_by_time(self):
        dialog = self.running()
        self.enter(dialog, PHASE_CREATE)
        start = dialog.progress.value()
        self.enter(dialog, PHASE_CREATE, seconds_ago=1.0)
        self.assertGreater(dialog.progress.value(), start)
        # One second of an expected one: nearly two thirds of 100 MiB.
        self.assertEqual(dialog.progress.value(), 63)

    def test_a_long_phase_does_not_run_into_the_next(self):
        dialog = self.running()
        self.enter(dialog, PHASE_MOUNT, seconds_ago=600.0)
        self.assertLess(dialog._done, 200 * MIB)

    def test_a_later_phase_counts_the_earlier_ones_whole(self):
        """A failed step jumps to cleanup: what it skipped is not waited for."""
        dialog = self.running()
        self.enter(dialog, PHASE_CLEANUP)
        self.assertEqual(dialog.progress.value(), 200)

    def test_the_bar_does_not_roll_back(self):
        """A pace measured slower must not pull the guessed part back."""
        dialog = self.running()
        self.enter(dialog, PHASE_CREATE, seconds_ago=2.0)
        reached = dialog.progress.value()
        dialog._rate = 10.0 * MIB
        dialog._advance()
        self.assertEqual(dialog.progress.value(), reached)

    def test_the_write_goes_by_what_the_step_reports(self):
        dialog = self.running()
        dialog._on_step_started(1, "")
        dialog._on_step_progress(
            1, Progress(PHASE_WRITE, bytes_done=1, bytes_total=2)
        )
        self.assertEqual(dialog.progress.value(), 300 + 200 + 200)

    def test_the_time_left_comes_from_the_pace(self):
        dialog = self.running()
        dialog._done = 500 * MIB
        dialog._show_progress()
        # 500 MiB left at 100 MiB a second.
        self.assertIn("осталось примерно 0:05", dialog.progress_label.text())

    def test_a_skipped_step_does_not_speed_up_the_pace(self):
        """A skipped step fills the bar without taking a second."""
        dialog = self.running()
        dialog._on_step_finished(
            StepResultStub(skipped=True, error="нет места")
        )
        self.assertEqual(dialog._skipped_weight, 300 * MIB)
        dialog._started = time.monotonic() - 10
        dialog._measure_rate(800 * MIB)
        # 500 MiB worked in ten seconds; counting the skip, it would be 80.
        self.assertAlmostEqual(dialog._rate / MIB, 50.0, places=1)

    def test_a_failed_step_does_not_speed_up_the_pace(self):
        """A jump to cleanup skips work the bar counts but nobody did."""
        dialog = self.running()
        dialog._on_step_started(1, "")
        dialog._on_step_progress(1, Progress(PHASE_CREATE))
        dialog._on_step_progress(1, Progress(PHASE_MOUNT))
        dialog._on_step_progress(1, Progress(PHASE_CLEANUP))
        self.assertEqual(dialog._skipped_weight, 400 * MIB)
        dialog._on_step_finished(StepResultStub(error="не размонтировался"))
        self.assertEqual(dialog._skipped_weight, 400 * MIB)

    def test_a_whole_step_skips_nothing(self):
        dialog = self.running()
        for phase in (PHASE_CREATE, PHASE_MOUNT, PHASE_CLEANUP):
            dialog._on_step_progress(0, Progress(phase))
        dialog._on_step_finished(StepResultStub())
        self.assertEqual(dialog._skipped_weight, 0)


class StepResultStub:
    def __init__(self, skipped=False, error="", measurement=None):
        self.skipped = skipped
        self.error = error
        self.measurement = measurement


if __name__ == "__main__":
    unittest.main()
