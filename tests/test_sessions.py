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
from context_handoff.handlers import resume  # noqa: E402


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


class Prune(SessionsBase):
    DAY = 86400

    def session_dir(self, session, age_days=0.0, files=("meta.json", "prompts.jsonl")):
        """A session folder whose every entry was last changed `age_days` ago."""
        path = self.store.dir(session)
        path.mkdir(parents=True, exist_ok=True)
        for name in files:
            (path / name).write_text("{}\n")
        self.age(path, age_days)
        return path

    def age(self, path, days):
        at = time.time() - days * self.DAY
        for item in [*path.rglob("*"), path]:
            os.utime(item, (at, at), follow_symlinks=False)

    def test_deletes_only_folders_idle_longer_than_the_setting(self):
        old = self.session_dir("old-1", 31)
        hashed = self.session_dir("bad id/x", 40)  # an unsafe id gets an h-<hash> folder name
        self.assertTrue(hashed.name.startswith("h-"))
        fresh = self.session_dir("fresh-1", 29)
        self.assertEqual(self.store.prune(30), 2)
        self.assertFalse(old.exists() or hashed.exists())
        self.assertTrue(fresh.exists())

    def test_one_fresh_file_keeps_the_folder(self):
        path = self.session_dir("busy-1", 60)
        (path / "prompts.jsonl").write_text("new\n")  # a prompt logged just now
        self.assertEqual(self.store.prune(30), 0)
        nested = self.session_dir("nested-1", 60)
        (nested / "sub").mkdir()
        (nested / "sub" / "f").write_text("x")
        self.age(nested, 60)
        os.utime(nested / "sub" / "f")  # touched now, two levels down
        self.assertEqual(self.store.prune(30), 0)
        self.assertTrue(path.exists() and nested.exists())

    def test_keeps_symlinks_files_odd_names_and_the_keep_set(self):
        base = self.store.root / sessions.SESSIONS
        outside = self.folder("outside")
        (outside / "precious").write_text("x")
        self.age(outside, 90)
        link = base / "link-1"
        base.mkdir(parents=True, exist_ok=True)
        os.symlink(outside, link)
        stray = base / "stray-file"
        stray.write_text("x")
        odd = base / ".hidden"
        odd.mkdir()
        for p in (link, stray, odd):
            os.utime(p, (time.time() - 90 * self.DAY,) * 2, follow_symlinks=False)
        mine = self.session_dir("me-1", 90)
        self.assertEqual(self.store.prune(30, keep={"me-1"}), 0)
        self.assertTrue(link.is_symlink() and (outside / "precious").exists())
        self.assertTrue(stray.exists() and odd.exists() and mine.exists())

    def test_zero_turns_it_off_and_a_missing_folder_is_fine(self):
        self.assertEqual(config.Config().session_prune_days, 30)
        path = self.session_dir("old-1", 400)
        self.assertEqual(self.store.prune(0), 0)
        self.assertTrue(path.exists())
        self.assertEqual(sessions.SessionStore(self.dir / "nowhere").prune(30), 0)

    def test_resume_prunes_says_how_many_and_keeps_the_starting_session(self):
        repo = self.repo("proj")
        for name in ("old-1", "old-2"):
            self.session_dir(name, 31)
        mine = self.session_dir("me-1", 31)  # resumed after a month: its own folder stays
        out = resume.run({"session_id": "me-1", "cwd": str(repo), "source": "resume"}, self.cfg)
        self.assertEqual(
            out["systemMessage"],
            "[context-handoff] deleted 2 session folders idle more than 30 days "
            "(setting session_prune_days; 0 keeps all)",
        )
        self.assertTrue(mine.exists())
        self.assertFalse(self.store.dir("old-1").exists())
        self.session_dir("old-3", 31)
        out = resume.run({"session_id": "me-1", "cwd": str(repo), "source": "startup"}, self.cfg)
        self.assertIn("deleted 1 session folder idle", out["systemMessage"])
        self.assertIsNone(resume.run({"session_id": "me-1", "cwd": str(repo), "source": "startup"}, self.cfg))
        self.cfg.session_prune_days = 0
        self.session_dir("old-4", 31)
        self.assertIsNone(resume.run({"session_id": "me-1", "cwd": str(repo), "source": "startup"}, self.cfg))
        self.assertTrue(self.store.dir("old-4").exists())

    def test_the_line_joins_the_pointer_line(self):
        repo = self.repo("proj")
        self.store.open("prev-1", str(repo))
        note = self.store.path("prev-1", "note.md")
        note.write_text("# note\n")
        self.store.index_add("prev-1", self.store.meta("prev-1"), "note", note)
        self.session_dir("old-1", 31)
        out = resume.run({"session_id": "me-1", "cwd": str(repo), "source": "resume"}, self.cfg)
        self.assertIn("Unfinished session for", out["systemMessage"])
        self.assertTrue(out["systemMessage"].endswith(
            "; deleted 1 session folder idle more than 30 days (setting session_prune_days; 0 keeps all)"))

    def test_a_note_whose_folder_was_pruned_is_not_pointed_to(self):
        repo = self.repo("proj")
        self.store.open("prev-1", str(repo))
        note = self.store.path("prev-1", "note.md")
        note.write_text("# note\n")
        self.store.index_add("prev-1", self.store.meta("prev-1"), "note", note)
        self.assertIsNotNone(self.store.unfinished(str(repo)))
        self.age(self.store.dir("prev-1"), 31)
        self.assertEqual(self.store.prune(30), 1)
        self.assertIsNone(self.store.unfinished(str(repo)))
        self.assertIsNone(resume.run({"session_id": "me-1", "cwd": str(repo), "source": "resume"}, self.cfg))


if __name__ == "__main__":
    unittest.main()
