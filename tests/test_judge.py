"""judge: which git roots, pull requests and owner messages the resume note shows, and why."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from context_handoff import config, judge, record  # noqa: E402
from context_handoff.handlers import compact  # noqa: E402


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@example.test", "HOME": "/nonexistent", "PATH": "/usr/bin:/bin"})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.cfg = config.Config(handoff_dir=str(self.dir / "notes"), state_dir=str(self.dir / "state"))
        self.addCleanup(setattr, judge, "TEMP_DIRS", judge.TEMP_DIRS)
        judge.TEMP_DIRS = ()
        self.addCleanup(setattr, judge, "GH_RUNNER", judge.GH_RUNNER)
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def gh(self, rows_by_repo):
        def run(repo, timeout):
            self.calls.append((repo, timeout))
            rows = rows_by_repo.get(repo)
            return None if rows is None else list(rows)
        judge.GH_RUNNER = run


class Scratch(Base):
    def test_temp_dirs_scratchpads_and_plugin_folders_are_scratch(self):
        judge.TEMP_DIRS = ("/tmp", "/private/tmp", "/var/tmp")
        for path in ("/tmp", "/tmp/x", "/private/tmp/claude-501/proj/abc/scratchpad",
                     "/var/folders/zz/T/claude-1000/x", str(self.cfg.notes / "a"), str(self.cfg.state), ""):
            self.assertTrue(judge.is_scratch(path, self.cfg), path)
        for path in ("/home/dev/src/app", "/tmpfoo/app", "/Users/dev/claude-code"):
            self.assertFalse(judge.is_scratch(path, self.cfg), path)

    def test_scratch_dirs_setting_adds_folders(self):
        cfg = config.Config(scratch_dirs="/work/sandbox, ~/throwaway")
        self.assertTrue(judge.is_scratch("/work/sandbox/x", cfg))
        self.assertTrue(judge.is_scratch(str(Path("~/throwaway/y").expanduser()), cfg))
        self.assertFalse(judge.is_scratch("/work/real", cfg))


class Branches(Base):
    def pick(self, branches, edited=(), status=None, existing=lambda root: None, git=True):
        return judge.pick_branches(self.cfg, branches, list(edited), status or {}, git, existing)

    def test_scratch_and_detached_roots_are_hidden_and_counted(self):
        judge.TEMP_DIRS = ("/tmp",)
        kept, hidden = self.pick([["/tmp/a", "feat"], ["/src/app", "HEAD"], ["/src/app", "feat/x"]])
        self.assertEqual(kept, [["/src/app", "feat/x"]])
        self.assertEqual(hidden, {"scratch": 1, "detached": 1})

    def test_gone_and_only_read_branches_are_hidden(self):
        repo = self.dir / "repo"
        (repo / ".git").mkdir(parents=True)
        root = str(repo)
        kept, hidden = self.pick([[root, "old"], [root, "main"], [root, "feat"]],
                                 existing=lambda r: {"main", "feat"})
        self.assertEqual(kept, [[root, "feat"]])
        self.assertEqual(hidden, {"gone": 1, "only read": 1})

    def test_a_default_branch_stays_when_edited_or_dirty(self):
        repo = self.dir / "repo"
        (repo / ".git").mkdir(parents=True)
        root = str(repo)
        kept, _ = self.pick([[root, "main"]], edited=[root + "/a.py"], existing=lambda r: {"main"})
        self.assertEqual(kept, [[root, "main"]])
        kept, _ = self.pick([[root, "main"]], status={root: ["## main", " M a.py"]}, existing=lambda r: {"main"})
        self.assertEqual(kept, [[root, "main"]])

    def test_edited_roots_come_first(self):
        kept, _ = self.pick([["/src/a", "x"], ["/src/b", "y"]], edited=["/src/b/f.py"], git=False)
        self.assertEqual(kept, [["/src/b", "y"], ["/src/a", "x"]])

    def test_real_git_repo(self):
        repo = self.dir / "real"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "commit", "-q", "--allow-empty", "-m", "init")
        git(repo, "branch", "feat/y")
        self.assertEqual(judge.local_branches(str(repo)), {"main", "feat/y"})


class HiddenLine(unittest.TestCase):
    def test_says_what_was_hidden(self):
        self.assertEqual(judge.hidden_line("open pull requests", 3, {"merged": 12, "closed": 1}),
                         "3 open pull requests (12 merged, 1 closed hidden)")
        self.assertEqual(judge.hidden_line("branches in play", 2, {}), "2 branches in play")


def pr(n, repo="acme/app", ts=None):
    return {"repo": repo, "number": n, "url": f"https://example.test/{repo}/pull/{n}",
            "ts": ts or f"2026-12-01T10:{n % 60:02d}:00Z"}


class PullRequests(Base):
    ROWS = [
        {"number": 1, "state": "MERGED", "isDraft": False, "statusCheckRollup": []},
        {"number": 2, "state": "OPEN", "isDraft": False,
         "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}]},
        {"number": 3, "state": "OPEN", "isDraft": True,
         "statusCheckRollup": [{"status": "IN_PROGRESS", "conclusion": ""}]},
        {"number": 4, "state": "CLOSED", "isDraft": False, "statusCheckRollup": None},
    ]

    def test_open_ones_are_shown_with_state_and_the_rest_counted(self):
        self.gh({"acme/app": self.ROWS})
        prs = [pr(1), pr(2), pr(3), pr(4)]
        states = judge.pr_states(self.cfg, prs, now=1000.0)
        shown, hidden = judge.pick_prs(prs, states)
        self.assertEqual([p["number"] for p in shown], [3, 2])
        self.assertEqual(hidden, {"merged": 1, "closed": 1})
        self.assertEqual(judge.pr_text(shown[1]), "acme/app#2 (open, CI failing) https://example.test/acme/app/pull/2")
        self.assertIn("(draft, CI running)", judge.pr_text(shown[0]))

    def test_the_cache_saves_a_second_lookup(self):
        self.gh({"acme/app": self.ROWS})
        judge.pr_states(self.cfg, [pr(2)], now=1000.0)
        judge.pr_states(self.cfg, [pr(2)], now=1000.0 + judge.PR_TTL_S - 1)
        self.assertEqual(len(self.calls), 1)
        judge.pr_states(self.cfg, [pr(2)], now=1000.0 + judge.PR_TTL_S + 1)
        self.assertEqual(len(self.calls), 2)
        self.assertLessEqual(self.calls[0][1], judge.GH_TIMEOUT_S)

    def test_offline_uses_an_old_cache_and_marks_it(self):
        self.gh({"acme/app": self.ROWS})
        judge.pr_states(self.cfg, [pr(2)], now=1000.0)
        self.gh({})  # offline now
        states = judge.pr_states(self.cfg, [pr(2)], now=1000.0 + 86400)
        shown, _ = judge.pick_prs([pr(2)], states)
        self.assertEqual(shown[0]["state"], "OPEN")
        self.assertIn("(open, CI failing, cached)", judge.pr_text(shown[0]))

    def test_offline_without_a_cache_shows_only_the_newest_few(self):
        self.gh({})
        prs = [pr(n) for n in range(1, 9)]
        shown, hidden = judge.pick_prs(prs, judge.pr_states(self.cfg, prs, now=1000.0))
        self.assertEqual([p["number"] for p in shown], [8, 7, 6])
        self.assertEqual(hidden, {"state unknown": 5})
        self.assertIn("(state unknown)", judge.pr_text(shown[0]))

    def test_pr_state_off_never_calls_gh(self):
        self.gh({"acme/app": self.ROWS})
        cfg = config.Config(state_dir=str(self.dir / "state"), pr_state=False)
        judge.pr_states(cfg, [pr(2)], now=1000.0)
        self.assertEqual(self.calls, [])

    def test_only_a_few_repositories_are_asked(self):
        self.gh({})
        prs = [pr(1, repo=f"acme/r{i}", ts=f"2026-12-01T10:{i:02d}:00Z") for i in range(judge.GH_REPOS + 3)]
        judge.pr_states(self.cfg, prs, now=1000.0)
        self.assertEqual(len(self.calls), judge.GH_REPOS)
        self.assertEqual(self.calls[0][0], f"acme/r{judge.GH_REPOS + 2}")  # newest first

    def test_ci_of(self):
        self.assertEqual(judge.ci_of(None), "no CI")
        self.assertEqual(judge.ci_of([{"status": "COMPLETED", "conclusion": "SUCCESS"}]), "CI passing")
        self.assertEqual(judge.ci_of([{"state": "PENDING"}]), "CI running")
        self.assertEqual(judge.ci_of([{"state": "SUCCESS"}, {"state": "ERROR"}]), "CI failing")


class Messages(unittest.TestCase):
    def test_newest_five_verbatim_and_explained(self):
        messages = [{"ts": str(i), "text": f"message number {i} " + "z" * 100} for i in range(12)]
        picked, why = judge.pick_messages(messages, 5)
        self.assertEqual([m["ts"] for m in picked], ["11", "10", "9", "8", "7"])
        self.assertEqual(picked[0]["text"], messages[11]["text"])
        self.assertEqual(why, "5 of 12 owner messages, newest first (7 older ones in the full note)")

    def test_repeated_messages_count_once(self):
        picked, _ = judge.pick_messages([{"text": "go on"}, {"text": "go on"}, {"text": "go on"}], 5)
        self.assertEqual(len(picked), 1)

    def test_terse_messages_keep_the_task_they_belong_to(self):
        task = {"ts": "0", "text": "Please migrate the exporter to the new queue and keep the old API working"
                                   " until the clients move."}
        messages = [task] + [{"ts": str(i), "text": t} for i, t in enumerate(["yes", "ok", "go", "2", "do it"], 1)]
        picked, why = judge.pick_messages(messages, 5)
        self.assertEqual(len(picked), 5)
        self.assertEqual(picked[-1]["ts"], "0")
        self.assertTrue(picked[-1]["task"])
        self.assertIn("the newest longer one kept as the task in progress", why)

    def test_reply_context_is_the_end_of_the_reply_on_one_line(self):
        self.assertEqual(judge.reply_context("Shall I\nopen the PR?"), "Shall I open the PR?")
        long = judge.reply_context("a" * 500 + " Merge it now?")
        self.assertEqual(len(long), judge.REPLY_CONTEXT)
        self.assertTrue(long.endswith("Merge it now?"))

    def test_cap_zero_shows_none(self):
        self.assertEqual(judge.pick_messages([{"text": "x"}], 0), ([], ""))


class Injection(unittest.TestCase):
    def note(self, **extra):
        return {"session": "s1", "anchor": "/a", "ts": "t", "reason": "r", "note": "/n/note.md",
                "prompts": "/n/prompts.jsonl", "prs": [], "branches": [], "running": [], "messages": [],
                **extra}

    def test_a_new_note_lists_open_prs_and_what_it_hid(self):
        text = record.injection(self.note(
            prs_open=[dict(pr(9), state="OPEN", ci="CI passing")], branches=[["/src/app", "feat/q"]],
            hidden={"prs": {"merged": 140}, "branches": {"scratch": 6, "detached": 2}},
            messages=[{"ts": "1", "text": "ok", "reply_to": "…Shall I open the PR?"}]))
        self.assertIn("1 open pull requests (140 merged hidden):", text)
        self.assertIn("acme/app#9 (open, CI passing)", text)
        self.assertIn("1 branches in play (6 scratch, 2 detached hidden):", text)
        self.assertIn('(answering: "…Shall I open the PR?")\nok', text)
        self.assertNotIn("earlier ones", text)

    def test_no_pr_section_when_there_were_none(self):
        text = record.injection(self.note(prs_open=[], hidden={"prs": {}, "branches": {}}))
        self.assertNotIn("pull requests", text)

    def test_an_old_note_drops_head_branches(self):
        text = record.injection(self.note(branches=[["/src/app", "HEAD"], ["/src/app", "feat"]]))
        self.assertNotIn("on HEAD", text)
        self.assertIn("/src/app on feat", text)

    def test_messages_cap_is_a_setting(self):
        messages = [{"ts": str(i), "text": f"m{i}"} for i in range(9)]
        self.assertIn("2 of 9 owner messages", record.injection(self.note(messages=messages), messages_cap=2))


class CompactionInstructions(unittest.TestCase):
    def test_asks_for_a_hard_cap_of_about_8_kb(self):
        self.assertIn("Hard limit: about 8 KB", compact.INSTRUCTIONS)
        self.assertIn("Drop finished and merged work first", compact.INSTRUCTIONS)


class Settings(unittest.TestCase):
    def test_recall_fresh_has_an_off_switch(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            path.write_text(json.dumps({"recall_fresh": False, "inject_messages": 3}))
            cfg = config.load(path)
        self.assertFalse(cfg.recall_fresh)
        self.assertEqual(cfg.inject_messages, 3)
        self.assertEqual(config.Config().digest_url, "")  # the model is opt-in


if __name__ == "__main__":
    unittest.main()
