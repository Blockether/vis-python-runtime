"""The home shorthand and the next step a refused path names."""

import builtins
import glob
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "resources/vis-python"))

import session_eval  # noqa: E402
import session_policy  # noqa: E402


class HomePathTest(unittest.TestCase):
    """A leading ~ names the home directory in the calls a guest makes."""

    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp()
        cls.home = os.path.join(cls.base, "home")
        cls.scratch = os.path.join(cls.base, "scratch")
        os.makedirs(os.path.join(cls.home, "deep", "inner"))
        os.makedirs(cls.scratch)
        Path(cls.home, "deep", "a.txt").write_text("body", encoding="utf-8")
        Path(cls.home, "deep", "inner", "b.txt").write_text("inner", encoding="utf-8")
        cls.saved = {
            name: getattr(os, name)
            for name in session_policy._HOME_CALLS
            if hasattr(os, name)
        }
        cls.saved_open = (io.open, builtins.open)
        cls.saved_path = {
            name: getattr(pathlib.Path, name) for name in ("open", "glob", "rglob")
        }
        cls.saved_home = os.environ.get("HOME")
        os.environ["HOME"] = cls.home
        cls.policy = session_policy.Policy(cls.home, cls.scratch, {})
        cls.policy.install_home_expansion()

    @classmethod
    def tearDownClass(cls):
        for name, func in cls.saved.items():
            setattr(os, name, func)
        io.open, builtins.open = cls.saved_open
        for name, func in cls.saved_path.items():
            setattr(pathlib.Path, name, func)
        if cls.saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = cls.saved_home
        shutil.rmtree(cls.base, ignore_errors=True)

    def test_grows_a_leading_home_only(self):
        self.assertEqual(session_policy.expand("~"), self.home)
        self.assertEqual(
            session_policy.expand("~/deep/a.txt"), self.home + "/deep/a.txt"
        )
        self.assertEqual(
            session_policy.expand(b"~/deep"), os.fsencode(self.home + "/deep")
        )
        self.assertEqual(session_policy.expand("~user/deep"), "~user/deep")
        self.assertEqual(session_policy.expand("inner/~/deep"), "inner/~/deep")
        self.assertEqual(session_policy.expand(3), 3)

    def test_open_reads_a_home_path(self):
        with open("~/deep/a.txt", encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "body")

    def test_pathlib_reads_and_walks_a_home_path(self):
        self.assertEqual(
            pathlib.Path("~/deep/a.txt").read_text(encoding="utf-8"), "body"
        )
        found = sorted(
            path.relative_to(self.home).as_posix()
            for path in pathlib.Path("~").rglob("*.txt")
        )
        self.assertEqual(found, ["deep/a.txt", "deep/inner/b.txt"])

    def test_pathlib_writes_a_home_path(self):
        written = pathlib.Path("~/deep/c.txt")
        written.write_text("new", encoding="utf-8")
        self.addCleanup(written.unlink)
        self.assertEqual(
            Path(self.home, "deep", "c.txt").read_text(encoding="utf-8"), "new"
        )

    def test_keyword_paths(self):
        with open(file="~/deep/a.txt", encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "body")
        self.assertGreater(os.stat(path="~/deep/a.txt").st_size, 0)

    def test_scan_calls_accept_a_home_path(self):
        self.assertEqual(
            [os.path.basename(path) for path in glob.glob("~/deep/*.txt")], ["a.txt"]
        )
        self.assertEqual(sorted(os.listdir("~/deep")), ["a.txt", "inner"])
        self.assertEqual(
            sorted(entry.name for entry in os.scandir("~/deep")), ["a.txt", "inner"]
        )
        self.assertGreater(os.stat("~/deep/a.txt").st_size, 0)

    def test_a_home_path_inside_a_root_passes_the_check(self):
        self.assertIsNone(
            self.policy.check("open", session_policy.expand("~/deep/a.txt"))
        )
        writable = session_policy.Policy(self.scratch, self.home, {})
        self.assertIsNone(
            writable.check("open", session_policy.expand("~/deep/new.txt"), True)
        )

    def test_a_home_path_outside_a_root_is_refused_with_a_next_step(self):
        target = os.path.realpath(self.home + "/deep/new.txt")
        with self.assertRaises(PermissionError) as refused:
            self.policy.check("open", session_policy.expand("~/deep/new.txt"), True)
        message = str(refused.exception)
        self.assertIn(target, message)
        self.assertNotIn("~", message)
        self.assertIn(session_policy.ROOTS_ADVICE, message)

    def test_a_refused_descriptor_names_the_output_stream(self):
        if os.name == "nt":
            self.skipTest("Windows has no /dev/fd")
        with self.assertRaises(PermissionError) as refused:
            self.policy.check("open", "/dev/fd/1", True)
        self.assertIn(session_policy.OUTPUT_ADVICE, str(refused.exception))

    def test_a_platform_wires_the_home_path_into_real_calls(self):
        sources = str(ROOT / "resources/vis-python")
        script = "\n".join(
            [
                "import sys",
                f"sys.path.insert(0, {sources!r})",
                "import session_platform",
                "import os, pathlib",
                "platform = session_platform.Platform(sys.argv[2], sys.argv[1])",
                "platform.policy.scan_boundary(True)",
                "assert 'a.txt' in os.listdir('~/deep')",
                "assert len(list(pathlib.Path('~/deep').rglob('*.txt'))) == 2",
                "try:",
                "    list(pathlib.Path('~/..').rglob('*.txt'))",
                "except PermissionError as error:",
                "    assert 'outside the readable roots' in str(error)",
                "else:",
                "    raise AssertionError('outside scan allowed')",
                "print(open('~/deep/a.txt', encoding='utf-8').read())",
                "try:",
                "    open('/etc/hostname')",
                "except PermissionError as error:",
                "    print('refused', 'outside the readable roots' in str(error))",
            ]
        )
        done = subprocess.run(
            [sys.executable, "-c", script, self.home, self.scratch],
            capture_output=True,
            text=True,
            env={**os.environ, "HOME": self.home},
            timeout=120,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.split(), ["body", "refused", "True"])


class ContinuationTest(unittest.TestCase):
    """A backslash at the end of a block line names the fix."""

    def test_a_continuation_fault_names_the_fix(self):
        source = "value = 1 \\ next"
        with self.assertRaises(SyntaxError) as raised:
            compile(source, "<block>", "exec")
        result = session_eval.fault(
            raised.exception, source, "<block>", "<module>", 500
        )
        self.assertEqual(result["code"], "syntax")
        self.assertIn(session_eval.CONTINUATION_ADVICE, result["message"])
        self.assertIn("unexpected character", result["message"])
