import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from context_handoff import config, sessions  # noqa: E402
from context_handoff.handlers import meter as meter_hook  # noqa: E402


class SessionsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.cfg = config.Config(handoff_dir=str(self.dir / "notes"), state_dir=str(self.dir / "state"))
        self.store = sessions.SessionStore.from_config(self.cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def repo(self, *parts, git_file=False):
        """A folder that is a git repository (a `.git` folder, or a `.git` file as in a worktree)."""
        path = self.dir.joinpath(*parts)
        path.mkdir(parents=True, exist_ok=True)
        if git_file:
            (path / ".git").write_text("gitdir: /elsewhere\n")
        else:
            (path / ".git").mkdir(exist_ok=True)
        return path

    def folder(self, *parts):
        path = self.dir.joinpath(*parts)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def prompt(self, cwd, text="hello", session="s-1"):
        event = {"session_id": session, "cwd": str(cwd), "prompt": text, "transcript_path": ""}
        return meter_hook.run(event, self.cfg)


class Anchor(SessionsBase):
    def test_git_root_of_a_subfolder(self):
        repo = self.repo("a")
        self.assertEqual(sessions.git_root(str(self.folder("a", "src", "deep"))), str(repo))

    def test_git_file_counts_as_a_repository(self):
        repo = self.repo("wt", git_file=True)
        self.assertEqual(sessions.anchor_for(str(repo / ".")), str(repo))

    def test_outside_a_repository_the_anchor_is_the_folder(self):
        plain = self.folder("plain", "x")
        self.assertEqual(sessions.git_root(str(plain)), "")
        self.assertEqual(sessions.anchor_for(str(plain)), str(plain))

    def test_relative_or_empty_cwd_has_no_root(self):
        self.assertEqual(sessions.git_root("relative/path"), "")
        self.assertEqual(sessions.anchor_for(""), "")


class CwdDrift(SessionsBase):
    """Session 365aabc9 on 2026-12-07 moved through 8 working directories in one session."""

    def setUp(self):
        super().setUp()
        self.yserver = self.repo("yserver")
        self.lab = self.repo("yserver", "lab", "yserver-lab")
        self.cwds = [
            self.yserver,
            self.lab,
            self.folder("yserver", "lab", "yserver-lab", "runbook", "supply-chain"),
            self.repo("yserver", "yllm-gateway"),
            self.repo("yserver", "yserver-platform"),
            self.folder("scratchpad"),
            self.folder("yserver", "lab", "yserver-lab", "docs"),
            self.repo("dev-tools", "context-handoff"),
        ]

    def test_anchor_stays_with_the_first_cwd_and_every_root_is_recorded(self):
        for i, cwd in enumerate(self.cwds):
            self.prompt(cwd, f"prompt {i}")
        meta = self.store.meta("s-1")
        self.assertEqual(meta["anchor"], str(self.yserver))
        self.assertEqual(meta["first_cwd"], str(self.yserver))
        expected = list(dict.fromkeys(sessions.anchor_for(str(cwd)) for cwd in self.cwds))
        self.assertEqual(meta["roots"], expected)
        self.assertEqual(len(expected), 6)  # supply-chain and docs are inside yserver-lab

    def test_every_drifted_folder_finds_the_session(self):
        for i, cwd in enumerate(self.cwds):
            self.prompt(cwd, f"prompt {i}")
        for cwd in self.cwds:
            rec = self.store.find(str(cwd))
            self.assertIsNotNone(rec, cwd)
            self.assertEqual(rec["session"], "s-1")

    def test_an_unrelated_folder_finds_nothing(self):
        self.prompt(self.cwds[0])
        self.assertIsNone(self.store.find(str(self.repo("other"))))

    def test_all_prompts_are_logged_verbatim_in_order(self):
        texts = [f"prompt {i}\r\n  with  spaces ✓ «{i}»\u2028end\x85" for i in range(len(self.cwds))]
        for cwd, text in zip(self.cwds, texts):
            self.prompt(cwd, text)
        logged = self.store.prompts("s-1")
        self.assertEqual([r["prompt"] for r in logged], texts)
        self.assertEqual([r["cwd"] for r in logged], [str(c) for c in self.cwds])
        self.assertTrue(all(r["kind"] == "user" for r in logged))


class PromptLog(SessionsBase):
    def test_files_are_private(self):
        self.prompt(self.repo("p"), "secret-ish paste")
        log = self.store.path("s-1", sessions.PROMPTS)
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.store.path("s-1", sessions.META).stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.store.dir("s-1").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.store.index_file.stat().st_mode), 0o600)

    def test_existing_log_with_wider_mode_is_narrowed(self):
        self.prompt(self.repo("p"), "one")
        log = self.store.path("s-1", sessions.PROMPTS)
        os.chmod(log, 0o644)
        self.prompt(self.repo("p"), "two")
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)

    def test_background_task_reports_are_logged_as_tasks(self):
        self.prompt(self.repo("p"), "<task-notification>\n<task-id>abc</task-id>")
        self.prompt(self.repo("p"), "real prompt")
        self.assertEqual([r["kind"] for r in self.store.prompts("s-1")], ["task", "user"])

    def test_log_is_append_only_and_survives_a_missing_transcript(self):
        for text in ("a", "b", "c"):
            self.assertIsNone(self.prompt(self.repo("p"), text))
        self.assertEqual([r["prompt"] for r in self.store.prompts("s-1")], ["a", "b", "c"])

    def test_odd_session_id_gets_a_hashed_folder(self):
        self.prompt(self.repo("p"), "x", session="../../etc/passwd")
        folder = self.store.dir("../../etc/passwd")
        self.assertTrue(folder.name.startswith("h-"))
        self.assertEqual(folder.parent, self.dir / "state" / sessions.SESSIONS)
        self.assertTrue((folder / sessions.PROMPTS).is_file())

    def test_no_session_id_logs_nothing(self):
        self.prompt(self.repo("p"), "x", session="")
        self.assertFalse((self.dir / "state" / sessions.SESSIONS).exists())

    def test_read_only_state_folder_never_breaks_the_hook(self):
        state = self.dir / "state"
        state.mkdir()
        os.chmod(state, 0o500)
        try:
            self.assertIsNone(self.prompt(self.repo("p"), "x"))
        finally:
            os.chmod(state, 0o700)


class Index(SessionsBase):
    def test_find_filters_kind_age_and_own_session(self):
        cwd = self.repo("r")
        self.prompt(cwd, session="old")
        self.prompt(cwd, session="new")
        self.assertEqual(self.store.find(str(cwd))["session"], "new")
        self.assertEqual(self.store.find(str(cwd), exclude="new")["session"], "old")
        self.assertIsNone(self.store.find(str(cwd), kinds=("note",)))
        self.assertIsNone(self.store.find(str(cwd), since=time.time() + 60))

    def test_damaged_index_lines_are_skipped(self):
        cwd = self.repo("r")
        self.prompt(cwd)
        with open(self.store.index_file, "a") as f:
            f.write("not json\n[1, 2]\n")
        self.assertEqual(self.store.find(str(cwd))["session"], "s-1")

    def test_one_index_record_per_new_root(self):
        cwd = self.repo("r")
        for _ in range(3):
            self.prompt(cwd)
        self.prompt(self.repo("q"))
        kinds = [json.loads(line)["kind"] for line in self.store.index_file.read_text().splitlines()]
        self.assertEqual(kinds, ["session", "session"])


if __name__ == "__main__":
    unittest.main()
