"""Offline tests for the GitHub Pages demo site build."""

import html
import importlib.util
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_builder():
    path = ROOT / ".github" / "scripts" / "build_site.py"
    spec = importlib.util.spec_from_file_location("build_site", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_site = load_builder()


class SiteBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.output = Path(cls.tmp.name) / "_site"
        build_site.build(cls.output)
        cls.page = (cls.output / "index.html").read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_page_shows_the_recorded_session(self):
        for step in build_site.STEPS:
            self.assertIn(html.escape(build_site.command_line(step)), self.page)
        for expected in (
            "Configuration valid; no network requests made.",
            "FR consulate in Dublin, IE (short-stay): 2 of 2 offered slot(s) match",
            "2 new Schengen slot(s) for FR consulate in Dublin, IE (short-stay):",
            "1 new Schengen slot(s) for ES consulate in Dublin, IE (short-stay):",
            "INFO no new slots found",
            "slots_seen=4 successes=2 failures=0 challenges=0",
        ):
            self.assertIn(html.escape(expected), self.page)
        self.assertEqual(
            re.findall(r"Exit code <code>(\d+)</code>", self.page),
            ["0", "0", "10", "0", "0"],
        )

    def test_page_is_complete_and_self_contained(self):
        self.assertNotIn("<!-- build:", self.page)
        self.assertIn(f"Open Claw {build_site.project_version()}", self.page)
        config = (ROOT / "examples" / "dublin.json").read_text(encoding="utf-8")
        self.assertIn(html.escape(config.rstrip()), self.page)
        self.assertNotIn(tempfile.gettempdir(), self.page)
        for ref in re.findall(r'(?:href|src)="([^"#:]+)"', self.page):
            self.assertTrue((self.output / ref).exists(), ref)
        # The Content-Security-Policy allows no inline scripts or styles.
        self.assertIn("script-src 'self'", self.page)
        self.assertNotRegex(
            self.page, r"<script(?![^>]*\ssrc=)|<style|<[^>]*\s(?:style|on[a-z]+)="
        )

    def test_unexpected_exit_code_fails_the_build(self):
        first_once = build_site.STEPS[2]
        self.assertEqual(first_once.args, ("--once",))
        with self.assertRaisesRegex(SystemExit, "exited with 10, expected 0"):
            build_site.record([first_once._replace(exit_code=0)])

    def test_recording_pins_slot_dates_across_utc_midnight(self):
        config_path = ROOT / build_site.CONFIG
        original = config_path.read_text(encoding="utf-8")
        expected = json.loads(original)
        today = datetime.now(timezone.utc).date()
        for watch in expected["watches"]:
            for slot in watch["options"]["slots"]:
                slot["date"] = (today + timedelta(days=slot.pop("in_days"))).isoformat()

        clock = datetime.combine(today, datetime.min.time(), timezone.utc)
        run = build_site.subprocess.run
        calls = 0

        def run_across_midnight(*args, **kwargs):
            nonlocal calls, clock
            config = Path(kwargs["cwd"]) / build_site.CONFIG
            self.assertEqual(json.loads(config.read_text(encoding="utf-8")), expected)
            result = run(*args, **kwargs)
            calls += 1
            if calls == 3:
                clock += timedelta(days=1)
            return result

        with patch.object(build_site, "datetime") as mocked_datetime:
            mocked_datetime.now.side_effect = lambda tz: clock
            with patch.object(build_site.subprocess, "run", side_effect=run_across_midnight):
                outputs = build_site.record()

        self.assertEqual(calls, len(build_site.STEPS))
        self.assertEqual(mocked_datetime.now.call_count, 1)
        self.assertIn("INFO no new slots found", outputs[3])
        self.assertEqual(config_path.read_text(encoding="utf-8"), original)

    def test_output_and_notes_are_escaped(self):
        step = build_site.STEPS[0]._replace(note="Use `<b>` & <i>it</i>")
        fragment = build_site.render_demo([step], ["<script>alert(1)</script>"])
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", fragment)
        self.assertIn("Use <code>&lt;b&gt;</code> &amp; &lt;i&gt;it&lt;/i&gt;", fragment)
        self.assertNotIn("<script>", fragment)

    def test_markers_must_match_the_build_exactly(self):
        template = "<!-- build:a --> and <!-- build:a -->"
        self.assertEqual(build_site.fill(template, {"a": r"\1"}), r"\1 and \1")
        with self.assertRaisesRegex(SystemExit, r"unknown \['a'\]"):
            build_site.fill(template, {})
        with self.assertRaisesRegex(SystemExit, r"missing \['b'\]"):
            build_site.fill(template, {"a": "", "b": ""})

    def test_commit_is_linked_only_for_github_actions_values(self):
        sha = "0123456789abcdef0123456789abcdef01234567"
        env = {"GITHUB_SHA": sha, "GITHUB_REPOSITORY": "owner/repo"}
        self.assertEqual(build_site.commit_html({}), "a local checkout")
        self.assertEqual(
            build_site.commit_html(env),
            f'commit <a href="https://github.com/owner/repo/commit/{sha}">'
            "<code>0123456</code></a>",
        )
        self.assertIn(
            'href="https://github.com/owner/repo/',
            build_site.commit_html({**env, "GITHUB_SERVER_URL": "javascript:x//"}),
        )
        for bad in ({"GITHUB_SHA": "HEAD"}, {"GITHUB_REPOSITORY": '"><script>'}):
            self.assertEqual(build_site.commit_html({**env, **bad}), "a local checkout")

    def test_refuses_to_build_over_its_sources(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            template = root / "site" / "index.html"
            template.parent.mkdir()
            template.write_text("<!-- build:demo -->", encoding="utf-8")
            for output in (root / "site", root, root / "site" / "nested"):
                with self.subTest(output=output), self.assertRaisesRegex(
                    SystemExit, "OUTPUT_DIR must be outside"
                ):
                    build_site.build(output, root)
            self.assertEqual(template.read_text(encoding="utf-8"), "<!-- build:demo -->")

    def test_usage_errors(self):
        for argv in (["--help"], ["one", "two"]):
            with self.subTest(argv=argv), self.assertRaisesRegex(SystemExit, "Usage:"):
                build_site.main(argv)


if __name__ == "__main__":
    unittest.main()
