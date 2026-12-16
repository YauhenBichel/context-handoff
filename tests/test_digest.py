"""digest: the "where we are" lines, from a fake local model or from rules, cached, never in a hot hook."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from context_handoff import config, digest, judge, record, sessions  # noqa: E402
from context_handoff.handlers import stop  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FAKE_KEY = "sk" + "-" + "f" * 24  # made up, built at run time so no scanner mistakes it for a real one
FAKE_GH = "gh" + "p_" + "0" * 36
ANSWER = "Task: move the exporter to the new queue\nNext: run the exporter tests\nOwed by owner: nothing"


def user(text, cwd, ts="2026-12-07T10:00:00Z"):
    return {"type": "user", "cwd": cwd, "gitBranch": "feat/q", "timestamp": ts,
            "message": {"role": "user", "content": text}}


def assistant(text, cwd, msg_id="m1"):
    return {"type": "assistant", "cwd": cwd, "gitBranch": "feat/q", "timestamp": "2026-12-07T10:00:01Z",
            "message": {"id": msg_id, "model": "claude-opus-5-5", "content": [{"type": "text", "text": text}]}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.cfg = config.Config(handoff_dir=str(self.dir / "notes"), state_dir=str(self.dir / "state"),
                                 digest_url="http://127.0.0.1:9/v1/chat/completions")
        self.store = sessions.SessionStore.from_config(self.cfg)
        self.addCleanup(setattr, digest, "ASK", digest.ASK)
        self.addCleanup(setattr, judge, "TEMP_DIRS", judge.TEMP_DIRS)
        judge.TEMP_DIRS = ()
        self.addCleanup(setattr, judge, "GH_RUNNER", judge.GH_RUNNER)
        judge.GH_RUNNER = lambda repo, timeout: None
        self.prompts = []
        self.answer = ANSWER

    def tearDown(self):
        self.tmp.cleanup()

    def fake_model(self, answer=None):
        def ask(url, model, prompt, timeout):
            self.prompts.append((url, model, prompt, timeout))
            return self.answer if answer is None else answer
        digest.ASK = ask

    def note(self, n=2, compactions=0, **extra):
        messages = [{"ts": str(i), "text": f"Please move the exporter to the new queue, step {i}, and keep "
                                           f"the old API until the clients move."} for i in range(n)]
        return {"messages": messages, "compactions": compactions, "last_reply": "Done. Shall I open the PR?",
                "prs_open": [{"repo": "acme/app", "number": 4, "ci": "CI failing"}],
                "branches": [["/src/app", "feat/q"]], "running": [], **extra}


class Model(Base):
    def test_the_model_answer_is_used_and_cached(self):
        self.fake_model()
        got = digest.for_note(self.cfg, self.store, "s1", self.note())
        self.assertEqual(got, {"text": ANSWER, "source": "local model"})
        url, model, prompt, timeout = self.prompts[0]
        self.assertEqual((model, timeout), ("llm-harness/local", self.cfg.digest_timeout_s))
        self.assertIn("acme/app#4 CI failing", prompt)
        self.assertIn("app:feat/q", prompt)
        # the second note with the same messages comes from the cache, without a model call
        self.assertEqual(digest.for_note(self.cfg, self.store, "s1", self.note())["text"], ANSWER)
        self.assertEqual(len(self.prompts), 1)

    def test_a_busy_answer_falls_back_to_rules(self):
        self.fake_model("[busy] no answer started within 30 s")
        got = digest.for_note(self.cfg, self.store, "s1", self.note())
        self.assertEqual(got["source"], "rules")
        self.assertIn("Task: Please move the exporter to the new queue, step 1", got["text"])
        self.assertIn("Owed by owner: Done. Shall I open the PR?", got["text"])

    def test_an_offline_model_falls_back_to_rules(self):
        self.fake_model("")
        digest.ASK = lambda *a: None
        self.assertEqual(digest.for_note(self.cfg, self.store, "s1", self.note())["source"], "rules")

    def test_off_by_default_and_never_called(self):
        self.fake_model()
        cfg = config.Config(state_dir=str(self.dir / "state"))
        self.assertEqual(digest.for_note(cfg, self.store, "s1", self.note())["source"], "rules")
        self.assertEqual(self.prompts, [])

    def test_not_live_uses_a_stale_cache_of_the_same_segment_and_says_so(self):
        self.fake_model()
        digest.for_note(self.cfg, self.store, "s1", self.note(n=2))
        got = digest.for_note(self.cfg, self.store, "s1", self.note(n=5), live=False)
        self.assertEqual(got, {"text": ANSWER, "source": "local model, 3 messages ago"})
        # after another compaction the old digest is about another segment: rules
        got = digest.for_note(self.cfg, self.store, "s1", self.note(n=1, compactions=1), live=False)
        self.assertEqual(got["source"], "rules")

    def test_secret_like_lines_never_reach_the_model_or_the_note(self):
        self.answer = ANSWER + "\nthe key is " + FAKE_KEY
        self.fake_model()
        note = self.note()
        note["messages"].append({"ts": "9", "text": "use " + FAKE_GH + " now"})
        got = digest.for_note(self.cfg, self.store, "s1", note)
        self.assertNotIn(FAKE_GH, self.prompts[0][2])
        self.assertNotIn(FAKE_KEY, got["text"])
        self.assertIn("Next: run the exporter tests", got["text"])

    def test_the_answer_is_short(self):
        self.answer = "\n".join(f"Line {i} " + "w" * 300 for i in range(10))
        self.fake_model()
        text = digest.for_note(self.cfg, self.store, "s1", self.note())["text"]
        self.assertLessEqual(len(text), digest.MAX_CHARS)
        self.assertLessEqual(len(text.splitlines()), 5)


class Due(Base):
    def log(self, n):
        self.store.dir("s1").mkdir(parents=True, exist_ok=True)
        self.store.path("s1", sessions.PROMPTS).write_text("x" * n)
        return digest.prompt_log_size(self.store, "s1")

    def test_due_only_with_new_messages_not_too_often_and_not_twice(self):
        size = self.log(10)
        self.assertTrue(digest.due(self.cfg, self.store, "s1", size, now=10_000))
        self.fake_model()
        digest.save(self.store, "s1", self.note(), ANSWER)
        self.assertFalse(digest.due(self.cfg, self.store, "s1", size, now=10_000))  # nothing new
        bigger = self.log(20)
        self.assertFalse(digest.due(self.cfg, self.store, "s1", bigger))  # too soon
        later = digest.load(self.store, "s1")["ts"] + self.cfg.digest_every_min * 60 + 1
        self.assertTrue(digest.due(self.cfg, self.store, "s1", bigger, now=later))
        lock = self.store.path("s1", digest.LOCK)
        lock.write_text("1")
        os.utime(lock, (later - 10, later - 10))  # one started 10 s ago is still running
        self.assertFalse(digest.due(self.cfg, self.store, "s1", bigger, now=later))
        os.utime(lock, (later - digest.LOCK_S - 1,) * 2)  # one that died long ago does not block
        self.assertTrue(digest.due(self.cfg, self.store, "s1", bigger, now=later))

    def test_never_due_when_off(self):
        cfg = config.Config(state_dir=str(self.dir / "state"))
        self.assertFalse(digest.due(cfg, self.store, "s1", self.log(10)))

    def test_stop_hook_starts_the_background_pass_only_when_due(self):
        started = []
        self.addCleanup(setattr, digest, "start_background", digest.start_background)
        digest.start_background = lambda store, session, transcript: started.append((session, transcript))
        event = {"session_id": "s1", "cwd": str(self.dir), "transcript_path": "/x/t.jsonl"}
        stop.run(event, config.Config(state_dir=str(self.dir / "state")))  # model off
        self.assertEqual(started, [])
        self.log(10)
        stop.run(event, self.cfg)
        self.assertEqual(started, [("s1", "/x/t.jsonl")])


class Background(Base):
    def transcript(self):
        cwd = str(self.dir)
        path = self.dir / "t.jsonl"
        rows = [user("Please move the exporter to the new queue and keep the old API until the clients move.",
                     cwd), assistant("Moved. Shall I open the PR?", cwd), user("yes", cwd, "2026-12-07T10:01:00Z")]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return str(path)

    def test_the_background_pass_caches_the_answer_and_a_note_then_uses_it(self):
        self.fake_model()
        transcript = self.transcript()
        self.store.open("s1", str(self.dir), transcript)
        self.store.path("s1", digest.LOCK).write_text("1")
        self.assertEqual(digest.background(self.cfg, "s1", transcript), ANSWER)
        self.assertFalse(self.store.path("s1", digest.LOCK).exists())
        self.prompts.clear()
        record.write_note(self.cfg, "s1", str(self.dir), transcript, "test", git=False)
        note = record.load_note(self.cfg, "s1")
        self.assertEqual(note["digest"], {"text": ANSWER, "source": "local model"})
        self.assertEqual(self.prompts, [])  # the cache covered the messages
        self.assertIn("Where we are (local model):\nTask: move the exporter", record.injection(note))
        self.assertIn('(answering: "Moved. Shall I open the PR?")\nyes', record.injection(note))

    def test_the_cli_command_never_fails(self):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.dir), "CONTEXT_HANDOFF_STATE_DIR": str(self.dir / "state"),
               "CONTEXT_HANDOFF_DIGEST_URL": "http://127.0.0.1:9/v1/chat/completions",
               "CONTEXT_HANDOFF_CONFIG": str(self.dir / "none.json")}
        out = subprocess.run([sys.executable, str(ROOT / "bin" / "context-handoff"), "digest", "s1", "/nope.jsonl"],
                             capture_output=True, text=True, env=env, timeout=60, check=False)
        self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
    unittest.main()
