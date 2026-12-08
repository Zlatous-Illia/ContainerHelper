"""The collection worker: its plan, its files and its run, in one process.

The worker is the same program started with `--worker collect`; here it runs
inside the suite on the substituted VeraCrypt of `test_veracrypt`, and what
it leaves in the job's folder is read back as the window will read it.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from containerhelper import jobs, journal
from containerhelper.collect import (
    PHASE_WRITE,
    SELF_CHECK_MIB,
    Measurement,
    Progress,
    Step,
    StepResult,
)
from containerhelper.fileset import fileset_by_key
from containerhelper.i18n import Message, message, message_n, set_language, text_of
from containerhelper.jobs import (
    EVENTS_NAME,
    EXIT_BAD_PLAN,
    EXIT_BUSY,
    EXIT_OK,
    PLAN_ARGUMENT,
    PLAN_FILE_ARGUMENT,
    PLAN_HASH_ARGUMENT,
    JobFiles,
    Plan,
    PlanError,
    Runner,
    launch_worker,
    plan_from_arguments,
    progress_from,
    result_event,
    result_from_event,
    worker_arguments,
    worker_main,
)
from containerhelper.model import MIB
from containerhelper.veracrypt import VeraCrypt, VeraCryptError, container_name

from tests.test_veracrypt import Fake, make_install

TINY = (1, 2, 4)


class MessageTests(unittest.TestCase):
    def tearDown(self):
        set_language("ru")

    def test_the_text_is_built_when_shown(self):
        """The worker writes the key; the window may speak another language."""
        said = message("collect.error.stopped")
        self.assertEqual(str(said), "остановлено по требованию")
        set_language("en")
        self.assertEqual(str(said), "stopped on request")

    def test_a_title_inside_a_message_is_translated_too(self):
        said = message(
            "collect.error.file_count",
            found=3,
            fileset=message(fileset_by_key("one").title),
            expected=1,
        )
        set_language("en")
        self.assertIn("One 64 MiB file", str(said))

    def test_plural_forms_follow_the_count(self):
        said = message_n("veracrypt.unmount.failed", 4, letter="Z", code=1)
        self.assertIn("Z:", str(said))
        self.assertNotEqual(str(said), "veracrypt.unmount.failed")

    def test_it_survives_json(self):
        said = message_n(
            "veracrypt.unmount.failed",
            4,
            letter="Z",
            code=1,
            nested=message("collect.error.stopped"),
        )
        again = Message.from_json(json.loads(json.dumps(said.to_json())))
        self.assertEqual(again, said)

    def test_what_is_not_a_message_is_refused(self):
        for data in (
            [],
            {"params": {}},
            {"key": "a.b", "params": []},
            {"key": "a.b", "params": {"x": 1.5}},
            {"key": "a.b", "params": {"x": True}},
            {"key": "a.b", "params": {}, "count": "3"},
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                Message.from_json(data)

    def test_a_parameter_json_cannot_carry_is_refused_at_once(self):
        """Found inside the worker, it would lose the step's result."""
        with self.assertRaises(TypeError):
            message("veracrypt.missing.folder", path=Path("C:/"))
        with self.assertRaises(TypeError):
            message_n("veracrypt.unmount.failed", 4, letter="Z", code=1.5)

    def test_an_exception_says_its_message_or_its_text(self):
        said = message("veracrypt.letters.none")
        self.assertIs(text_of(VeraCryptError(said)), said)
        self.assertEqual(text_of(OSError("disk on fire")), "disk on fire")
        self.assertEqual(str(VeraCryptError(said)), str(said))


def sample_plan(root: Path, steps=None, **changes) -> Plan:
    values = dict(
        job_id="20261208-120000-abcd1234",
        data_dir=root / "data",
        workdir=root / "work",
        veracrypt_dir=root / "VeraCrypt",
        veracrypt_version="1.26.24",
        steps=tuple(steps if steps is not None else (
            Step(SELF_CHECK_MIB, self_check=True),
            Step(SELF_CHECK_MIB, dynamic=False, quick=False, self_check=True),
            Step(2048),
            Step(
                640,
                fileset=fileset_by_key("small-500"),
                predicted_mib=576,
                predicted_safety_mib=4,
            ),
        )),
        ntfs_points=((512 * MIB, 4 * MIB), (2048 * MIB, 12 * MIB)),
        language="en",
    )
    values.update(changes)
    return Plan(**values)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name).resolve()

    def tearDown(self):
        self._dir.cleanup()

    def test_it_survives_its_own_encoding(self):
        plan = sample_plan(self.root)
        self.assertEqual(Plan.decode(plan.encode()), plan)

    def test_the_model_travels_as_its_numbers(self):
        """The worker sizes a step's space by the window's model."""
        plan = Plan.decode(sample_plan(self.root).encode())
        self.assertEqual(plan.ntfs.points, [(512 * MIB, 4 * MIB), (2048 * MIB, 12 * MIB)])

    def test_the_arguments_carry_the_plan(self):
        plan = sample_plan(self.root)
        arguments = worker_arguments(plan)
        self.assertIn(PLAN_ARGUMENT, arguments)
        self.assertEqual(plan_from_arguments(arguments), plan)

    def test_the_plan_is_left_in_the_job_folder(self):
        """A window started after this one died reads the steps from there."""
        plan = sample_plan(self.root)
        worker_arguments(plan)
        self.assertEqual(Plan.decode((plan.directory / jobs.PLAN_NAME).read_bytes()), plan)

    def test_a_long_plan_goes_by_file_and_hash(self):
        plan = sample_plan(self.root)
        with mock.patch.object(jobs, "PLAN_ARGUMENT_LIMIT", 10):
            arguments = worker_arguments(plan)
        self.assertNotIn(PLAN_ARGUMENT, arguments)
        self.assertIn(PLAN_FILE_ARGUMENT, arguments)
        self.assertEqual(plan_from_arguments(arguments), plan)

    def test_a_plan_file_changed_after_the_prompt_is_refused(self):
        """The hash in the arguments is what makes the file safe to read."""
        plan = sample_plan(self.root)
        with mock.patch.object(jobs, "PLAN_ARGUMENT_LIMIT", 10):
            arguments = worker_arguments(plan)
        forged = sample_plan(self.root, workdir=self.root / "elsewhere")
        (plan.directory / jobs.PLAN_NAME).write_bytes(forged.encode())
        with self.assertRaises(PlanError):
            plan_from_arguments(arguments)

    def test_no_plan_is_refused(self):
        for argv in (
            [],
            ["--worker", "collect"],
            ["--worker", "other", PLAN_ARGUMENT, "e30="],
            ["--worker", "collect", PLAN_ARGUMENT, "not base64!"],
            ["--worker", "collect", PLAN_FILE_ARGUMENT, "x"],
            ["--worker", "collect", PLAN_FILE_ARGUMENT, str(self.root / "none"),
             PLAN_HASH_ARGUMENT, "00"],
        ):
            with self.subTest(argv=argv), self.assertRaises(PlanError):
                plan_from_arguments(argv)

    def test_a_plan_it_cannot_vouch_for_is_refused(self):
        good = sample_plan(self.root).to_json()

        def changed(**fields):
            data = json.loads(json.dumps(good))
            data.update(fields)
            return data

        def step(item):
            return changed(steps=[item])

        for data in (
            [],
            changed(version=99),
            changed(id="..\\..\\Windows"),
            changed(id=""),
            changed(id="NUL"),
            changed(version=True),
            changed(cluster=0),
            changed(ntfs={"points": [], "base": 0, "rate": float("inf")}),
            step([1024, True, True, False, "", -1, 0]),
            changed(data="relative\\path"),
            changed(language="xx"),
            changed(cluster="4096"),
            changed(cluster=True),
            changed(ntfs={"points": [[1, "2"]], "base": 0, "rate": 0.1}),
            step([1024, True, True, False, "no-such-set", 0, 0]),
            step([1024, 1, True, False, "", 0, 0]),
            step([0, True, True, False, "", 0, 0]),
            step([1024, True, True, False, ""]),
        ):
            with self.subTest(data=data), self.assertRaises(PlanError):
                Plan.from_json(data)

    def test_garbage_bytes_are_refused(self):
        nan = sample_plan(Path("C:/")).encode().replace(b'"rate":', b'"rate":NaN,"x":')
        for raw in (b"\xff\xfe", b"{", b"[" * 100000, nan):
            with self.subTest(raw=raw[:4]), self.assertRaises(PlanError):
                Plan.decode(raw)


class FilesTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.files = JobFiles(Path(self._dir.name) / "job", pause=lambda seconds: None)
        self.files.directory.mkdir()

    def tearDown(self):
        self._dir.cleanup()

    def test_events_are_read_back_in_order(self):
        self.files.append({"event": "start", "steps": 2})
        self.files.append({"event": "step", "index": 0, "path": "C:\\Мои"})
        self.assertEqual(
            self.files.read_events(),
            [{"event": "start", "steps": 2}, {"event": "step", "index": 0, "path": "C:\\Мои"}],
        )

    def test_a_line_being_written_waits_for_the_next_reading(self):
        self.files.append({"event": "start", "steps": 1})
        with open(self.files.events, "a", encoding="utf-8") as stream:
            stream.write('{"event": "st')
        self.assertEqual(self.files.read_events(), [{"event": "start", "steps": 1}])

    def test_a_line_separator_inside_an_event_hides_nothing(self):
        """An OS error may quote a path holding U+2028; `splitlines` would
        break there and lose every later event, `done` included."""
        self.files.append({"event": "result", "error": "C:\\a\u2028b\x85c"})
        self.files.append({"event": "done", "reason": ""})
        events = self.files.read_events()
        self.assertEqual([event["event"] for event in events], ["result", "done"])
        self.assertEqual(events[0]["error"], "C:\\a\u2028b\x85c")

    def test_a_character_cut_in_half_waits_too(self):
        self.files.append({"event": "start", "steps": 1})
        with open(self.files.events, "ab") as stream:
            stream.write('{"event": "step", "p": "\u042f'.encode("utf-8")[:-1])
        self.assertEqual(self.files.read_events(), [{"event": "start", "steps": 1}])

    def test_the_lock_is_taken_once_the_liveness_check_lets_go(self):
        """The window's check holds the file for a moment; a worker starting
        just then must wait it out, not exit as if another held the job."""
        answers = iter([None, None, 42])
        with mock.patch.object(jobs.system, "hold_file", lambda path: next(answers)):
            self.assertEqual(self.files.hold(), 42)

    def test_a_damaged_line_is_skipped_not_trusted(self):
        with open(self.files.events, "w", encoding="utf-8") as stream:
            stream.write('garbage\n[1]\n{"index": 0}\n{"event": "done", "reason": ""}\n')
        self.assertEqual(self.files.read_events(), [{"event": "done", "reason": ""}])

    def test_no_events_yet(self):
        self.assertEqual(self.files.read_events(), [])
        self.assertIsNone(self.files.read_progress())

    def test_progress_is_replaced_whole(self):
        self.assertTrue(self.files.write_progress({"index": 0}))
        self.assertTrue(self.files.write_progress({"index": 1}))
        self.assertEqual(self.files.read_progress(), {"index": 1})

    def test_replacing_progress_is_retried_while_the_window_reads(self):
        """Windows refuses to replace a file someone holds open."""
        real = os.replace
        refusals = iter([PermissionError("in use"), PermissionError("in use")])

        def replace(source, target):
            for refusal in refusals:
                raise refusal
            real(source, target)

        with mock.patch.object(jobs.os, "replace", replace):
            self.assertTrue(self.files.write_progress({"index": 5}))
        self.assertEqual(self.files.read_progress(), {"index": 5})

    def test_a_progress_tick_held_too_long_is_lost_not_fatal(self):
        with mock.patch.object(jobs.os, "replace", side_effect=PermissionError("in use")):
            self.assertFalse(self.files.write_progress({"index": 5}))

    def test_a_measurement_with_a_float_is_refused(self):
        """A float must not reach a byte counter on its way into the store."""
        good = result_event(0, StepResult(Step(1), Measurement(1, 10, 5, 4096, "NTFS")))
        self.assertEqual(result_from_event(good, Step(1)).measurement.mounted_bytes, 10)
        for name, value in (("mounted_bytes", 10.5), ("filesystem", 1), ("left_bytes", "1")):
            bad = json.loads(json.dumps(good))
            bad["measurement"][name] = value
            with self.subTest(name=name), self.assertRaises(ValueError):
                result_from_event(bad, Step(1))
        del bad["measurement"]["cluster_bytes"]
        with self.assertRaises(ValueError):
            result_from_event(bad, Step(1))

    def test_a_damaged_error_stays_an_error(self):
        event = {"event": "result", "index": 0, "measurement": None, "error": {"x": 1}}
        result = result_from_event(event, Step(1))
        self.assertTrue(result.error)
        self.assertFalse(result.ok)

    def test_cancel_is_a_file_the_window_makes(self):
        self.assertFalse(self.files.cancel_requested())
        self.files.request_cancel()
        self.assertTrue(self.files.cancel_requested())

    def test_carried_events_are_renamed(self):
        self.files.append({"event": "done", "reason": ""})
        self.assertTrue(self.files.archive())
        self.assertFalse(self.files.events.exists())
        self.assertEqual(self.files.done.read_text(encoding="utf-8").count("done"), 1)

    def test_renaming_is_retried_while_the_file_is_held(self):
        """An antivirus scanning the fresh file holds it for a moment."""
        self.files.append({"event": "done", "reason": ""})
        real = os.replace
        refusals = iter([PermissionError("held"), PermissionError("held")])

        def replace(source, target):
            refusal = next(refusals, None)
            if refusal is not None:
                raise refusal
            real(source, target)

        with mock.patch("containerhelper.jobs.os.replace", side_effect=replace):
            self.assertTrue(self.files.archive())
        self.assertTrue(self.files.done.exists())

    def test_no_events_to_rename_is_false(self):
        self.assertFalse(self.files.archive())

    def test_a_job_never_started_is_discarded_whole(self):
        (self.files.directory / "plan.json").write_text("{}", encoding="utf-8")
        self.files.discard()
        self.assertFalse(self.files.directory.exists())

    def test_progress_comes_back_with_its_step(self):
        index, progress = progress_from(
            {"index": 2, "phase": PHASE_WRITE, "files_done": 1, "files_total": 4,
             "bytes_done": 10, "bytes_total": 40}
        )
        self.assertEqual(index, 2)
        self.assertEqual(progress, Progress(PHASE_WRITE, 1, 4, 10, 40))

    def test_progress_that_is_not_the_workers_is_none(self):
        for data in (
            None,
            {},
            {"index": 0, "phase": "rm -rf"},
            {"index": -1, "phase": PHASE_WRITE},
            {"index": 0, "phase": PHASE_WRITE, "bytes_done": 1.5},
            {"index": True, "phase": PHASE_WRITE},
        ):
            with self.subTest(data=data):
                self.assertIsNone(progress_from(data))

    def test_a_job_without_a_worker_is_not_alive(self):
        self.assertFalse(self.files.is_alive())
        handle = self.files.hold()
        try:
            self.assertTrue(self.files.is_alive())
        finally:
            jobs.system.release_file(handle)
        self.assertFalse(self.files.is_alive())


class LaunchTests(unittest.TestCase):
    """The worker is started once, with rights; the window keeps none."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.plan = sample_plan(Path(self._dir.name).resolve())

    def test_without_rights_it_goes_through_one_prompt(self):
        with mock.patch.object(jobs.system, "launch_elevated", return_value=True) as call:
            self.assertTrue(launch_worker(self.plan, window_is_admin=False))
        executable, arguments, _workdir = call.call_args.args
        self.assertEqual(executable, sys.executable)
        self.assertEqual(plan_from_arguments(arguments), self.plan)

    def test_a_declined_prompt_is_false(self):
        with mock.patch.object(jobs.system, "launch_elevated", return_value=False):
            self.assertFalse(launch_worker(self.plan, window_is_admin=False))

    def test_with_rights_it_is_a_plain_child_without_a_window(self):
        with (
            mock.patch.object(jobs.system, "launch_elevated") as elevated,
            mock.patch.object(jobs.subprocess, "Popen") as popen,
        ):
            self.assertTrue(launch_worker(self.plan, window_is_admin=True))
        elevated.assert_not_called()
        command = popen.call_args.args[0]
        self.assertEqual(command[0], sys.executable)
        self.assertEqual(plan_from_arguments(command[1:]), self.plan)
        options = popen.call_args.kwargs
        for name, value in jobs.system.no_window_options().items():
            self.assertEqual(options[name], value)

    def test_a_child_that_cannot_start_is_false(self):
        with mock.patch.object(jobs.subprocess, "Popen", side_effect=OSError("no")):
            self.assertFalse(launch_worker(self.plan, window_is_admin=True))


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name).resolve()
        make_install(self.root / "VeraCrypt", "VeraCrypt Format.exe", "VeraCrypt.exe")
        (self.root / "work").mkdir()
        self.fake = Fake()
        self.addCleanup(set_language, "ru")

    def tearDown(self):
        self._dir.cleanup()

    def veracrypt(self, install):
        return VeraCrypt(
            install=install,
            run=self.fake.run,
            pause=self.fake.pause,
            volumes=self.fake.volumes(),
        )

    def run_plan(self, steps, before=None):
        plan = sample_plan(self.root, steps=steps)
        files = JobFiles(plan.directory)
        files.directory.mkdir(parents=True)
        if before is not None:
            before(files)
        Runner(plan, files, make_veracrypt=self.veracrypt, free_bytes=lambda: 1 << 50).run()
        return plan, files.read_events()

    def kinds(self, events):
        return [event["event"] for event in events]

    def test_every_step_is_told_and_measured(self):
        steps = [Step(mib) for mib in TINY]
        plan, events = self.run_plan(steps)
        self.assertEqual(
            self.kinds(events),
            ["start", "step", "result", "step", "result", "step", "result", "done"],
        )
        results = [
            result_from_event(event, plan.steps[event["index"]])
            for event in events
            if event["event"] == "result"
        ]
        self.assertTrue(all(result.ok for result in results))
        self.assertEqual([result.measurement.container_mib for result in results], list(TINY))
        self.assertEqual(events[-1]["reason"], "")

    def test_the_measurement_comes_back_whole(self):
        """The window builds the record from it: no field may get lost."""
        plan, events = self.run_plan([Step(2)])
        result = result_from_event(events[2], plan.steps[0])
        self.assertEqual(result.measurement.mounted_bytes, self.fake.total)
        self.assertEqual(result.measurement.cluster_bytes, 4096)
        self.assertEqual(result.measurement.filesystem, "NTFS")

    def test_orphans_are_swept_and_told(self):
        work = self.root / "work"
        (work / container_name(1024)).write_bytes(b"")
        _plan, events = self.run_plan([])
        self.assertEqual(self.kinds(events), ["start", "removed", "done"])
        self.assertEqual(events[1]["count"], 1)

    def test_a_cancel_stops_before_the_next_step(self):
        _plan, events = self.run_plan([Step(1)], before=JobFiles.request_cancel)
        self.assertEqual(self.kinds(events), ["start", "done"])
        self.assertEqual(Message.from_json(events[-1]["reason"]).key, "collect.dialog.log.stopped")

    def test_a_failed_step_is_told_by_key_and_the_rest_go_on(self):
        self.fake.broken.add("create")
        plan, events = self.run_plan([Step(1), Step(2)])
        failed = result_from_event(events[2], plan.steps[0])
        self.assertIsInstance(failed.error, Message)
        self.assertEqual(failed.error.key, "veracrypt.create.missing")
        self.assertEqual(self.kinds(events).count("result"), 2)

    def test_the_error_is_shown_in_the_language_of_the_moment(self):
        """The worker speaks no language of its own into the files."""
        self.fake.broken.add("create")
        plan, events = self.run_plan([Step(1)])
        failed = result_from_event(events[2], plan.steps[0])
        set_language("ru")
        russian = str(failed.error)
        set_language("en")
        self.assertNotEqual(str(failed.error), russian)
        self.assertIn("was not created", str(failed.error))

    def test_a_failed_self_check_ends_the_run_with_its_reason(self):
        self.fake.broken.add("create")
        _plan, events = self.run_plan([Step(1, self_check=True), Step(2)])
        self.assertEqual(self.kinds(events), ["start", "step", "result", "done"])
        self.assertEqual(
            Message.from_json(events[-1]["reason"]).key, "veracrypt.create.missing"
        )

    def test_an_unexpected_error_still_ends_the_run(self):
        """Otherwise the window waits for a done that never comes."""
        with mock.patch.object(jobs.Collector, "run_step", side_effect=RuntimeError("boom")):
            _plan, events = self.run_plan([Step(1)])
        self.assertEqual(events[-1]["event"], "done")
        self.assertIn("boom", events[-1]["reason"])

    def test_a_missing_veracrypt_is_the_reason(self):
        plan = sample_plan(self.root, steps=[Step(1)], veracrypt_dir=self.root / "none")
        files = JobFiles(plan.directory)
        files.directory.mkdir(parents=True)
        Runner(plan, files, make_veracrypt=self.veracrypt).run()
        events = files.read_events()
        self.assertEqual(self.kinds(events), ["done"])
        self.assertEqual(
            Message.from_json(events[0]["reason"]).key, "collect.dialog.install.missing"
        )

    def test_progress_says_the_step_and_the_phase(self):
        plan, _events = self.run_plan([Step(1), Step(2)])
        progress = JobFiles(plan.directory).read_progress()
        self.assertEqual(progress["index"], 1)
        self.assertEqual(progress["phase"], "collect.phase.cleanup")


class WorkerMainTests(unittest.TestCase):
    """The worker as `__main__` starts it, minus the process."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name).resolve()
        make_install(self.root / "VeraCrypt", "VeraCrypt Format.exe", "VeraCrypt.exe")
        (self.root / "work").mkdir()
        saved = journal.current(), threading.excepthook, sys.excepthook, journal._hooked
        self.addCleanup(journal.set_current, saved[0])
        self.addCleanup(setattr, threading, "excepthook", saved[1])
        self.addCleanup(setattr, sys, "excepthook", saved[2])
        self.addCleanup(setattr, journal, "_hooked", saved[3])
        self.addCleanup(set_language, "ru")

    def tearDown(self):
        self._dir.cleanup()

    def test_an_empty_plan_runs_to_its_end(self):
        plan = sample_plan(self.root, steps=[])
        self.assertEqual(worker_main(worker_arguments(plan)), EXIT_OK)
        events = JobFiles(plan.directory).read_events()
        self.assertEqual([event["event"] for event in events], ["start", "done"])
        self.assertFalse(JobFiles(plan.directory).is_alive())

    def test_it_logs_into_the_data_folder(self):
        plan = sample_plan(self.root, steps=[])
        worker_main(worker_arguments(plan))
        logs = list(journal.logs_dir(plan.data_dir).glob("journal-*.log"))
        self.assertEqual(len(logs), 1)
        text = logs[0].read_text(encoding="utf-8")
        self.assertIn(f"worker, job {plan.job_id}", text)
        self.assertIn("worker exit", text)

    def test_a_bad_plan_exits_without_running(self):
        self.assertEqual(worker_main(["--worker", "collect", PLAN_ARGUMENT, "!!"]), EXIT_BAD_PLAN)

    def test_a_held_job_is_not_run_twice(self):
        plan = sample_plan(self.root, steps=[])
        arguments = worker_arguments(plan)
        files = JobFiles(plan.directory)
        handle = files.hold()
        try:
            self.assertEqual(worker_main(arguments), EXIT_BUSY)
        finally:
            jobs.system.release_file(handle)
        self.assertFalse((plan.directory / EVENTS_NAME).exists())


class EntryTests(unittest.TestCase):
    def test_the_worker_switch_starts_the_worker(self):
        from containerhelper import __main__ as entry

        with mock.patch.object(sys, "argv", ["containerhelper", "--worker", "collect"]):
            with mock.patch("containerhelper.jobs.worker_main", return_value=7) as called:
                self.assertEqual(entry.run(), 7)
        called.assert_called_once_with(["--worker", "collect"])


class SurveyTests(unittest.TestCase):
    """A window's start: follow the live, carry the dead, remove the done."""

    # The runner's fixture, not its tests.
    setUp = RunnerTests.setUp
    tearDown = RunnerTests.tearDown
    veracrypt = RunnerTests.veracrypt

    def job(self, steps, job_id="20261208-120000-abcd1234", run=True):
        """A job as a worker that is gone now leaves it."""
        plan = sample_plan(self.root, steps=steps, job_id=job_id)
        worker_arguments(plan)
        files = JobFiles(plan.directory)
        if run:
            Runner(
                plan, files, make_veracrypt=self.veracrypt, free_bytes=lambda: 1 << 50
            ).run()
        return plan, files

    def survey(self, **kwargs):
        return jobs.survey(self.root / "data", **kwargs)

    def test_a_dead_job_gives_back_its_measurements(self):
        plan, files = self.job([Step(mib) for mib in TINY])
        found = self.survey()
        self.assertEqual(found.live, [])
        self.assertEqual([item.directory for item, _plan in found.dead], [files.directory])
        self.assertEqual(found.dead[0][1], plan)
        measured = jobs.measurements_of(*found.dead[0])
        self.assertEqual([item.container_mib for item in measured], list(TINY))

    def test_a_live_job_is_left_alone(self):
        _plan, files = self.job([Step(1)])
        handle = files.hold()
        try:
            found = self.survey()
        finally:
            jobs.system.release_file(handle)
        self.assertEqual(found.live, [files.directory])
        self.assertEqual(found.dead, [])
        self.assertTrue(files.events.exists())

    def test_a_carried_job_is_handed_back_with_its_plan(self):
        """Its folder is the only record of where its containers lie: the
        window removes it once they are gone."""
        plan, files = self.job([Step(1)])
        self.assertTrue(files.archive())
        found = self.survey()
        self.assertEqual(found.done, [(files, plan)])
        self.assertEqual(found.dead, [])
        self.assertTrue(files.directory.exists())

    def test_measurements_carried_already_are_not_given_again(self):
        plan, files = self.job([Step(mib) for mib in TINY])
        events = files.read_events()
        # Up to the first result: the start, the step, the result.
        files.mark_carried(3)
        self.assertEqual(events[2]["event"], "result")
        measured = jobs.measurements_of(files, plan)
        self.assertEqual([item.container_mib for item in measured], [2, 4])

    def test_a_damaged_carried_count_carries_everything(self):
        plan, files = self.job([Step(1)])
        files.carried.write_text("many", encoding="ascii")
        self.assertEqual(files.carried_count(), 0)
        self.assertEqual(len(jobs.measurements_of(files, plan)), 1)

    def test_the_start_is_the_workers_not_the_prompts(self):
        _plan, files = self.job([Step(1)], run=False)
        os.utime(files.plan, (1000, 1000))
        self.assertEqual(files.started(), 1000)
        files.lock.write_bytes(b"")
        os.utime(files.lock, (2000, 2000))
        self.assertEqual(files.started(), 2000)

    def test_a_launch_that_never_happened_waits_out_its_prompt(self):
        """Another copy of the program may still have the UAC prompt open."""
        _plan, files = self.job([Step(1)], run=False)
        started = files.started()
        found = self.survey(now=started + jobs.STALE_AFTER - 1)
        self.assertEqual(found.removed, 0)
        self.assertTrue(files.directory.exists())
        found = self.survey(now=started + jobs.STALE_AFTER + 1)
        self.assertEqual(found.removed, 1)
        self.assertFalse(files.directory.exists())

    def test_events_without_a_plan_are_kept(self):
        """Nothing else says which step a result belongs to."""
        _plan, files = self.job([Step(1)])
        files.plan.write_text("damaged", encoding="utf-8")
        found = self.survey(now=files.started() + jobs.STALE_AFTER + 1)
        self.assertEqual(found.dead, [])
        self.assertTrue(files.events.exists())

    def test_a_folder_that_is_not_a_job_is_not_touched(self):
        stranger = jobs.jobs_dir(self.root / "data") / "mine"
        stranger.mkdir(parents=True)
        self.survey(now=float("inf"))
        self.assertTrue(stranger.exists())

    def test_no_jobs_folder_is_nothing_found(self):
        found = self.survey()
        self.assertEqual(
            (found.live, found.dead, found.done, found.removed), ([], [], [], 0)
        )

    def test_a_damaged_or_stray_result_is_skipped(self):
        plan, files = self.job([Step(1), Step(2)])
        files.append({"event": "result", "index": 7, "measurement": None})
        files.append({"event": "result", "index": 0, "measurement": {"cluster_bytes": 1.5}})
        measured = jobs.measurements_of(files, plan)
        self.assertEqual([item.container_mib for item in measured], [1, 2])

    def test_orphans_are_removed_from_the_working_folders(self):
        work = self.root / "work"
        orphan = work / container_name(1024)
        orphan.write_bytes(b"")
        self.assertTrue(jobs.remove_orphans(work))
        self.assertFalse(orphan.exists())

    def test_a_working_folder_out_of_sight_is_not_clean(self):
        """A drive not attached now may still hold the containers."""
        self.assertFalse(jobs.remove_orphans(self.root / "gone"))

    def test_an_orphan_that_stays_is_said(self):
        work = self.root / "work"
        (work / container_name(1024)).write_bytes(b"")
        with mock.patch.object(jobs, "remove_container", return_value=False):
            self.assertFalse(jobs.remove_orphans(work))


if __name__ == "__main__":
    unittest.main()
