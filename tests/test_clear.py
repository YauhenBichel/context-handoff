import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from context_handoff import config, judge, notes, pairing, record, sessions
from context_handoff.handlers import end, resume

ROOT = Path(__file__).resolve().parents[1]


def user(text, cwd, ts="2026-12-07T10:00:00Z"):
    return {"type": "user", "cwd": cwd, "gitBranch": "main", "timestamp": ts,
            "message": {"role": "user", "content": text}}


def background(use_id, cwd, what):
    return [
        {"type": "assistant", "cwd": cwd, "message": {"id": use_id, "content": [
            {"type": "tool_use", "id": use_id, "name": "Agent",
             "input": {"description": what, "run_in_background": True}}]}},
        {"type": "user", "cwd": cwd, "toolUseResult": {"agentId": "a-" + use_id, "outputFile": "/o"},
         "message": {"content": [{"type": "tool_result", "tool_use_id": use_id}]}},
    ]


class ClearBase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, judge, "TEMP_DIRS", judge.TEMP_DIRS)
        judge.TEMP_DIRS = ()  # these tests' repos live in temp dirs (under /tmp on Linux)
        self.addCleanup(setattr, judge, "GH_RUNNER", judge.GH_RUNNER)
        judge.GH_RUNNER = lambda repo, timeout: None  # never the real gh: offline
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.cfg = config.Config(handoff_dir=str(self.dir / "notes"), state_dir=str(self.dir / "state"))
        self.cfg.recall_fresh = False  # these tests are about the pointer and /clear; test_recall.py covers it
        self.cfg.notes.mkdir()
        self.store = sessions.SessionStore.from_config(self.cfg)
        self.a = self.repo("repo-a")
        self.b = self.repo("repo-b")

    def tearDown(self):
        self.tmp.cleanup()

    def repo(self, name):
        path = self.dir / name
        (path / ".git").mkdir(parents=True)
        return str(path)

    def transcript(self, name, *records):
        path = self.dir / f"{name}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return str(path)

    def old_session(self, sid="old", cwd=None, reason="clear", pid=4242):
        cwd = cwd or self.a
        records = [user("build the thing, keep the API stable", cwd)] + background("t1", cwd, "long job")
        path = self.transcript(sid, *records)
        self.store.open(sid, self.a, path)  # the session started in repo-a
        with mock.patch.object(pairing, "claude_pid", return_value=pid):
            end.run({"session_id": sid, "cwd": cwd, "transcript_path": path, "reason": reason}, self.cfg)
        return path

    def start(self, source="clear", sid="new", cwd=None, pid=4242, transcript=""):
        event = {"session_id": sid, "cwd": cwd or self.a, "source": source, "transcript_path": transcript}
        with mock.patch.object(pairing, "claude_pid", return_value=pid):
            return resume.run(event, self.cfg)


class ProcessId(unittest.TestCase):
    def chain(self, table):
        return lambda pid: table.get(pid)

    def test_nearest_claude_ancestor(self):
        ps = self.chain({10: (9, "/bin/sh -c python3 hook"),
                         9: (8, "/Users/x/.vscode/extensions/anthropic.claude-code/native-binary/claude"),
                         8: (1, "/Applications/Code")})
        self.assertEqual(pairing.claude_pid(ps, start=10), 9)

    def test_node_running_the_npm_package(self):
        npm = "node /usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"
        ps = self.chain({10: (9, "zsh"), 9: (1, npm)})
        self.assertEqual(pairing.claude_pid(ps, start=10), 9)

    def test_no_claude_or_no_ps(self):
        self.assertIsNone(pairing.claude_pid(self.chain({10: (9, "zsh"), 9: (1, "launchd")}), start=10))
        self.assertIsNone(pairing.claude_pid(lambda pid: None, start=10))
        # gives up after a few hops
        self.assertIsNone(pairing.claude_pid(lambda pid: (pid + 1, "zsh"), start=10))

    def test_names_that_only_look_like_claude(self):
        self.assertFalse(pairing.is_claude("/usr/bin/claude-helper"))
        self.assertFalse(pairing.is_claude("python3 claude.py"))
        self.assertTrue(pairing.is_claude("claude --resume"))

    def test_live_ancestor_matches_claude_codes_own_session_file(self):
        pid = pairing.claude_pid()
        if pid is None:
            self.skipTest("not running under Claude Code")
        info = Path.home() / ".claude" / "sessions" / f"{pid}.json"
        if not info.is_file():
            self.skipTest("this Claude Code keeps no session file per process")
        self.assertEqual(json.loads(info.read_text())["pid"], pid)


class SessionEnd(ClearBase):
    def test_clear_writes_the_note_and_a_marker(self):
        self.old_session()
        self.assertTrue(self.store.path("old", record.NOTE_MD).is_file())
        marker = json.loads((self.dir / "state" / pairing.PENDING / "pid-4242.json").read_text())
        got = (marker["old_session"], marker["anchor"], marker["claude_pid"])
        self.assertEqual(got, ("old", self.a, 4242))

    def test_exit_writes_the_note_but_no_marker(self):
        self.old_session(reason="prompt_input_exit")
        self.assertTrue(self.store.path("old", record.NOTE_MD).is_file())
        self.assertFalse((self.dir / "state" / pairing.PENDING).exists())

    def test_other_reasons_do_nothing(self):
        self.assertIsNone(end.run({"session_id": "x", "reason": "other"}, self.cfg))
        self.assertFalse(self.store.dir("x").exists())

    def test_hooks_json_wires_session_end(self):
        hooks = json.loads((ROOT / "hooks/hooks.json").read_text())["hooks"]
        self.assertIn(" end", hooks["SessionEnd"][0]["hooks"][0]["command"])


class AfterClear(ClearBase):
    def context(self, out):
        return out["hookSpecificOutput"]["additionalContext"]

    def test_paired_by_process_even_after_cwd_drift(self):
        self.old_session(cwd=self.b)  # /clear typed while the old session was in repo-b
        out = self.start(cwd=self.b)
        ctx = self.context(out)
        self.assertTrue(ctx.startswith(resume.CLEAR_PREAMBLE))
        self.assertIn("build the thing, keep the API stable", ctx)
        self.assertIn("long job", ctx)
        self.assertIn("(process)", out["systemMessage"])
        self.assertNotIn("initialUserMessage", out["hookSpecificOutput"])
        self.assertEqual(self.store.meta("new")["derived_from"],
                         {"session": "old", "via": "clear", "matched_by": "process"})
        self.assertEqual(list((self.dir / "state" / pairing.PENDING).iterdir()), [])
        self.assertIsNone(self.start(source="startup", sid="later"))  # loaded: no pointer to it any more

    def test_paired_by_the_transcripts_derived_from_record(self):
        self.old_session()
        derived = {"type": "derived-from", "sessionId": "new",
                   "sessions": [{"type": "claude_code_session", "id": "old", "via": "clear"}]}
        out = self.start(pid=999, cwd=self.b, transcript=self.transcript("new", derived))
        self.assertIn("(transcript)", out["systemMessage"])

    def test_paired_by_anchor_inside_two_minutes(self):
        self.old_session(pid=None)
        self.assertIn("(anchor)", self.start(pid=None)["systemMessage"])

    def test_not_paired_by_anchor_after_two_minutes_or_elsewhere(self):
        self.old_session(pid=None)
        self.assertIsNone(self.start(pid=None, cwd=self.b))
        marker = next((self.dir / "state" / pairing.PENDING).iterdir())
        data = json.loads(marker.read_text())
        data["ts"] -= pairing.ANCHOR_WINDOW_S + 5
        marker.write_text(json.dumps(data))
        self.assertIsNone(self.start(pid=None))

    def test_another_process_marker_is_not_taken(self):
        self.old_session(pid=111)
        self.assertIsNone(self.start(pid=222, cwd=self.b))
        self.assertTrue((self.dir / "state" / pairing.PENDING / "pid-111.json").exists())

    def test_stale_markers_are_deleted(self):
        pairing.write_marker(self.cfg.state, "ancient", self.a, 7, now=time.time() - 2 * pairing.STALE_S)
        self.assertIsNone(self.start(pid=7, cwd=self.b))
        self.assertEqual(list((self.dir / "state" / pairing.PENDING).iterdir()), [])

    def test_without_a_session_note_the_old_handoff_note_loads(self):
        name = f"repo-a-{notes.cwd_key(self.a)}-20261207-100000-abcdef.md"
        (self.cfg.notes / name).write_text("# legacy note\n")
        out = self.start()
        self.assertIn("# legacy note", self.context(out))
        self.assertNotIn("initialUserMessage", out["hookSpecificOutput"])


class Pointer(ClearBase):
    def test_new_window_gets_one_line_once(self):
        self.old_session(reason="prompt_input_exit")
        out = self.start(source="startup", cwd=str(Path(self.a) / "src"))
        line = out["systemMessage"]
        self.assertTrue(line.startswith(f"[context-handoff] Unfinished session for {self.a} from "))
        self.assertIn(str(self.store.path("old", record.NOTE_MD)), line)
        self.assertIn("1 background task(s) were running", line)
        ctx = self.context(out)
        self.assertNotIn("\n", ctx)
        self.assertNotIn("build the thing", ctx)  # a pointer, never the note
        self.assertIsNone(self.start(source="startup", sid="third"))

    def test_resume_gets_a_pointer_too(self):
        self.old_session(reason="logout")
        self.assertIn("Unfinished session", self.start(source="resume")["systemMessage"])

    def test_unrelated_folder_own_session_and_old_notes_get_nothing(self):
        self.old_session(reason="prompt_input_exit")
        self.assertIsNone(self.start(source="startup", cwd=self.repo("other")))
        self.assertIsNone(self.start(source="startup", sid="old"))
        self.cfg.max_age_min = 1
        with mock.patch("time.time", return_value=time.time() + 3600):
            self.assertIsNone(self.start(source="startup"))

    def test_any_root_the_session_touched_finds_it(self):
        self.old_session(cwd=self.b, reason="prompt_input_exit")
        self.assertIn(self.a, self.start(source="startup", cwd=self.b)["systemMessage"])

    def context(self, out):
        return out["hookSpecificOutput"]["additionalContext"]


if __name__ == "__main__":
    unittest.main()
