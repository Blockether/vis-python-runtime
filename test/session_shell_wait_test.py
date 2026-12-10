"""A foreground bash waits briefly, then hands back a running process."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resources" / "vis-python"))

import vis_session_shell  # noqa: E402


def test_foreground_bash_waits_ten_seconds_by_default():
    assert vis_session_shell._foreground_wait(None) == 10


def test_wait_can_lengthen_or_shorten_the_foreground_wait_up_to_the_cap():
    assert vis_session_shell._foreground_wait(300) == 300
    assert vis_session_shell._foreground_wait(2) == 2
    assert vis_session_shell._foreground_wait(10_000) == 600
