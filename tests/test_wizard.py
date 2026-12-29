"""Offline tests for the --init wizard."""

import io
import json
import logging
import os
import stat
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openclaw.cli import EXIT_CONFIG_ERROR, EXIT_NO_SLOTS, main
from openclaw.config import ConfigError, missing_env_vars
from openclaw.wizard import NOTIFIERS, PROVIDERS, _provider_options, _url, run_wizard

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


class PortalBaseUrlTests(unittest.TestCase):
    def test_portal_base_url_reprompts_on_query_parameters(self):
        said = []
        answers = Answers({
            "Portal base URL": [
                "https://portal.invalid/base?region=ie",
                "https://portal.invalid/base?api_key=${API_KEY}",
                "https://portal.invalid/base",
            ],
        })
        options = _provider_options(answers, said.append, "vfs-global")
        self.assertEqual(options["base_url"], "https://portal.invalid/base")
        self.assertEqual(sum("cannot contain query" in line for line in said), 2)


class UrlValidationTests(unittest.TestCase):
    def test_templated_parameter_names_require_reference_values(self):
        for field in ("${PARAM}", "prefix_${PARAM}", "%24%7BPARAM%7D"):
            for part in ("?" + field, "#/book?" + field, "#/" + field):
                with self.subTest(part=part):
                    url = "https://example.invalid/" + part
                    with self.assertRaisesRegex(ValueError, "contains a secret"):
                        _url(url + "=literal-private-value")
                    self.assertEqual(_url(url + "=${VALUE}"), url + "=${VALUE}")

    def test_hash_route_fragment_query_credentials_are_refused(self):
        for url in (
            "https://example.invalid/#/slots?api_key=secret",
            "https://example.invalid/#/slots?subscription-key=secret",
            "https://example.invalid/#/slots?filter=all;api_key=secret",
            "https://example.invalid/#/slots?api_key=${PART}secret",
            "https://example.invalid/#/slots?auth=secret",
            "https://example.invalid/#/slots?authorization=secret",
            "https://example.invalid/slots?pass=secret",
            "https://example.invalid/#/book;token=secret?centreKey=DUB",
            "https://example.invalid/#/turkey;auth=secret",
            "https://example.invalid/#/book/turkey?auth=secret",
        ):
            with self.subTest(url=url):
                with self.assertRaisesRegex(ValueError, "contains a secret"):
                    _url(url)

    def test_hash_route_fragment_and_environment_placeholders_are_preserved(self):
        for url in (
            "https://example.invalid/#section",
            "https://example.invalid/#/slots",
            "https://example.invalid/#/turkey",
            "https://example.invalid/#/book/turkey?lang=en",
            "https://example.invalid/#/slots?region=ie",
            "https://example.invalid/#/slots?api_key=${OPENCLAW_API_KEY}",
            "https://example.invalid/#/slots?api_key=${OPENCLAW_API_KEY};region=ie",
            "https://example.invalid/#/slots?auth=${OPENCLAW_AUTH}",
            "https://example.invalid/#/slots?authorization=${OPENCLAW_AUTHORIZATION}",
        ):
            with self.subTest(url=url):
                self.assertEqual(_url(url), url)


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
                "https://example.invalid/slots?filter=all;api_key=secret",
                "https://example.invalid/slots?api_key=${PART}secret",
                "https://example.invalid/slots#token=secret",
                "https://example.invalid/slots#meta=all;token=secret",
                "https://example.invalid/slots?api_key=${OPENCLAW_API_KEY};region=ie",
            ],
        )
        self.assertEqual(
            data["watches"][0]["options"]["url"],
            "https://example.invalid/slots?api_key=${OPENCLAW_API_KEY};region=ie",
        )
        self.assertEqual(self.validate(), EXIT_NO_SLOTS)
        self.assertEqual(sum("contains a secret" in line for line in self.said), 7)

    def test_next_steps_use_module_commands(self):
        self.run_wizard()
        commands = [line.strip() for line in self.said if "--config" in line]
        self.assertEqual(len(commands), 3)
        self.assertTrue(
            all(command.startswith(f'python -m openclaw --config "{self.path}" ') for command in commands)
        )

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_config_is_created_owner_only(self):
        self.run_wizard()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_failed_atomic_replace_keeps_existing_config(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("original config", encoding="utf-8")
        answers = Answers({"Choice": ["mock", "console"]})

        def ask(question):
            if question.startswith(f"{self.path} exists. Replace it?"):
                return "y"
            return answers(question)

        with patch("openclaw.wizard.os.replace", side_effect=OSError("replace failed")):
            with self.assertRaisesRegex(ConfigError, "cannot write"):
                run_wizard(self.path, ask, self.said.append)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "original config")
        self.assertEqual(list(self.path.parent.glob(f".{self.path.name}.*.tmp")), [])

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
        with (
            patch("openclaw.cli.run_wizard", side_effect=ConfigError("setup cancelled")),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(["--init", "--config", str(self.path)]), EXIT_CONFIG_ERROR)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
