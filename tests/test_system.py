"""Tests of the system layer: one interface, two implementations.

The Windows side is checked against the machine itself — a temporary
folder's own volume — because the whole point of it is the real Win32 call.
The POSIX side is plain Python and is checked everywhere.
"""

import ast
import ctypes
import inspect
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from containerhelper import elevation, system
from containerhelper.paths import DATA_ARGUMENT, program_dir
from containerhelper.system import posix

PACKAGE = Path(system.__file__).resolve().parent.parent


def public_functions(module) -> dict[str, inspect.Signature]:
    return {
        name: inspect.signature(value)
        for name, value in vars(module).items()
        if inspect.isfunction(value)
        and not name.startswith("_")
        and value.__module__ == module.__name__
    }


class InterfaceTests(unittest.TestCase):
    def test_both_sides_offer_the_same_functions(self):
        """A function only one side has fails the other OS at import, where
        no Windows run of the suite would notice it."""
        exported = set(system.__all__) - {"IS_WINDOWS"}
        self.assertEqual(set(public_functions(posix)), exported)
        if system.IS_WINDOWS:
            from containerhelper.system import windows

            # The Windows side may keep helpers of its own (`quote`), but
            # every exported function takes the same arguments on both.
            sides = public_functions(windows)
            for name in exported:
                self.assertEqual(
                    sides[name].parameters.keys(),
                    public_functions(posix)[name].parameters.keys(),
                    name,
                )

    def test_ctypes_lives_only_in_the_layer(self):
        """A `ctypes` import above the layer is what kept the suite on
        Windows: it fails at import, not at the call."""
        offenders = []
        for path in sorted(PACKAGE.rglob("*.py")):
            if path.relative_to(PACKAGE).parts[0] == "system":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                else:
                    continue
                if any(name.split(".")[0] in ("ctypes", "winreg") for name in names):
                    offenders.append(f"{path.relative_to(PACKAGE)}:{node.lineno}")
        self.assertEqual(offenders, [])


class PosixTests(unittest.TestCase):
    """Until the Linux and macOS steps: "could not tell", never a raise."""

    def test_answers_as_the_program_did_off_windows(self):
        self.assertIsNone(posix.cluster_size("/"))
        self.assertEqual(posix.mounted_drives(), [])
        self.assertEqual(posix.volume_filesystem("/"), "")
        self.assertEqual(posix.file_version(Path(sys.executable)), "")
        self.assertFalse(posix.is_admin())
        self.assertFalse(posix.launch_elevated(sys.executable, [], Path(".")))
        self.assertEqual(posix.no_window_options(), {})

    def test_root_path_keeps_the_letter_without_a_slash(self):
        for drive in ("E", "E:", "E:\\", " e:/ "):
            self.assertEqual(posix.root_path(drive).upper(), "E:")


@unittest.skipUnless(system.IS_WINDOWS, "Win32 calls")
class WindowsTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.drive = Path(self._dir.name).drive  # 'C:'
        if len(self.drive) != 2:
            self.skipTest(f"temporary folder is not on a lettered drive: {self.drive!r}")

    def tearDown(self):
        self._dir.cleanup()

    def test_root_path(self):
        from containerhelper.system.windows import root_path

        for drive in ("E", "E:", "E:\\", "E:/"):
            self.assertEqual(root_path(drive), "E:\\")

    def test_reads_the_volume_the_temporary_folder_is_on(self):
        root = system.root_path(self.drive)
        self.assertIn(self.drive.upper(), system.mounted_drives())
        cluster = system.cluster_size(root)
        self.assertIsNotNone(cluster)
        # A cluster is a power of two of at least one 512-byte sector.
        self.assertGreaterEqual(cluster, 512)
        self.assertEqual(cluster & (cluster - 1), 0)
        self.assertTrue(system.volume_filesystem(root))

    def test_an_absent_volume_is_none_not_an_error(self):
        free = next(
            f"{letter}:"
            for letter in "ZYXWVUTSRQPONMLKJIHGFED"
            if f"{letter}:" not in system.mounted_drives()
        )
        root = system.root_path(free)
        self.assertIsNone(system.cluster_size(root))
        self.assertEqual(system.volume_filesystem(root), "")

    def test_file_version_of_the_interpreter(self):
        version = system.file_version(Path(sys.executable))
        major, minor = sys.version_info[:2]
        self.assertTrue(version.startswith(f"{major}.{minor}."), version)

    def test_file_version_of_a_file_without_one(self):
        path = Path(self._dir.name) / "plain.exe"
        path.write_bytes(b"MZ")
        self.assertEqual(system.file_version(path), "")

    def test_ui_locale_is_the_ui_language(self):
        kernel32 = ctypes.windll.kernel32
        with mock.patch.object(
            kernel32, "GetUserDefaultUILanguage", return_value=0x419
        ):
            self.assertEqual(system.ui_locale(), "ru_RU")

    def test_ui_locale_falls_back_to_the_process_locale(self):
        kernel32 = ctypes.windll.kernel32
        with (
            mock.patch.object(
                kernel32, "GetUserDefaultUILanguage", side_effect=OSError
            ),
            mock.patch("locale.getlocale", return_value=("de_DE", "cp1252")),
        ):
            self.assertEqual(system.ui_locale(), "de_DE")

    def test_launch_elevated_asks_shell_execute_for_runas(self):
        from containerhelper.system import windows

        shell32 = ctypes.windll.shell32
        with mock.patch.object(shell32, "ShellExecuteW", return_value=42) as call:
            self.assertTrue(
                windows.launch_elevated(
                    r"C:\Py\python.exe", ["-m", "x", r"C:\My Data"], Path(r"C:\App")
                )
            )
        self.assertEqual(
            call.call_args.args,
            (
                None,
                "runas",
                r"C:\Py\python.exe",
                r'-m x "C:\My Data"',
                r"C:\App",
                windows.SW_SHOWNORMAL,
            ),
        )
        # 32 and below is an error code, the refused UAC prompt among them.
        with mock.patch.object(shell32, "ShellExecuteW", return_value=5):
            self.assertFalse(windows.launch_elevated("x.exe", [], Path(".")))

    def test_quote_wraps_spaces_and_empties_only(self):
        from containerhelper.system.windows import quote

        self.assertEqual(
            quote(["-m", "containerhelper", "--data", r"C:\My Data", ""]),
            r'-m containerhelper --data "C:\My Data" ""',
        )

    def test_no_console_window(self):
        self.assertEqual(
            system.no_window_options(),
            {"creationflags": subprocess.CREATE_NO_WINDOW},
        )


class HeldFileTests(unittest.TestCase):
    """The worker's sign of life, on the side this machine runs.

    Checked in one process: an unshared open (Windows) and `flock` (POSIX)
    both refuse a second open of the same file from the same process too,
    so the window's question can be asked without a second process. Across
    a rights boundary — an elevated worker, a window without rights — it is
    a live check.
    """

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "lock"

    def tearDown(self):
        self._dir.cleanup()

    def test_a_held_file_is_held(self):
        handle = system.hold_file(self.path)
        self.assertIsNotNone(handle)
        try:
            self.assertTrue(self.path.exists())
            self.assertTrue(system.is_held(self.path))
        finally:
            system.release_file(handle)

    def test_a_released_file_is_not_held(self):
        """What the death of the worker looks like: the OS closed its handle."""
        system.release_file(system.hold_file(self.path))
        self.assertTrue(self.path.exists())
        self.assertFalse(system.is_held(self.path))

    def test_no_file_is_not_held(self):
        """A worker that never started must not pass for a live one."""
        self.assertFalse(system.is_held(self.path))

    def test_a_held_file_cannot_be_held_twice(self):
        """Two workers on one job would write over each other's events."""
        handle = system.hold_file(self.path)
        try:
            self.assertIsNone(system.hold_file(self.path))
        finally:
            system.release_file(handle)

    def test_a_missing_folder_is_no_handle(self):
        self.assertIsNone(system.hold_file(self.path.parent / "absent" / "lock"))

    def test_releasing_nothing_is_harmless(self):
        system.release_file(None)


class ElevationTests(unittest.TestCase):
    def test_relaunch_passes_itself_and_the_data_folder(self):
        data = Path(r"C:\Portable Data")
        with mock.patch.object(
            system, "launch_elevated", return_value=True
        ) as launch:
            self.assertTrue(elevation.relaunch_as_admin(data))
        executable, arguments, workdir = launch.call_args.args
        self.assertEqual(executable, sys.executable)
        self.assertEqual(arguments[-2:], [DATA_ARGUMENT, str(data)])
        self.assertEqual(workdir, program_dir())

    def test_a_refused_prompt_is_false(self):
        with mock.patch.object(system, "launch_elevated", return_value=False):
            self.assertFalse(elevation.relaunch_as_admin(None))


if __name__ == "__main__":
    unittest.main()
