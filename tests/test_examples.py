"""Every shipped example must stay valid, offline and free of secrets."""

import io
import json
import logging
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from openclaw.cli import EXIT_NO_SLOTS, main
from openclaw.config import missing_env_vars

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
PATHS = sorted(EXAMPLES.rglob("*.json"))
ROUTES = sorted((EXAMPLES / "routes").glob("*.json"))
#: Hosts of the official pages linked from templates; links are never requested.
OFFICIAL_HOSTS = {
    "home-affairs.ec.europa.eu",
    "visas-fr.tlscontact.com",
    "www.netherlandsworldwide.nl",
}


class ExampleTests(unittest.TestCase):
    def tearDown(self):
        logging.shutdown()

    def test_every_example_passes_validate_config_offline(self):
        self.assertTrue(PATHS)
        for path in PATHS:
            raw = json.loads(path.read_text(encoding="utf-8"))
            names = missing_env_vars(raw)
            environment = {name: "https://example.invalid/value" for name in names}
            output = io.StringIO()
            with (
                self.subTest(example=path.name),
                patch.dict("os.environ", environment),
                patch("urllib.request.urlopen", side_effect=AssertionError("network")),
                redirect_stdout(output),
                redirect_stderr(output),
            ):
                self.assertEqual(
                    main(["--config", str(path), "--validate-config"]), EXIT_NO_SLOTS
                )

    def test_route_templates_link_official_pages_and_ship_no_live_endpoint(self):
        self.assertTrue(ROUTES)
        for path in ROUTES:
            raw = json.loads(path.read_text(encoding="utf-8"))
            for watch in raw["watches"]:
                with self.subTest(example=path.name):
                    self.assertIn(urllib.parse.urlsplit(watch["info_url"]).hostname, OFFICIAL_HOSTS)
                    self.assertTrue(watch["options"]["base_url"].endswith(".invalid"))
                    self.assertGreaterEqual(raw["poll_interval"], 900)


if __name__ == "__main__":
    unittest.main()
