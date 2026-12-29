"""Offline tests for the --init wizard."""

import io
import json
import logging
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openclaw.cli import EXIT_CONFIG_ERROR, EXIT_NO_SLOTS, main
from openclaw.config import ConfigError, missing_env_vars
from openclaw.wizard import NOTIFIERS, PROVIDERS, run_wizard

NOTIFIER_QUESTIONS = {
    "SMTP server": "smtp.example.org",
    "Send from": "me@example.org",
    "Send to": "me@example.org",
}


class Answers:
    """Answer questions by their first words; anything else takes the default."""

    def __init__(self, answers):
        self.answers = {"Schengen country": "FR", **NOTIFIER_QUESTIONS, **answers}

    def __call__(self, question):
        for start, answer in self.answers.items():
            if question.startswith(start):
                if isinstance(answer, list):
                    return answer.pop(0)
                return answer
        return "CODE" if question.endswith("code: ") else ""


class WizardTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "new" / "openclaw.json"
        self.said = []

    def tearDown(self):
        logging.shutdown()

    def run_wizard(self, **by_question):
        answers = Answers({key.replace("_", " "): value for key, value in by_question.items()})
        self.assertTrue(run_wizard(self.path, answers, self.said.append))
        return json.loads(self.path.read_text(encoding="utf-8"))

    def validate(self):
        names = missing_env_vars(json.loads(self.path.read_text(encoding="utf-8")))
        output = io.StringIO()
        with (
            patch.dict("os.environ", {name: "https://example.invalid/x" for name in names}),
            patch("urllib.request.urlopen", side_effect=AssertionError("network")),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            return main(["--config", str(self.path), "--validate-config"])

    def test_every_provider_and_notifier_gives_a_valid_config(self):
        combinations = [(name, "console") for name, _ in PROVIDERS]
        combinations += [("mock", name) for name, _, _ in NOTIFIERS]
        for provider, notifier in combinations:
            self.path.unlink(missing_ok=True)
            choices = [provider, notifier]
            with self.subTest(provider=provider, notifier=notifier):
                data = self.run_wizard(Choice=choices)
                self.assertEqual(data["watches"][0]["provider"], provider)
                self.assertEqual(data["notifiers"][0]["type"], notifier)
                self.assertEqual(self.validate(), EXIT_NO_SLOTS)

    def test_secrets_are_only_written_as_environment_references(self):
        secret_keys = {"bot_token", "chat_id", "topic", "token", "user", "username", "password",
                       "webhook_url", "url"}
        for notifier, _, _ in NOTIFIERS:
            self.path.unlink(missing_ok=True)
            spec = self.run_wizard(Choice=["mock", notifier])["notifiers"][0]
            for key in secret_keys & set(spec):
                with self.subTest(notifier=notifier, key=key):
                    self.assertRegex(spec[key], r"^\$\{\w+\}$")
                    self.assertIn(f"  export {spec[key][2:-1]}='...'", self.said)

    def test_urls_with_credentials_are_refused(self):
        data = self.run_wizard(
            Choice=["http-json", "console"],
            Availability_URL=[
                "ftp://example.invalid/slots",
                "https://" + "user:pw" + "@example.invalid/slots",
                "https://example.invalid/slots?api_key=secret",
                "https://example.invalid/slots?subscription-key=secret",
                "https://example.invalid/slots?api_key=${PART}secret",
                "https://example.invalid/slots#token=secret",
                "https://example.invalid/slots?api_key=${OPENCLAW_API_KEY}",
            ],
        )
        self.assertEqual(
            data["watches"][0]["options"]["url"],
            "https://example.invalid/slots?api_key=${OPENCLAW_API_KEY}",
        )
        self.assertEqual(self.validate(), EXIT_NO_SLOTS)
        self.assertEqual(sum("contains a secret" in line for line in self.said), 5)

    def test_invalid_answers_are_asked_again(self):
        data = self.run_wizard(
            Schengen_country=["France", "fr"],
            Earliest=["soon", "2027-02-01"],
            Latest=["2027-01-01", "2027-03-01"],
            Useful_weekdays=["someday", "mon, tue"],
            Timezone=["Mars/Base", "Europe/Dublin"],
        )
        self.assertEqual(data["watches"][0]["country_to"], "FR")
        self.assertEqual((data["earliest"], data["latest"]), ("2027-02-01", "2027-03-01"))
        self.assertEqual(data["weekdays"], ["mon", "tue"])
        self.assertEqual(data["timezone"], "Europe/Dublin")

    def test_group_without_a_seats_field_is_warned_about(self):
        data = self.run_wizard(Choice=["http-json", "console"], Travellers="Ada, Grace")
        self.assertEqual(data["traveller_groups"], {"travellers": ["Ada", "Grace"]})
        self.assertTrue(any(line.startswith("Warning:") for line in self.said))

    def test_existing_config_is_kept_unless_confirmed(self):
        self.path.parent.mkdir()
        self.path.write_text("{}", encoding="utf-8")
        self.assertFalse(run_wizard(self.path, lambda question: "", self.said.append))
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{}")

    def test_end_of_input_writes_nothing(self):
        def ask(question):
            raise EOFError

        with self.assertRaises(ConfigError):
            run_wizard(self.path, ask, self.said.append)
        with patch("builtins.input", ask), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--init", "--config", str(self.path)]), EXIT_CONFIG_ERROR)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
