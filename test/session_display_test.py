"""One language tool result prints as a summary and reads as every field."""

import json
import pickle
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "resources/vis-python"))

import session_bindings  # noqa: E402
import session_display  # noqa: E402
import session_state  # noqa: E402

PASSED = {
    "language": "python",
    "total": 128,
    "passed": 128,
    "failed": 0,
    "skipped": 0,
    "duration_ms": 1842,
    "failures": [],
    "is_passed": True,
}

FAILED = {
    "language": "python",
    "total": 128,
    "passed": 126,
    "failed": 2,
    "skipped": 1,
    "duration_ms": 1842,
    "is_passed": False,
    "failures": [
        {
            "test": "test_create_user",
            "path": "tests/users.py",
            "line": 42,
            "message": "Expected 201, got 500\n\nassert 500 == 201",
        },
        {
            "test": "test_delete_user",
            "path": "tests/users.py",
            "line": 87,
            "message": "Expected 204, got 403",
            "count": 2,
            "also": [
                {
                    "position": 3,
                    "test": "test_delete_admin",
                    "path": "tests/admins.py",
                    "line": 12,
                }
            ],
        },
    ],
    "output": "2 failed, 126 passed",
    "coverage": {
        "language": "python",
        "unit": "lines",
        "covered": 1204,
        "total": 1468,
        "files": [{"path": "src/users.py", "covered": 10, "total": 12, "gaps": [1, 2]}],
        "report": "coverage.json",
    },
}

LINT = {
    "language": "python",
    "files": 41,
    "errors": 3,
    "warnings": 0,
    "diagnostics": [
        {
            "path": "src/users.py",
            "line": 12,
            "column": 1,
            "level": "error",
            "rule": "F401",
            "message": "os imported but unused",
            "count": 3,
            "also": [
                {"position": 1, "path": "src/api.py", "line": 8, "column": 1},
                {"position": 2, "path": "src/auth.py", "line": 24, "column": 1},
            ],
        }
    ],
    "is_clean": False,
}

CLEAN = {
    "language": "python",
    "files": 41,
    "errors": 0,
    "warnings": 0,
    "diagnostics": [],
    "is_clean": True,
}

SYNTAX = {
    "language": "python",
    "files": 2,
    "diagnostics": [
        {
            "path": "src/broken.py",
            "line": 4,
            "column": 9,
            "level": "error",
            "rule": "",
            "message": "invalid syntax",
        }
    ],
    "is_clean": False,
}

FORMAT = {
    "language": "python",
    "changed": ["src/a.py", "src/b.py", "src/c.py"],
    "unchanged": ["src/d.py"],
    "source": "",
    "is_written": True,
    "lines_added": 12,
    "lines_removed": 4,
}


class PrintedTest(unittest.TestCase):
    def test_a_passing_run_prints_its_counts_and_time(self):
        result = session_bindings.result("py.run_tests", dict(PASSED))
        self.assertEqual("128 passed · 1.84s", repr(result))
        self.assertEqual("128 passed · 1.84s", str(result))
        self.assertEqual("128 passed · 1.84s", f"{result}")

    def test_the_mapping_keeps_every_field(self):
        result = session_bindings.result("py.run_tests", dict(PASSED))
        self.assertEqual(128, result["passed"])
        self.assertEqual(PASSED, result)
        self.assertEqual(PASSED, dict(result))
        self.assertEqual(PASSED, json.loads(json.dumps(result)))
        self.assertEqual(128, json.loads(json.dumps(result))["total"])

    def test_a_failing_run_names_every_failure_and_the_coverage(self):
        result = session_bindings.result("py.run_tests", dict(FAILED))
        self.assertEqual(
            [
                "126 passed · 2 failed · 1 skipped · 1.84s",
                "✗ test_create_user tests/users.py:42: Expected 201, got 500",
                "✗ test_delete_user ×2 tests/users.py:87, tests/admins.py:12: "
                "Expected 204, got 403",
                "coverage 82% of 1468 lines · 2 gaps",
            ],
            repr(result).splitlines(),
        )

    def test_a_repeated_finding_shows_its_count_and_every_location(self):
        result = session_bindings.result("py.lint_code", dict(LINT))
        self.assertEqual(
            [
                "41 files · 3 errors",
                "error F401 os imported but unused ×3: "
                "src/users.py:12:1, src/api.py:8:1, src/auth.py:24:1",
            ],
            repr(result).splitlines(),
        )
        self.assertEqual(3, result["errors"])
        self.assertEqual(3, result["diagnostics"][0]["count"])

    def test_a_clean_lint_says_so(self):
        result = session_bindings.result("py.lint_code", dict(CLEAN))
        self.assertEqual("41 files · clean", repr(result))

    def test_syntax_counts_the_errors_it_found(self):
        result = session_bindings.result("py.check_syntax", dict(SYNTAX))
        self.assertEqual(
            ["2 files · 1 error", "error invalid syntax: src/broken.py:4:9"],
            repr(result).splitlines(),
        )

    def test_format_lists_what_it_changed(self):
        result = session_bindings.result("py.format_code", dict(FORMAT))
        self.assertEqual(
            [
                "3 changed · 1 unchanged · written · +12 -4 lines",
                "changed: src/a.py, src/b.py, src/c.py",
            ],
            repr(result).splitlines(),
        )

    def test_other_tools_answer_their_value_untouched(self):
        value = {"path": "src/a.py", "is_clean": True}
        self.assertIs(value, session_bindings.result("py.repl_status", value))
        self.assertIs(value, session_bindings.result("session.show", value))
        rows = ["not", "a", "map"]
        self.assertIs(rows, session_display.result("py.run_tests", rows))
        headless = {"passed": "many"}
        self.assertIs(headless, session_display.result("py.run_tests", headless))

    def test_a_gathered_list_prints_each_summary(self):
        # `gather` answers a list, so each slot prints through its own summary.
        results = [
            session_bindings.result("py.run_tests", dict(PASSED)),
            session_bindings.result("py.lint_code", dict(CLEAN)),
        ]
        self.assertEqual("[128 passed · 1.84s, 41 files · clean]", repr(results))

    def test_a_copy_keeps_the_mapping_and_the_summary(self):
        result = session_bindings.result("py.lint_code", dict(LINT))
        again = pickle.loads(pickle.dumps(result))
        self.assertEqual(LINT, again)
        self.assertEqual(repr(result), repr(again))

    def test_a_summary_crosses_as_an_argument(self):
        import session_peer

        result = session_bindings.result("py.run_tests", dict(PASSED))
        limits = {"args_bytes": 65536, "depth": 8}
        normalized, raw = session_peer.invoke_args({"result": result}, limits)
        self.assertEqual(dict(PASSED), normalized["result"])
        self.assertEqual(dict(PASSED), json.loads(raw)["result"])

    def test_a_checkpoint_keeps_the_mapping(self):
        class Budget:
            maximum = 1 << 20

            def visit(self, depth):
                pass

            def charge(self, size):
                pass

        result = session_bindings.result("py.run_tests", dict(PASSED))
        encoded = session_state.encode(result, Budget())
        self.assertEqual("dict", encoded[0])
        self.assertEqual(PASSED, session_state.decode(encoded, Budget()))


if __name__ == "__main__":
    unittest.main()
