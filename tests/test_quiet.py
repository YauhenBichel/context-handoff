import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from context_handoff import adapters, config, record, sessions, statusline
from context_handoff.__main__ import main
from context_handoff.handlers import stop

ROOT = Path(__file__).resolve().parents[1]


def reply(read, msg_id="a"):
    return {"type": "assistant", "message": {"id": msg_id, "model": "claude-opus-5-5", "usage": {
        "input_tokens": 0, "cache_read_input_tokens": read, "output_tokens": 100}}}


class QuietBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.cfg = config.Config(handoff_dir=str(self.dir / "notes"), state_dir=str(self.dir / "state"))
        self.store = sessions.SessionStore.from_config(self.cfg)
        self.repo = self.dir / "repo"
        (self.repo / ".git").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def transcript(self, *records):
        path = self.dir / "t.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return str(path)


class Stop(QuietBase):
    def test_snapshot_is_kept_and_nothing_is_replied(self):
        tasks = [{"id": "b1", "description": "build", "status": "running"}, {"id": "x", "pad": "y" * 5000}]
        event = {"session_id": "s1", "cwd": str(self.repo), "background_tasks": tasks,
                 "last_assistant_message": "done", "stop_hook_active": False}
        self.assertIsNone(stop.run(event, self.cfg))
        snap = self.store.meta("s1")["stop"]
        self.assertEqual(snap["background_tasks"][0], tasks[0])
        self.assertIn("truncated", snap["background_tasks"][1])
        self.assertEqual(snap["last_assistant_message"], "done")

    def test_note_lists_the_stop_snapshot(self):
        stop.run({"session_id": "s1", "cwd": str(self.repo),
                  "background_tasks": [{"id": "b1", "description": "build"}]}, self.cfg)
        note = record.write_note(self.cfg, "s1", str(self.repo), "", "test", git=False)
        self.assertIn('"description": "build"', note.read_text())

    def test_odd_values_are_ignored(self):
        self.assertIsNone(stop.run({"session_id": 5}, self.cfg))
        self.assertIsNone(stop.run({"session_id": "s1", "background_tasks": "x",
                                    "last_assistant_message": 3}, self.cfg))
        self.assertEqual(self.store.meta("s1")["stop"]["background_tasks"], [])

    def test_hooks_json_wires_stop_and_every_hook_runs_a_python_command(self):
        hooks = json.loads((ROOT / "hooks/hooks.json").read_text())["hooks"]
        self.assertIn(" stop", hooks["Stop"][0]["hooks"][0]["command"])
        for entries in hooks.values():
            for entry in entries:
                for hook in entry["hooks"]:
                    self.assertTrue(hook["command"].startswith("python3 "), hook)


class StatusLine(QuietBase):
    def render(self, event):
        return statusline.render(json.dumps(event), self.cfg, adapters.get())

    def test_context_costs_and_note_time(self):
        path = self.transcript(reply(152_000))
        record.write_note(self.cfg, "s1", str(self.repo), path, "test", git=False)
        line = self.render({"session_id": "s1", "transcript_path": path})
        self.assertRegex(line, r"^ctx 152K · turn \$\d+\.\d\d · session \$\d+\.\d\d · note \d\d:\d\d$")

    def test_without_a_transcript_uses_claude_codes_cost(self):
        self.assertEqual(self.render({"cost": {"total_cost_usd": 1.5}}), "session $1.50")

    def test_bad_input_prints_an_empty_line(self):
        self.assertEqual(statusline.render("not json", self.cfg, adapters.get()), "")
        self.assertEqual(statusline.render("[1]", self.cfg, adapters.get()), "")

    def test_owners_own_status_line_comes_first(self):
        self.cfg.statusline_command = f"{sys.executable} -c \"print('owner line'); print('second')\""
        line = self.render({"cost": {"total_cost_usd": 2}})
        self.assertEqual(line, "owner line | session $2.00")

    def test_a_broken_or_slow_owner_command_is_left_out(self):
        slow = f"{sys.executable} -c 'import time; time.sleep(5)'"
        for command in ("/no/such/command", "'unbalanced", slow):
            self.cfg.statusline_command = command
            self.assertEqual(self.render({"cost": {"total_cost_usd": 2}}), "session $2.00", command)

    def test_cli_never_fails(self):
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.dir / "home")
        sys.stdin = io.StringIO("{")
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(main(["statusline"]), 0)
        finally:
            sys.stdin = sys.__stdin__
            os.environ["HOME"] = old_home or ""
        self.assertEqual(buf.getvalue(), "\n")


class HandoffCommand(unittest.TestCase):
    def test_does_not_dictate_the_reply_or_send_the_owner_to_clear(self):
        text = (ROOT / "commands/handoff.md").read_text()
        for gone in ("only two lines", "Run /clear", "type go", "60 lines"):
            self.assertNotIn(gone, text)


if __name__ == "__main__":
    unittest.main()
