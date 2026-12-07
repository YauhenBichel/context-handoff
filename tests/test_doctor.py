import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from context_handoff import config, doctor
from context_handoff.__main__ import main

# First draft of the Doctor class below came from llm-harness (local model); checked and extended by hand.


class Doctor(unittest.TestCase):
    def test_parse_window_int(self):
        self.assertEqual(doctor.parse_window(150000), 150000)

    def test_parse_window_k_suffix(self):
        self.assertEqual(doctor.parse_window("150k"), 150000)

    def test_parse_window_m_suffix(self):
        self.assertEqual(doctor.parse_window("1m"), 1000000)

    def test_parse_window_auto_string(self):
        self.assertIsNone(doctor.parse_window("auto"))

    def test_parse_window_bool(self):
        self.assertIsNone(doctor.parse_window(True))

    def test_parse_window_none(self):
        self.assertIsNone(doctor.parse_window(None))

    def test_env_var_wins_over_everything(self):
        settings = {"autoCompactWindow": 200000,
                    "modelSettings": {"claude-3-opus": {"autoCompactWindow": 150000}}}
        env = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000"}
        rows, _ = doctor.effective(settings, env)
        self.assertEqual(rows[0], ("*", "300000", "env CLAUDE_CODE_AUTO_COMPACT_WINDOW"))
        self.assertEqual(rows[1], ("claude-3-opus", "300000", "env CLAUDE_CODE_AUTO_COMPACT_WINDOW"))

    def test_settings_env_used_when_process_env_empty(self):
        settings = {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "250000"}, "autoCompactWindow": 200000}
        env = {}
        rows, _ = doctor.effective(settings, env)
        self.assertEqual(rows[0], ("*", "250000", "env CLAUDE_CODE_AUTO_COMPACT_WINDOW (settings env)"))

    def test_per_model_number_wins_over_top_level(self):
        settings = {"autoCompactWindow": 200000,
                    "modelSettings": {"claude-3-opus": {"autoCompactWindow": 150000}}}
        env = {}
        rows, _ = doctor.effective(settings, env)
        self.assertEqual(rows[0], ("*", "200000", "top-level autoCompactWindow"))
        self.assertEqual(rows[1], ("claude-3-opus", "150000", "modelSettings"))

    def test_per_model_auto_hides_top_level_and_warns(self):
        settings = {"autoCompactWindow": 200000,
                    "modelSettings": {"claude-3-opus": {"autoCompactWindow": "auto"}}}
        env = {}
        rows, warnings = doctor.effective(settings, env)
        self.assertEqual(rows[1], ("claude-3-opus", "auto (full context window)", 'modelSettings "auto"'))
        self.assertTrue(any('claude-3-opus' in w and '200000' in w for w in warnings))

    def test_no_settings_gives_auto(self):
        rows, _ = doctor.effective({}, {})
        self.assertEqual(rows[0], ("*", "auto (full context window)", "default"))

    def test_window_below_min_warns(self):
        settings = {"autoCompactWindow": 50000}
        env = {}
        _, warnings = doctor.effective(settings, env)
        self.assertTrue(any("window 50000 is below the minimum 100000" in w for w in warnings))


class DoctorReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_report_reads_and_never_writes_the_settings(self):
        path = self.dir / "settings.json"
        text = json.dumps({"autoCompactWindow": 200000,
                           "modelSettings": {"claude-opus-5-5": {"autoCompactWindow": "auto"}}})
        path.write_text(text)
        before = path.stat().st_mtime_ns
        out = doctor.render(path, {}, config.Config(block_k=250))
        self.assertIn("claude-opus-5-5", out)
        self.assertIn('overridden by "auto" for: claude-opus-5-5', out)
        self.assertIn("blocks: block_k 250K (opt-in, on)", out)
        self.assertIn("never edits settings", out)
        self.assertEqual(path.read_text(), text)
        self.assertEqual(path.stat().st_mtime_ns, before)

    def test_missing_or_broken_settings_are_reported(self):
        self.assertIn("(not found)", doctor.render(self.dir / "nope.json", {}, config.Config()))
        bad = self.dir / "bad.json"
        bad.write_text("{")
        self.assertIn("cannot be read", doctor.render(bad, {}, config.Config()))

    def test_bad_env_value_and_percentage_are_named(self):
        _, warnings = doctor.effective({}, {doctor.ENV_WINDOW: "lots", doctor.ENV_PCT: "60"})
        self.assertTrue(any("'lots' is not a number" in w for w in warnings))
        self.assertTrue(any("=60" in w for w in warnings))

    def test_cli(self):
        path = self.dir / "settings.json"
        path.write_text(json.dumps({"autoCompactWindow": "150k"}))
        old = os.environ.get("HOME")
        os.environ["HOME"] = str(self.dir)
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(main(["doctor", str(path)]), 0)
        finally:
            os.environ["HOME"] = old or ""
        self.assertIn("150000  [top-level autoCompactWindow]", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
