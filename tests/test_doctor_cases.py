import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from context_handoff import config, doctor
from context_handoff.__main__ import main

AUTO = doctor.AUTO


def table(settings, env=None):
    rows, warnings = doctor.effective(settings, env or {})
    return {m: (w, s) for m, w, s in rows}, warnings


class ParseWindow(unittest.TestCase):
    def test_numbers_and_suffixes(self):
        for value, tokens in [(150000, 150000), ("150000", 150000), ("150k", 150000), ("150_000", 150000),
                              ("1m", 1_000_000), ("1.5M", 1_500_000), (200000.0, 200000)]:
            self.assertEqual(doctor.parse_window(value), tokens, value)

    def test_auto_and_nonsense_are_not_a_window(self):
        for value in ["auto", "", "abc", None, True, [], {}, "inf", "nan", float("inf"), float("nan"), "1e400"]:
            self.assertIsNone(doctor.parse_window(value), value)


class Effective(unittest.TestCase):
    def test_no_settings_means_the_full_window(self):
        rows, warnings = table({})
        self.assertEqual(rows, {"*": (AUTO, "default")})
        self.assertEqual(warnings, [])

    def test_top_level_applies_to_models_without_their_own_value(self):
        rows, _ = table({"autoCompactWindow": 200000, "modelSettings": {"m1": {}, "m2": "odd"}})
        self.assertEqual(rows["*"], ("200000", "top-level autoCompactWindow"))
        self.assertEqual(rows["m1"], ("200000", "top-level autoCompactWindow"))
        self.assertEqual(rows["m2"], ("200000", "top-level autoCompactWindow"))

    def test_per_model_auto_hides_the_top_level_value(self):
        rows, warnings = table({"autoCompactWindow": 200000, "modelSettings": {
            "claude-opus-5-5": {"autoCompactWindow": "auto"},
            "claude-fable-5-2": {"autoCompactWindow": 150000}}})
        self.assertEqual(rows["claude-opus-5-5"], (AUTO, 'modelSettings "auto"'))
        self.assertEqual(rows["claude-fable-5-2"], ("150000", "modelSettings"))
        self.assertEqual(rows["*"][0], "200000")
        self.assertTrue(any("overridden" in w and "claude-opus-5-5" in w for w in warnings))

    def test_an_unreadable_per_model_value_falls_back_and_says_so(self):
        rows, _ = table({"autoCompactWindow": 200000, "modelSettings": {"m": {"autoCompactWindow": "big"}}})
        self.assertEqual(rows["m"][0], "200000")
        self.assertIn("ignored", rows["m"][1])

    def test_process_env_wins_over_everything(self):
        settings = {"autoCompactWindow": 200000, "env": {doctor.ENV_WINDOW: "300k"},
                    "modelSettings": {"m": {"autoCompactWindow": "auto"}}}
        rows, warnings = table(settings, {doctor.ENV_WINDOW: "150k"})
        self.assertEqual(rows["m"], ("150000", f"env {doctor.ENV_WINDOW}"))
        self.assertEqual(rows["*"][0], "150000")
        self.assertFalse(any("overridden" in w for w in warnings))

    def test_settings_env_block_counts_too(self):
        rows, _ = table({"env": {doctor.ENV_WINDOW: "300k"}})
        self.assertEqual(rows["*"], ("300000", f"env {doctor.ENV_WINDOW} (settings env)"))

    def test_a_bad_env_value_is_reported_and_ignored(self):
        rows, warnings = table({"autoCompactWindow": 200000}, {doctor.ENV_WINDOW: "lots"})
        self.assertEqual(rows["*"][0], "200000")
        self.assertTrue(any("not a number" in w for w in warnings))

    def test_below_the_minimum_and_percentage_override_are_warned(self):
        _, warnings = table({"autoCompactWindow": 50000}, {doctor.ENV_PCT: "80"})
        self.assertTrue(any("below the minimum" in w for w in warnings))
        self.assertTrue(any(doctor.ENV_PCT in w for w in warnings))

    def test_odd_shapes_do_not_raise(self):
        for settings in [{"modelSettings": []}, {"modelSettings": {"m": 5}}, {"env": "x"},
                         {"autoCompactWindow": None}]:
            rows, _ = table(settings)
            self.assertIn("*", rows)


class Advice(unittest.TestCase):
    def test_names_each_model_left_on_auto(self):
        rows, _ = doctor.effective({"autoCompactWindow": 200000, "modelSettings": {
            "claude-opus-5-5": {"autoCompactWindow": "auto"}}}, {})
        text = "\n".join(doctor.advice(rows))
        self.assertIn('modelSettings["claude-opus-5-5"]: "autoCompactWindow": 150000', text)
        self.assertNotIn("top level", text)

    def test_nothing_to_change_when_every_model_has_a_window(self):
        rows, _ = doctor.effective({"autoCompactWindow": 150000}, {})
        self.assertEqual(doctor.advice(rows), ["Nothing to change: every model compacts at a set window."])

    def test_env_override_is_named_as_the_lever(self):
        rows, _ = doctor.effective({}, {doctor.ENV_WINDOW: "150k"})
        self.assertIn(doctor.ENV_WINDOW, doctor.advice(rows)[0])

    def test_below_the_minimum_says_raise_it(self):
        rows, _ = doctor.effective({"autoCompactWindow": 50000}, {})
        self.assertIn(f'top level: "autoCompactWindow": {doctor.MIN_WINDOW} or more',
                      "\n".join(doctor.advice(rows)))


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        env = {"HOME": str(self.dir)}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        for key in [doctor.ENV_WINDOW, doctor.ENV_PCT]:
            os.environ.pop(key, None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["doctor", *args])
        return code, out.getvalue()

    def test_reads_the_given_file_and_never_writes_it(self):
        path = self.dir / "settings.json"
        text = json.dumps({"autoCompactWindow": 200000, "modelSettings": {"m": {"autoCompactWindow": "auto"}}})
        path.write_text(text)
        code, out = self.run_cli(str(path))
        self.assertEqual(code, 0)
        self.assertIn('modelSettings "auto"', out)
        self.assertIn("never edits settings", out)
        self.assertEqual(path.read_text(), text)

    def test_default_path_is_home_claude_settings(self):
        code, out = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn(str(self.dir / ".claude" / "settings.json") + " (not found)", out)
        self.assertFalse((self.dir / ".claude" / "settings.json").exists())

    def test_broken_json_is_reported_not_raised(self):
        path = self.dir / "settings.json"
        path.write_text("{not json")
        code, out = self.run_cli(str(path))
        self.assertEqual(code, 0)
        self.assertIn("cannot be read", out)

    def test_plugin_settings_are_shown(self):
        out = doctor.render(self.dir / "none.json", {}, config.Config(block_k=0))
        self.assertIn("blocks: none", out)
        out = doctor.render(self.dir / "none.json", {}, config.Config(block_k=300, cold_block=True))
        self.assertIn("block_k 300K, cold_block (opt-in, on)", out)


if __name__ == "__main__":
    unittest.main()
