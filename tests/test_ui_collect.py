"""The automatic collection dialog: finding VeraCrypt, the plan, the run."""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

_settings_dir = tempfile.mkdtemp(prefix="containerhelper-settings-")
QSettings.setDefaultFormat(QSettings.IniFormat)
QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, _settings_dir)

from containerhelper import jobs, system  # noqa: E402
from containerhelper.collect import (  # noqa: E402
    PHASE_CLEANUP,
    PHASE_CREATE,
    PHASE_MOUNT,
    PHASE_WRITE,
    SELF_CHECK_MIB,
    Progress,
)
from containerhelper.jobs import DONE_NAME, EVENTS_NAME, JobFiles, Runner  # noqa: E402
from containerhelper.model import MIB  # noqa: E402
from containerhelper.collect import Step  # noqa: E402
from containerhelper.paths import records_path  # noqa: E402
from containerhelper.records import Record, Store  # noqa: E402
from containerhelper.veracrypt import SIGNER, VeraCrypt, container_name  # noqa: E402
from containerhelper.ui.app import MainWindow  # noqa: E402
from containerhelper.ui.collect_dialog import (  # noqa: E402
    CLOSE_BACKGROUND,
    CLOSE_STOP,
    PATH_KEY,
    CollectDialog,
)

from tests.test_jobs import sample_plan
from tests.test_veracrypt import Fake, make_install

#: Tiny sizes: the dialog does not care what they are, and the files created
#: are real — gigabyte ones have no business here.
TINY = (1, 2, 4)


class InProcessWorker:
    """`launch_worker` with the worker in a thread of the suite.

    What the real launch does up to the process — the job's folder and its
    plan — is done for real; then the worker's own `Runner` runs the plan on
    a substituted VeraCrypt, holding the lock as the process would. `gate`,
    when given, keeps the worker from its first step until it is set.
    """

    def __init__(self, fake, started=True):
        self.fake = fake
        self.started = started
        self.plans = []
        self.admin = []
        self.threads = []
        self.gate: threading.Event | None = None
        #: The host's free space as the worker sees it.
        self.free = lambda: 1 << 50

    def veracrypt(self, install):
        return VeraCrypt(
            install=install,
            run=self.fake.run,
            pause=self.fake.pause,
            volumes=self.fake.volumes(),
        )

    def __call__(self, plan, window_is_admin):
        jobs.worker_arguments(plan)
        self.plans.append(plan)
        self.admin.append(window_is_admin)
        if not self.started:
            return False
        files = JobFiles(plan.directory)
        held = threading.Event()

        def work():
            handle = files.hold()
            held.set()
            try:
                if self.gate is not None:
                    self.gate.wait(10)
                Runner(
                    plan, files, make_veracrypt=self.veracrypt, free_bytes=self.free
                ).run()
            finally:
                system.release_file(handle)

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        self.threads.append(thread)
        held.wait(5)
        return True

    def join(self):
        for thread in self.threads:
            thread.join(10)


def drain(dialog, seconds=10.0):
    """Read the job until the run ends, as the timer would."""
    deadline = time.monotonic() + seconds
    while dialog.running() and time.monotonic() < deadline:
        _app.processEvents()
        dialog._tick()
        time.sleep(0.005)
    _app.processEvents()


class DialogFixture(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        # A cleanup, not tearDown: tearDown runs before the cleanups a test
        # adds, and a worker still holding its lock must be let go first.
        self.addCleanup(self._dir.cleanup)
        self.folder = Path(self._dir.name)
        self.veracrypt_dir = make_install(
            self.folder / "VeraCrypt", "VeraCrypt Format.exe", "VeraCrypt.exe"
        )
        self.settings = QSettings(
            str(self.folder / "settings.ini"), QSettings.IniFormat
        )
        self.errors = []
        self.chosen = ""

    def dialog(self, sizes=TINY, covered=()):
        """A dialog that already knows VeraCrypt, as after the first choice."""
        self.settings.setValue(PATH_KEY, str(self.veracrypt_dir))
        dialog = CollectDialog(
            sizes=sizes,
            covered=covered,
            settings=self.settings,
            data_dir=self.folder / "data",
        )
        dialog.report_error = lambda title, text: self.errors.append((title, text))
        dialog.confirm = lambda *_: True
        dialog.ask_directory = lambda *_: self.chosen
        dialog.is_admin = lambda: True
        dialog.file_signer = lambda path: SIGNER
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
    def test_an_elevated_window_says_no_prompt_will_come(self):
        dialog = self.dialog()
        dialog.is_admin = lambda: True
        dialog._refresh_rights()
        self.assertIn("без запроса UAC", dialog.rights_label.text())

    def test_without_rights_one_prompt_is_promised(self):
        dialog = self.dialog()
        dialog.is_admin = lambda: False
        dialog._refresh_rights()
        self.assertIn("один раз", dialog.rights_label.text())

    def test_there_is_no_restart_any_more(self):
        """The window stays without rights; only the worker gets them."""
        dialog = self.dialog()
        self.assertFalse(hasattr(dialog, "elevate_button"))


class NetworkDriveTests(DialogFixture):
    """A mapped drive is not seen by the worker UAC starts: refused first."""

    def setUp(self):
        super().setUp()
        self.worker = InProcessWorker(Fake())
        self.addCleanup(self.worker.join)

    def launched(self, remote, admin=False):
        """Start with `remote` the one folder on a network drive."""
        dialog = self.dialog()
        dialog.with_self_check.setChecked(False)
        dialog.launch_worker = self.worker
        dialog.is_admin = lambda: admin
        dialog.network_drive = lambda path: "Z:" if path == Path(remote) else None
        dialog._start()
        drain(dialog)
        return len(self.worker.plans)

    def test_a_working_folder_on_a_network_drive_is_refused(self):
        self.assertEqual(self.launched(self.folder), 0)
        self.assertIn("Рабочая папка", self.errors[-1][1])
        self.assertIn("Z:", self.errors[-1][1])

    def test_a_data_folder_on_a_network_drive_is_refused(self):
        self.assertEqual(self.launched(self.folder / "data"), 0)
        self.assertIn("Папка данных", self.errors[-1][1])

    def test_a_window_with_rights_shares_its_drives_with_the_worker(self):
        self.assertEqual(self.launched(self.folder, admin=True), 1)
        self.assertEqual(self.errors, [])


class RunTests(DialogFixture):
    """A full pass through the worker: measurements reach the outside."""

    def running_dialog(self, **kwargs):
        dialog = self.dialog(**kwargs)
        dialog.with_self_check.setChecked(False)
        self.worker = InProcessWorker(Fake())
        dialog.launch_worker = self.worker
        self.addCleanup(self.worker.join)
        return dialog

    def drain(self, dialog, seconds=10.0):
        drain(dialog, seconds)

    def job(self, dialog):
        return JobFiles(self.worker.plans[-1].directory)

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

    def test_the_plan_carries_what_the_window_knows(self):
        dialog = self.running_dialog()
        dialog._start()
        self.drain(dialog)
        plan = self.worker.plans[0]
        self.assertEqual([step.container_mib for step in plan.steps], list(TINY))
        self.assertEqual(plan.data_dir, (self.folder / "data").resolve())
        self.assertEqual(plan.workdir, self.folder.resolve())
        self.assertEqual(plan.veracrypt_dir, self.veracrypt_dir.resolve())
        self.assertEqual(plan.language, "ru")
        self.assertTrue(
            plan.directory.is_relative_to((self.folder / "data" / "jobs").resolve()))

    def test_the_rights_of_the_window_choose_the_launch(self):
        """With rights already, no UAC prompt: the worker is a plain child."""
        dialog = self.running_dialog()
        dialog.is_admin = lambda: False
        dialog._start()
        self.drain(dialog)
        dialog.is_admin = lambda: True
        dialog._start()
        self.drain(dialog)
        self.assertEqual(self.worker.admin, [False, True])

    def test_the_events_are_marked_carried_once_saved(self):
        dialog = self.running_dialog()
        dialog._start()
        self.drain(dialog)
        job = self.job(dialog)
        self.assertFalse((job.directory / EVENTS_NAME).exists())
        self.assertTrue((job.directory / DONE_NAME).exists())

    def test_a_declined_prompt_leaves_nothing_behind(self):
        dialog = self.running_dialog()
        self.worker.started = False
        dialog._start()
        self.assertFalse(dialog.running())
        self.assertEqual(len(self.errors), 1)
        self.assertIn("не запустила", self.errors[0][1])
        self.assertFalse(self.worker.plans[0].directory.exists())
        self.assertTrue(dialog.start_button.isEnabled())

    def test_stop_asks_the_worker_with_a_file(self):
        dialog = self.running_dialog()
        self.worker.gate = threading.Event()
        dialog._start()
        dialog.stop()
        self.assertTrue(self.job(dialog).cancel_requested())
        self.assertFalse(dialog.stop_button.isEnabled())
        self.worker.gate.set()
        self.drain(dialog)
        self.assertIn("Остановлено", dialog.log.toPlainText())
        self.assertEqual(self.worker.fake.commands, [])

    def test_a_worker_gone_without_an_end_ends_the_run(self):
        """A crash, a kill: the lock lets go, and no `done` ever comes."""
        dialog = self.running_dialog()
        dialog.launch_worker = lambda plan, admin: jobs.worker_arguments(plan) and True
        dialog._start()
        job = JobFiles(dialog._plan.directory)
        job.append({"event": "start", "steps": 3})
        self.drain(dialog)
        self.assertFalse(dialog.running())
        self.assertIn("не дойдя до конца", dialog.log.toPlainText())

    def test_a_worker_not_started_yet_is_waited_for(self):
        """No lock and no events: still starting, until START_GRACE runs out."""
        dialog = self.running_dialog()
        dialog.launch_worker = lambda plan, admin: jobs.worker_arguments(plan) and True
        dialog._start()
        dialog._tick()
        self.assertTrue(dialog.running())
        dialog._launched -= jobs.START_GRACE + 1
        dialog._tick()
        self.assertFalse(dialog.running())

    def test_a_damaged_result_is_skipped_not_trusted(self):
        dialog = self.running_dialog()
        dialog.launch_worker = lambda plan, admin: jobs.worker_arguments(plan) and True
        measured = []
        dialog.pointMeasured.connect(measured.append)
        dialog._start()
        job = JobFiles(dialog._plan.directory)
        job.append({"event": "step", "index": 0})
        job.append({"event": "result", "index": 0, "measurement": {"mounted_bytes": 1.5}})
        job.append({"event": "step", "index": 99})
        job.append({"event": "done", "reason": ""})
        self.drain(dialog)
        self.assertEqual(measured, [])
        self.assertFalse(dialog.running())

    def test_a_second_run_starts_the_bar_from_zero(self):
        """The step number of the last run must not carry over.

        The clock ticks before the first step reports, and an old index would
        put the bar near the end of the new run and keep it there.
        """
        dialog = self.running_dialog()
        dialog._start()
        self.drain(dialog)
        self.assertGreater(dialog._index, 0)
        self.worker.gate = threading.Event()
        dialog._start()
        self.assertEqual(dialog._index, 0)
        dialog._advance()
        self.assertLess(dialog.progress.value(), dialog.progress.maximum())
        self.worker.gate.set()
        self.drain(dialog)

    def test_a_run_locks_its_scope_and_cannot_start_twice(self):
        """A scope click mid-run enabled Start, and a second run began."""
        dialog = self.running_dialog()
        self.worker.gate = threading.Event()
        dialog._start()
        job = dialog._job
        maximum = dialog.progress.maximum()

        self.assertFalse(dialog.scope_group.isEnabled())
        self.assertFalse(dialog.workdir_button.isEnabled())
        dialog.want_ntfs.setChecked(False)
        self.assertFalse(dialog.start_button.isEnabled())
        self.assertEqual(dialog.progress.maximum(), maximum)
        dialog._start()
        self.assertIs(dialog._job, job)
        self.assertEqual(len(self.worker.plans), 1)

        dialog.want_ntfs.setChecked(True)
        self.worker.gate.set()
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
        self.assertEqual(self.worker.plans, [])


class SignatureTests(DialogFixture):
    """VeraCrypt's files run with rights: a stranger's signature is told."""

    def setUp(self):
        super().setUp()
        self.asked = []
        self.worker = InProcessWorker(Fake())
        self.addCleanup(self.worker.join)

    def signed_by(self, name, agree):
        dialog = self.dialog()
        dialog.with_self_check.setChecked(False)
        dialog.launch_worker = self.worker
        dialog.file_signer = lambda path: name
        dialog.confirm = lambda title, text: self.asked.append(text) or agree
        return dialog

    def test_idrix_files_ask_nothing_more(self):
        dialog = self.signed_by(SIGNER, agree=True)
        dialog._start()
        drain(dialog)
        self.assertEqual(len(self.asked), 1)  # only the start itself
        self.assertEqual(len(self.worker.plans), 1)

    def test_an_unsigned_file_is_named_and_may_be_refused(self):
        dialog = self.signed_by("", agree=False)
        dialog._start()
        self.assertEqual(len(self.asked), 1)
        self.assertIn("VeraCrypt Format.exe", self.asked[0])
        self.assertIn("нет действительной подписи", self.asked[0])
        self.assertEqual(self.worker.plans, [])

    def test_a_stranger_signature_is_named_and_may_be_accepted(self):
        dialog = self.signed_by("Someone Else", agree=True)
        dialog._start()
        drain(dialog)
        self.assertIn("Someone Else", self.asked[0])
        self.assertEqual(len(self.worker.plans), 1)

    def test_where_nothing_can_be_checked_nothing_is_asked(self):
        dialog = self.signed_by(None, agree=True)
        dialog._start()
        drain(dialog)
        self.assertEqual(len(self.asked), 1)


class CloseTests(DialogFixture):
    """Closing mid-collection asks: stop, leave in the background, or stay."""

    def running_dialog(self, choice):
        dialog = self.dialog()
        dialog.with_self_check.setChecked(False)
        self.worker = InProcessWorker(Fake())
        self.worker.gate = threading.Event()
        self.addCleanup(self.worker.join)
        self.addCleanup(self.worker.gate.set)
        dialog.launch_worker = self.worker
        dialog.ask_close = lambda: choice
        dialog.show()
        dialog._start()
        return dialog

    def test_staying_changes_nothing(self):
        dialog = self.running_dialog(None)
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        self.assertTrue(dialog.running())
        self.assertFalse(JobFiles(self.worker.plans[0].directory).cancel_requested())

    def test_stopping_closes_once_the_worker_ends(self):
        dialog = self.running_dialog(CLOSE_STOP)
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.close_button.isEnabled())
        self.assertTrue(JobFiles(self.worker.plans[0].directory).cancel_requested())
        self.worker.gate.set()
        drain(dialog)
        self.assertFalse(dialog.isVisible())

    def test_after_stop_the_background_is_still_offered(self):
        dialog = self.running_dialog(CLOSE_STOP)
        dialog.reject()
        dialog.ask_close = lambda: CLOSE_BACKGROUND
        dialog.reject()
        self.assertFalse(dialog.isVisible())

    def test_a_stop_that_could_not_be_written_does_not_lock_the_window(self):
        dialog = self.running_dialog(CLOSE_STOP)
        JobFiles(self.worker.plans[0].directory).cancel.mkdir()
        dialog.reject()
        self.assertEqual(len(self.errors), 1)
        self.assertFalse(dialog._closing)
        self.assertTrue(dialog.close_button.isEnabled())

    def test_a_job_left_running_blocks_a_second_start(self):
        """Two workers would sweep each other's containers as orphans."""
        dialog = self.running_dialog(CLOSE_BACKGROUND)
        dialog.reject()
        second = self.dialog()
        second.launch_worker = self.worker
        second.with_self_check.setChecked(False)
        second._start()
        self.assertFalse(second.running())
        self.assertEqual(len(self.worker.plans), 1)
        self.assertIn("ещё идёт", self.errors[-1][1])

    def test_the_background_closes_now_and_the_worker_goes_on(self):
        dialog = self.running_dialog(CLOSE_BACKGROUND)
        measured = []
        dialog.pointMeasured.connect(measured.append)
        dialog.reject()
        self.assertFalse(dialog.isVisible())
        self.assertFalse(dialog.running())
        self.worker.gate.set()
        self.worker.join()
        job = JobFiles(self.worker.plans[0].directory)
        # Nobody took the measurements: they wait in the events for the
        # window's next start.
        self.assertEqual(measured, [])
        self.assertFalse(job.cancel_requested())
        events = [event["event"] for event in job.read_events()]
        self.assertEqual(events[-1], "done")
        self.assertEqual(events.count("result"), len(TINY))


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


def run_job(plan, fake):
    """What a worker leaves behind: the plan in the folder and every event,
    written by the worker's own Runner on a substituted VeraCrypt."""
    jobs.worker_arguments(plan)
    files = JobFiles(plan.directory)

    def veracrypt(install):
        return VeraCrypt(
            install=install, run=fake.run, pause=fake.pause, volumes=fake.volumes()
        )

    Runner(plan, files, make_veracrypt=veracrypt, free_bytes=lambda: 1 << 50).run()
    return files


class AttachTests(DialogFixture):
    """The dialog follows a job that runs without it."""

    def held_job(self, dialog, run=True):
        """A job whose worker lives, as a test holding its lock stands for."""
        plan = dialog._make_plan(dialog.steps(), dialog.current_models()[0])
        files = run_job(plan, Fake()) if run else JobFiles(plan.directory)
        if not run:
            jobs.worker_arguments(plan)
        handle = files.hold()
        self.addCleanup(system.release_file, handle)
        return files

    def test_the_past_of_the_job_is_read_back(self):
        dialog = self.dialog()
        dialog.with_self_check.setChecked(False)
        files = self.held_job(dialog)
        measured = []
        dialog.pointMeasured.connect(measured.append)

        self.assertTrue(dialog.attach(files.directory))

        # The job had ended already: its `done` is in the first reading.
        self.assertFalse(dialog.running())
        self.assertEqual([record.container_mib for record in measured], list(TINY))
        version = files.read_plan().veracrypt_version
        self.assertTrue(all(record.veracrypt == version for record in measured))
        log = dialog.log.toPlainText()
        self.assertIn("запущенным раньше", log)
        # How long a step read back took is not known, and not made up.
        self.assertNotIn("заняло", log)
        self.assertTrue(files.done.exists())
        # Steps read back were worked, not skipped: the pace counts them.
        self.assertEqual(dialog._skipped_weight, 0)

    def test_measurements_in_the_store_already_are_not_put_again(self):
        """The person may have disabled one since: putting it again would
        enable it behind their back."""
        dialog = self.dialog()
        dialog.with_self_check.setChecked(False)
        files = self.held_job(dialog)
        files.mark_carried(3)
        measured = []
        dialog.pointMeasured.connect(measured.append)
        dialog.attach(files.directory)
        self.assertEqual([record.container_mib for record in measured], [2, 4])

    def test_a_running_job_is_followed_to_its_end(self):
        dialog = self.dialog()
        dialog.with_self_check.setChecked(False)
        worker = InProcessWorker(Fake())
        worker.gate = threading.Event()
        self.addCleanup(worker.join)
        self.addCleanup(worker.gate.set)
        dialog.launch_worker = worker
        dialog.ask_close = lambda: CLOSE_BACKGROUND
        dialog._start()
        dialog.reject()

        second = self.dialog()
        measured = []
        second.pointMeasured.connect(measured.append)
        self.assertTrue(second.attach(worker.plans[0].directory))
        self.assertTrue(second.running())
        self.assertFalse(second.start_button.isEnabled())
        self.assertTrue(second.stop_button.isEnabled())
        worker.gate.set()
        drain(second)
        self.assertEqual([record.container_mib for record in measured], list(TINY))
        self.assertIn("заняло", second.log.toPlainText())
        # Each measurement put is counted, for whoever follows the job next.
        job = JobFiles(worker.plans[0].directory)
        # Up to the last result: the `done` after it measures nothing.
        events = job.done.read_text(encoding="utf-8").splitlines()
        self.assertEqual(job.carried_count(), len(events) - 1)

    def test_a_job_without_a_plan_is_not_followed(self):
        dialog = self.dialog()
        directory = self.folder / "data" / "jobs" / "20261208-120000-abcd1234"
        directory.mkdir(parents=True)
        self.assertFalse(dialog.attach(directory))
        self.assertFalse(dialog.running())


class ResumeTests(unittest.TestCase):
    """A window's start takes up what collections did without it."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name).resolve()
        make_install(self.root / "VeraCrypt", "VeraCrypt Format.exe", "VeraCrypt.exe")
        (self.root / "work").mkdir()
        self.window = MainWindow(data_dir=self.root / "data")
        self.addCleanup(self.window.close)
        self.told = []
        self.window.inform = lambda title, text: self.told.append(text)
        self.shown = []
        self.window.show_collect_dialog = self.show
        self.errors = []
        self.window.records_tab.report_error = lambda *args: self.errors.append(args)

    def show(self, dialog):
        # A dialog still following its job at the window's close asks what
        # to do with it; the test's close leaves the job be.
        dialog.ask_close = lambda: CLOSE_BACKGROUND
        self.shown.append(dialog)

    def plan(self, job_id="20261208-120000-abcd1234"):
        return sample_plan(
            self.root, steps=tuple(Step(mib) for mib in TINY), job_id=job_id
        )

    def test_a_dead_job_is_carried_into_the_store(self):
        files = run_job(self.plan(), Fake())
        orphan = self.root / "work" / container_name(1024)
        orphan.write_bytes(b"")

        self.window.resume_jobs()

        calibration = self.window.records_tab.store.calibration
        self.assertEqual(sorted(item.container_mib for item in calibration), list(TINY))
        self.assertTrue(Store.load(records_path(self.root / "data")).calibration)
        self.assertFalse(files.directory.exists())
        self.assertFalse(orphan.exists())
        self.assertEqual(len(self.told), 1)
        self.assertIn("3", self.told[0])
        self.assertEqual(self.shown, [])

    def test_an_unreadable_store_leaves_the_events_for_later(self):
        files = run_job(self.plan(), Fake())
        self.window.records_tab.store = Store(
            path=self.root / "data" / "Records.json", unreadable="damaged"
        )
        self.window.resume_jobs()
        self.assertTrue(files.events.exists())
        self.assertEqual(self.told, [])

    def test_a_live_job_opens_the_dialog_following_it(self):
        plan = self.plan()
        jobs.worker_arguments(plan)
        files = JobFiles(plan.directory)
        handle = files.hold()
        self.addCleanup(system.release_file, handle)
        # A dead job beside it is carried, but its working folder is shared
        # with the live one: no container there is an orphan.
        run_job(self.plan("20261208-110000-00000000"), Fake())
        container = self.root / "work" / container_name(1024)
        container.write_bytes(b"")

        self.window.resume_jobs()

        self.assertEqual(len(self.shown), 1)
        self.assertTrue(self.shown[0].running())
        self.assertEqual(self.shown[0]._job.directory, files.directory)
        self.assertTrue(container.exists())
        self.assertEqual(len(self.told), 1)

    def test_a_live_job_without_a_plan_is_refused_as_before(self):
        files = JobFiles(jobs.jobs_dir(self.root / "data") / "20261208-120000-abcd1234")
        handle = files.hold()
        self.addCleanup(system.release_file, handle)
        self.window._collect_points()
        self.assertEqual(self.shown, [])
        self.assertIn("ещё идёт", self.errors[-1][1])

    def test_a_refused_save_keeps_the_events_and_says_it_once(self):
        first = run_job(self.plan(), Fake())
        second = run_job(self.plan("20261208-110000-00000000"), Fake())
        self.window.records_tab.store_calibration_points = lambda records: (
            self.errors.append(records) and False
        )
        self.window.resume_jobs()
        self.assertEqual(len(self.errors), 1)
        self.assertTrue(first.events.exists())
        self.assertTrue(second.events.exists())
        self.assertEqual(self.told, [])

    def test_a_job_that_measured_nothing_goes_without_a_word(self):
        fake = Fake()
        fake.broken.add("create")
        files = run_job(self.plan(), fake)
        self.window.resume_jobs()
        self.assertFalse(files.directory.exists())
        self.assertEqual(self.told, [])

    def test_a_container_left_mounted_keeps_its_job_for_the_next_start(self):
        """The plan is the only record of the folder it lies in."""
        files = run_job(self.plan(), Fake())
        orphan = self.root / "work" / container_name(1024)
        orphan.write_bytes(b"")
        with mock.patch.object(jobs, "remove_container", return_value=False):
            self.window.resume_jobs()
        self.assertTrue(files.done.exists())
        self.assertTrue(orphan.exists())
        self.assertEqual(len(self.told), 1)

        self.window.resume_jobs()
        self.assertFalse(files.directory.exists())
        self.assertFalse(orphan.exists())
        self.assertEqual(len(self.told), 1)

    def test_a_point_disabled_since_stays_disabled(self):
        files = run_job(self.plan(), Fake())
        # A window followed the job up to its end and put every measurement,
        # but died before marking the events as carried.
        records = [
            measurement.as_record("1.26.24")
            for measurement in jobs.measurements_of(files, files.read_plan())
        ]
        tab = self.window.records_tab
        tab.store_calibration_points(records)
        files.mark_carried(len(files.read_events()))
        tab.store.calibration[0].disabled = True

        self.window.resume_jobs()

        self.assertTrue(tab.store.calibration[0].disabled)
        self.assertEqual(self.told, [])
        self.assertFalse(files.directory.exists())

    def test_nothing_to_resume_says_nothing(self):
        self.window.resume_jobs()
        self.assertEqual((self.told, self.shown, self.errors), ([], [], []))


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
