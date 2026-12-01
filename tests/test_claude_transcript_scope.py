"""Issue #7: a Claude bridge in auto mode must never adopt another project's transcript.

When the tmux session's cwd is momentarily unavailable the old resolver fell back to the newest
transcript anywhere under ~/.claude/projects, which could be a foreign Claude session — its
replies would then be forwarded to Telegram.
"""
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent2telegram.attach import AttachBridge
from agent2telegram.config import Config
from agent2telegram.session import TmuxSession


def _touch(path: Path, mtime: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    os.utime(path, (mtime, mtime))
    return path


class _Cwd:
    """Controllable stand-in for the tmux pane cwd (None = tmux silent / session gone)."""
    value = None

    def __call__(self):
        return self.value


class _AlternatingCwd:
    def __init__(self, *values):
        self.values = values
        self.calls = 0

    def __call__(self):
        value = self.values[self.calls % len(self.values)]
        self.calls += 1
        return value


def _bridge(cwd, *, transcript=None):
    b = object.__new__(AttachBridge)
    b.cfg = Config(agent="claude-code", token="1:2", allowed_user_ids=[7], tmux_session="a2t")
    b.cfg.transcript_path = "auto"
    b._session_cwd = cwd
    b._transcript = transcript
    b._turn_active = threading.Event()
    b._last_resolve = time.monotonic() - 10.0
    b._tpos = 0
    b._turn_tpos = 0
    return b


def _tick(b):
    """One periodic re-resolution pass (the 3 s throttle is not under test)."""
    b._last_resolve = time.monotonic() - 10.0
    b._maybe_reresolve()


class ForeignClaudeTranscriptTests(unittest.TestCase):
    def test_none_then_new_cwd_is_one_snapshot_and_never_adopts_the_old_project(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}):
            projects = Path(home) / ".claude" / "projects"
            old = _touch(projects / "-work-old" / "old.jsonl", 1000.0)
            stale = _touch(projects / "-work-old" / "stale.jsonl", 2000.0)
            cwd = _AlternatingCwd(None, "/work/new")
            b = _bridge(cwd, transcript=old)
            b._verified_claude_dirs = (projects / "-work-old",)
            b._turn_active.set()
            b._tpos = b._turn_tpos = 17

            _tick(b)

            self.assertEqual(cwd.calls, 1, "one resolver decision must use one cwd snapshot")
            self.assertEqual(b._transcript, old)
            self.assertNotEqual(b._transcript, stale)
            self.assertEqual((b._tpos, b._turn_tpos), (17, 17),
                             "the stale old-project transcript was selected and rewound")

            _tick(b)
            self.assertEqual(cwd.calls, 2)
            self.assertIsNone(b._transcript,
                              "observing the new project must clear the old transcript")

    def test_new_then_none_cwd_is_one_snapshot_and_switches_to_the_new_project(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}):
            projects = Path(home) / ".claude" / "projects"
            old = _touch(projects / "-work-old" / "old.jsonl", 1000.0)
            fresh = _touch(projects / "-work-new" / "fresh.jsonl", 2000.0)
            cwd = _AlternatingCwd("/work/new", None)
            b = _bridge(cwd, transcript=old)
            b._verified_claude_dirs = (projects / "-work-old",)
            b._turn_active.set()

            _tick(b)

            self.assertEqual(cwd.calls, 1, "one resolver decision must use one cwd snapshot")
            self.assertEqual(b._transcript, fresh,
                             "the successful new-project observation must retire the old log")

    def test_unavailable_tmux_cwd_never_selects_a_newer_foreign_transcript(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}):
            projects = Path(home) / ".claude" / "projects"
            _touch(projects / "-home-user-bot-workdir" / "own.jsonl", 1000.0)
            foreign = _touch(projects / "-home-user-other-project" / "other.jsonl", 2000.0)
            b = object.__new__(AttachBridge)
            b.cfg = Config(agent="claude-code", token="1:2", allowed_user_ids=[7],
                           tmux_session="a2t")
            b.cfg.transcript_path = "auto"
            b._session_cwd = lambda: None

            resolved = b._resolve_transcript()

            self.assertNotEqual(resolved, foreign, "a foreign Claude transcript was selected")
            self.assertIsNone(resolved, "no verified scope exists, so resolution must fail closed")

    def test_idle_reresolution_follows_a_new_own_transcript_inside_the_verified_project(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}):
            projects = Path(home) / ".claude" / "projects"
            own = _touch(projects / "-home-user-bot-workdir" / "own.jsonl", 1000.0)
            cwd = _Cwd()
            cwd.value = "/home/user/bot/workdir"
            b = _bridge(cwd)
            _tick(b)
            self.assertEqual(b._transcript, own, "setup: cwd-scoped resolution must find own")

            cwd.value = None                                   # tmux goes silent
            foreign = _touch(projects / "-home-user-other-project" / "other.jsonl", 3000.0)
            _tick(b)
            self.assertEqual(b._transcript, own, "foreign adopted while tmux cwd was unavailable")
            own2 = _touch(projects / "-home-user-bot-workdir" / "own2.jsonl", 2000.0)
            _tick(b)

            self.assertNotEqual(b._transcript, foreign)
            self.assertEqual(b._transcript, own2,
                             "a new own transcript in the verified project was not followed")

    def test_session_recreated_in_another_cwd_drops_the_old_project_scope(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}):
            projects = Path(home) / ".claude" / "projects"
            old = _touch(projects / "-home-user-bot-workdir" / "old.jsonl", 1000.0)
            cwd = _Cwd()
            cwd.value = "/home/user/bot/workdir"
            b = _bridge(cwd)
            _tick(b)
            self.assertEqual(b._transcript, old, "setup: the original project must be adopted")

            cwd.value = "/home/user/bot/newdir"      # tmux session recreated elsewhere, nothing written yet
            _tick(b)
            cwd.value = None                          # ...and tmux goes silent again
            stale = _touch(projects / "-home-user-bot-workdir" / "stale.jsonl", 2000.0)
            _touch(projects / "-home-user-other-project" / "other.jsonl", 3000.0)
            _tick(b)
            self.assertNotEqual(b._transcript, stale,
                                "the project of the previous tmux session is no longer verified")
            self.assertIsNone(b._transcript,
                              "a recreated session must stop tailing the previous project's log")

            fresh = _touch(projects / "-home-user-bot-newdir" / "fresh.jsonl", 2500.0)
            cwd.value = "/home/user/bot/newdir"
            _tick(b)
            self.assertEqual(b._transcript, fresh, "recovery to the new own transcript failed")

    def test_active_turn_with_unavailable_cwd_keeps_the_current_transcript(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}):
            projects = Path(home) / ".claude" / "projects"
            own = _touch(projects / "-home-user-bot-workdir" / "own.jsonl", 1000.0)
            cwd = _Cwd()
            cwd.value = "/home/user/bot/workdir"
            b = _bridge(cwd)
            _tick(b)
            self.assertEqual(b._transcript, own, "setup: own adopted")

            cwd.value = None
            b._turn_active.set()
            _touch(projects / "-home-user-other-project" / "other.jsonl", 3000.0)
            _touch(projects / "-home-user-bot-workdir" / "own2.jsonl", 2000.0)
            _tick(b)
            self.assertEqual(b._transcript, own,
                             "left the in-flight transcript while tmux was unavailable")

            b._turn_active.clear()                    # turn over, tmux still silent
            _tick(b)
            self.assertEqual(b._transcript.name, "own2.jsonl",
                             "idle again: the verified project's newest transcript is followed")

    def test_active_turn_without_any_scope_never_adopts_a_foreign_transcript(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}):
            projects = Path(home) / ".claude" / "projects"
            _touch(projects / "-home-user-other-project" / "other.jsonl", 3000.0)
            b = _bridge(_Cwd())
            b._turn_active.set()
            _tick(b)
            self.assertIsNone(b._transcript)

    def test_active_turn_with_cwd_available_follows_the_own_transcript(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}):
            projects = Path(home) / ".claude" / "projects"
            old = _touch(projects / "-home-user-bot-workdir" / "old.jsonl", 1000.0)
            cwd = _Cwd()
            cwd.value = "/home/user/bot/workdir"
            b = _bridge(cwd, transcript=old)
            b._turn_active.set()
            _touch(projects / "-home-user-other-project" / "other.jsonl", 3000.0)
            new = _touch(projects / "-home-user-bot-workdir" / "new.jsonl", 2000.0)
            _tick(b)
            self.assertEqual(b._transcript, new,
                             "cwd-scoped resolution must still follow our own new log mid-turn")

    def test_startup_with_silent_tmux_never_adopts_a_foreign_transcript(self):
        """The real constructor resolves the transcript once, before any scope was ever verified."""
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home,
                                             "AGENT2TELEGRAM_STATE": str(Path(home) / "state")}):
            projects = Path(home) / ".claude" / "projects"
            _touch(projects / "-home-user-bot-workdir" / "own.jsonl", 1000.0)
            _touch(projects / "-home-user-other-project" / "other.jsonl", 3000.0)
            cfg = Config(agent="claude-code", token="1:2", allowed_user_ids=[7],
                         tmux_session="a2t", transcript_path="auto")
            with mock.patch.object(AttachBridge, "_session_cwd", lambda self: None), \
                    mock.patch.object(TmuxSession, "_exists", return_value=True):
                b = AttachBridge(cfg, client=mock.Mock())
            self.assertIsNone(b._transcript)

    def test_real_session_cwd_lookup_failures_all_mean_unavailable(self):
        b = _bridge(None)
        b._session_cwd = AttachBridge._session_cwd.__get__(b)
        for effect in (subprocess.CalledProcessError(1, "tmux"), FileNotFoundError("tmux"),
                       subprocess.TimeoutExpired("tmux", 5)):
            with self.subTest(effect=type(effect).__name__), \
                    mock.patch("agent2telegram.attach.subprocess.run", side_effect=effect):
                self.assertIsNone(b._session_cwd())
        silent = subprocess.CompletedProcess([], 1, stdout="", stderr="can't find session: a2t")
        with mock.patch("agent2telegram.attach.subprocess.run", return_value=silent):
            self.assertIsNone(b._session_cwd())

    def test_explicit_transcript_file_is_pinned_without_tmux(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}):
            projects = Path(home) / ".claude" / "projects"
            pinned = _touch(Path(home) / "elsewhere" / "pinned.jsonl", 1000.0)
            _touch(projects / "-home-user-other-project" / "other.jsonl", 3000.0)
            b = _bridge(_Cwd())
            b.cfg.transcript_path = str(pinned)
            self.assertEqual(b._resolve_transcript(), pinned)
            _tick(b)
            self.assertIsNone(b._transcript, "explicit file → no periodic re-resolution")

    def test_explicit_transcript_directory_still_resolves_its_newest_without_tmux(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}):
            wanted = Path(home) / "chosen"
            _touch(wanted / "a.jsonl", 1000.0)
            newest = _touch(wanted / "b.jsonl", 2000.0)
            _touch(Path(home) / ".claude" / "projects" / "-x" / "other.jsonl", 3000.0)
            b = _bridge(_Cwd())
            b.cfg.transcript_path = str(wanted)
            self.assertEqual(b._resolve_transcript(), newest)


if __name__ == "__main__":
    unittest.main()
