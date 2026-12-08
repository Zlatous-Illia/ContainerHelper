"""The log on disk: lines, errors, secrets masked, cleanup, crash files."""

import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from containerhelper import journal
from containerhelper.collect import StepResult, Step, describe_result, describe_step
from containerhelper.journal import (
    MASK,
    MAX_KEEP_DAYS,
    CrashDump,
    Journal,
    file_date,
    redact,
    redact_command,
)
from containerhelper.records import Record, Store, describe_changes
from containerhelper.veracrypt import Install, VeraCrypt, VeraCryptError

START = datetime(2026, 12, 8, 14, 3, 5, 123000)


class Clock:
    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Fixture(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name) / "logs"
        self.clock = Clock()
        self.journal = Journal(self.directory, clock=self.clock)

    def read(self, name: str) -> str:
        return (self.directory / name).read_text(encoding="utf-8")


class RedactTests(unittest.TestCase):
    def test_a_command_list(self):
        self.assertEqual(
            redact_command(["vc.exe", "/password", "s3cret", "/PIM", "500", "/q"]),
            ["vc.exe", "/password", MASK, "/PIM", MASK, "/q"],
        )

    def test_a_key_file_is_a_path_not_a_secret(self):
        self.assertEqual(
            redact_command(["/keyfile", "C:/keys/k"]), ["/keyfile", "C:/keys/k"]
        )

    def test_a_command_line(self):
        self.assertEqual(
            redact("vc.exe /p s3cret /pim 500 /tokenpin=1234 /q"),
            f"vc.exe /p {MASK} /pim {MASK} /tokenpin={MASK} /q",
        )

    def test_a_list_s_repr_and_a_quoted_value(self):
        text = repr(["vc.exe", "/password", "two words", "/hash"])
        self.assertNotIn("two words", redact(text))
        self.assertNotIn("two", redact('vc.exe /password "two words" /q'))

    def test_a_traceback_quoting_the_command(self):
        error = subprocess.CalledProcessError(1, ["vc.exe", "/password", "s3cret"])
        self.assertNotIn("s3cret", redact(str(error)))

    def test_escaped_quotes_dashes_and_colons(self):
        for text in (
            'x /p "a\\"b c" /q',
            repr(["/p", "it's b c"]),
            "x /p:b_c",
            "x -password b_c",
            "x /password: b_c",
        ):
            with self.subTest(text=text):
                self.assertNotIn("b c", redact(text).replace("b_c", "b c"))

    def test_a_path_is_not_a_switch(self):
        self.assertEqual(redact("C:/data/pim /path"), "C:/data/pim /path")


class WriteTests(Fixture):
    def test_a_line_with_its_time_in_the_day_s_file(self):
        self.journal.write("step one")
        self.assertEqual(
            self.read("journal-2026-12-08.log"), "2026-12-08 14:03:05.123  step one\n"
        )

    def test_a_new_day_a_new_file(self):
        self.journal.write("one")
        self.clock.now += timedelta(days=1)
        self.journal.write("two")
        self.assertIn("two", self.read("journal-2026-12-09.log"))
        self.assertNotIn("two", self.read("journal-2026-12-08.log"))

    def test_lines_of_one_entry_stay_under_it(self):
        self.journal.write("first\nsecond")
        lines = self.read("journal-2026-12-08.log").splitlines()
        self.assertEqual(lines[1].strip(), "second")
        self.assertTrue(lines[1].startswith(" "))

    def test_a_password_never_reaches_the_file(self):
        self.journal.write("run vc.exe /password s3cret")
        self.journal.error("failed: /p s3cret")
        for name in ("journal-2026-12-08.log", "errors-2026-12-08.log"):
            self.assertNotIn("s3cret", self.read(name))

    def test_threads_do_not_tear_lines(self):
        def write(number: int) -> None:
            for index in range(50):
                self.journal.write(f"thread {number} line {index}")

        threads = [threading.Thread(target=write, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        lines = self.read("journal-2026-12-08.log").splitlines()
        self.assertEqual(len(lines), 200)
        self.assertTrue(all("  thread " in line for line in lines))

    def test_an_unwritable_folder_loses_the_line_not_the_work(self):
        self.directory.parent.mkdir(parents=True, exist_ok=True)
        self.directory.write_text("a file where the folder should be")
        self.journal.write("lost")


class ErrorTests(Fixture):
    def test_the_error_in_its_file_and_a_pointer_in_the_journal(self):
        try:
            raise ValueError("bad value")
        except ValueError as exc:
            self.journal.context["VeraCrypt"] = "1.26.24"
            self.journal.error("Step failed", exc)
        errors = self.read("errors-2026-12-08.log")
        self.assertIn("==== 2026-12-08 14:03:05 ====", errors)
        self.assertIn("Step failed", errors)
        self.assertIn("ContainerHelper", errors)
        self.assertIn("VeraCrypt 1.26.24", errors)
        self.assertIn("ValueError: bad value", errors)
        self.assertIn("Traceback", errors)
        line = self.read("journal-2026-12-08.log")
        self.assertIn("ERROR Step failed (see errors-2026-12-08.log, 14:03:05)", line)


class CleanupTests(Fixture):
    def make(self, *names: str) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        for name in names:
            (self.directory / name).write_text("x")

    def names(self) -> set[str]:
        return {path.name for path in self.directory.iterdir()}

    def test_by_default_everything_stays(self):
        self.make("journal-2020-01-01.log")
        self.assertEqual(self.journal.clean_up(), [])
        self.assertIn("journal-2020-01-01.log", self.names())

    def test_older_than_the_term_by_the_date_in_the_name(self):
        self.make(
            "journal-2026-12-01.log",
            "errors-2026-11-01.log",
            "crash-2026-11-30_10-00-00.txt",
            "journal-2026-12-07.log",
            "notes.txt",
            "journal-garbage.log",
        )
        self.journal.keep_days = 7
        self.journal.clean_up()
        self.assertEqual(
            self.names(),
            {"journal-2026-12-01.log", "journal-2026-12-07.log", "notes.txt",
             "journal-garbage.log"},
        )

    def test_once_a_day(self):
        self.journal.keep_days = 1
        self.journal.tick()
        self.make("journal-2020-01-01.log")
        self.assertEqual(self.journal.tick(), [])
        self.clock.now += timedelta(days=1)
        self.assertEqual(len(self.journal.tick()), 1)

    def test_a_new_term_applies_at_once(self):
        self.journal.tick()
        self.make("journal-2020-01-01.log")
        self.journal.set_keep_days(30)
        self.assertNotIn("journal-2020-01-01.log", self.names())

    def test_the_term_is_held_to_its_range(self):
        self.journal.set_keep_days(10_000)
        self.assertEqual(self.journal.keep_days, MAX_KEEP_DAYS)
        self.journal.set_keep_days(-3)
        self.assertEqual(self.journal.keep_days, 0)

    def test_dates_in_names(self):
        self.assertEqual(str(file_date("errors-2026-02-28.log")), "2026-02-28")
        self.assertEqual(str(file_date("crash-2026-02-28_01-02-03-2.txt")), "2026-02-28")
        self.assertIsNone(file_date("journal-2026-02-30.log"))
        self.assertIsNone(file_date("Records.json"))


class CrashTests(Fixture):
    def test_a_clean_exit_leaves_no_file(self):
        crash = CrashDump(self.directory, clock=self.clock)
        path = crash.start()
        self.assertEqual(path.name, "crash-2026-12-08_14-03-05.txt")
        self.assertTrue(path.exists())
        crash.stop()
        self.assertFalse(path.exists())

    def test_a_survived_exception_s_stack_says_so(self):
        crash = CrashDump(self.directory, clock=self.clock)
        path = crash.start()
        crash._stream.write("Windows fatal exception: code 0x800706ba\n")
        crash.stop()
        self.assertIn("exited normally", path.read_text(encoding="utf-8"))

    def test_empty_leftovers_go_written_ones_stay(self):
        self.directory.mkdir(parents=True)
        (self.directory / "crash-2026-12-01_00-00-00.txt").write_text("")
        (self.directory / "crash-2026-12-02_00-00-00.txt").write_text("Fatal")
        crash = CrashDump(self.directory, clock=self.clock)
        crash.start()
        crash.stop()
        names = {path.name for path in self.directory.iterdir()}
        self.assertEqual(names, {"crash-2026-12-02_00-00-00.txt"})


class HookTests(Fixture):
    def setUp(self):
        super().setUp()
        import sys

        saved = journal.current(), threading.excepthook, sys.excepthook
        self.addCleanup(lambda: journal.set_current(saved[0]))
        self.addCleanup(lambda: setattr(threading, "excepthook", saved[1]))
        self.addCleanup(lambda: setattr(sys, "excepthook", saved[2]))
        self.addCleanup(lambda: setattr(journal, "_hooked", False))
        journal.set_current(self.journal)
        threading.excepthook = lambda arguments: None
        journal._hooked = False
        journal.install_hooks()

    def test_an_uncaught_thread_error_goes_to_the_errors_file(self):

        def fail() -> None:
            raise RuntimeError("in a thread")

        thread = threading.Thread(target=fail, name="worker")
        thread.start()
        thread.join()
        errors = self.read("errors-2026-12-08.log")
        self.assertIn("Uncaught exception in thread worker", errors)
        self.assertIn("RuntimeError: in a thread", errors)

    def test_a_second_install_does_not_write_twice(self):
        journal.install_hooks()
        thread = threading.Thread(target=lambda: 1 / 0, name="twice")
        thread.start()
        thread.join()
        errors = self.read("errors-2026-12-08.log")
        self.assertEqual(errors.count("ZeroDivisionError: division by zero"), 1)

    def test_system_exit_in_a_thread_is_not_an_error(self):
        thread = threading.Thread(target=lambda: (_ for _ in ()).throw(SystemExit()))
        thread.start()
        thread.join()
        self.assertFalse((self.directory / "errors-2026-12-08.log").exists())

    def test_without_a_journal_nothing_is_written(self):
        saved = journal.current()
        self.addCleanup(lambda: journal.set_current(saved))
        journal.set_current(None)
        journal.note("nowhere")
        self.assertFalse(self.directory.exists())


class StoreTests(Fixture):
    def test_a_save_logs_what_it_changed(self):
        lines: list[str] = []
        store = Store(Path(self.directory.parent) / "Records.json", log=lines.append)
        store.add(Record(id="A", container_mib=1024))
        store.save()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith('Records.json: added "A"'))

        lines.clear()
        store.replace_at(0, Record(id="A", container_mib=2048))
        store.save()
        self.assertEqual(lines, ['Records.json: changed "A": container_mib 1024 -> 2048'])

        lines.clear()
        store.remove_at(0)
        store.save()
        self.assertTrue(lines[0].startswith('Records.json: removed "A"'))

    def test_a_loaded_store_logs_only_what_changed_since(self):
        path = Path(self.directory.parent) / "Records.json"
        first = Store(path, log=lambda line: None)
        first.add(Record(id="A", container_mib=1024))
        first.save()
        lines: list[str] = []
        loaded = Store.load(path)
        loaded.log = lines.append
        loaded.save()
        self.assertEqual(lines, [])

    def test_a_move_from_the_old_store_is_told_once(self):
        import json as json_module

        path = Path(self.directory.parent) / "Records.json"
        point = {"id": "", "container_mib": 512, "mounted_bytes": 1, "empty_free_bytes": 1}
        path.write_text(
            json_module.dumps({"schema": 3, "records": [point]}), encoding="utf-8"
        )
        saved = journal.current()
        self.addCleanup(lambda: journal.set_current(saved))
        journal.set_current(self.journal)
        Store.load(path)
        self.assertIn("1 measurements found in the old", self.read("journal-2026-12-08.log"))

    def test_order_alone_is_no_change(self):
        one, two = {"id": "A", "x": 1}, {"id": "B", "x": 2}
        self.assertEqual(describe_changes([one, two], [two, one]), [])

    def test_a_measurement_without_id_is_paired_by_size_and_file_set(self):
        before = [{"id": "", "container_mib": 512, "left_bytes": 1}]
        after = [{"id": "", "container_mib": 512, "left_bytes": 2}]
        self.assertEqual(
            describe_changes(before, after), ["changed 512 MiB: left_bytes 1 -> 2"]
        )


class VeraCryptLogTests(unittest.TestCase):
    def make(self, run) -> tuple[VeraCrypt, list[str]]:
        lines: list[str] = []
        install = Install(Path("."), Path("format.exe"), Path("mount.exe"))
        return VeraCrypt(install=install, run=run, log=lines.append), lines

    def test_a_command_is_logged_with_its_code_and_no_password(self):
        vc, lines = self.make(lambda command, timeout: 3)
        vc._run(["mount.exe", "/volume", "C:/a b.hc", "/password", "s3cret"], 10)
        self.assertEqual(len(lines), 1)
        self.assertNotIn("s3cret", lines[0])
        self.assertIn('"C:/a b.hc"', lines[0])
        self.assertTrue(lines[0].endswith("-> 3"))

    def test_a_failure_is_logged_and_raised(self):
        def run(command, timeout):
            raise VeraCryptError("timed out")

        vc, lines = self.make(run)
        with self.assertRaises(VeraCryptError):
            vc._run(["mount.exe"], 10)
        self.assertIn("timed out", lines[0])


class CollectLogTests(unittest.TestCase):
    def test_a_step_and_its_failure(self):
        step = Step(1024, self_check=True)
        self.assertEqual(describe_step(step), "1024 MiB empty (dynamic, quick, self-check)")
        result = StepResult(step, error="no letter", fatal=True)
        self.assertEqual(describe_result(result), "fatal: no letter")
        skipped = StepResult(step, error="no space", skipped=True)
        self.assertEqual(describe_result(skipped), "skipped, no space")


if __name__ == "__main__":
    unittest.main()
