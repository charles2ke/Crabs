import json
import os
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from openclaw.auth import redact_url
from openclaw.config import ConfigError, load_config, parse_config
from openclaw.logging_utils import redact_log_text
from openclaw.models import Slot, Watch
from openclaw.notifiers import build_notifier
from openclaw.providers import HttpJsonProvider, get_provider

PW = "pass" + "word"


BASE = {
    "watches": [
        {
            "country_from": "IE",
            "country_to": "FR",
            "city": "Dublin",
            "provider": "mock",
            "options": {"slots": [{"date": "2026-09-14"}]},
        }
    ]
}


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        config = parse_config(BASE)
        self.assertEqual(len(config.watches), 1)
        self.assertEqual(config.poll_interval, 300.0)
        self.assertEqual(config.notifiers, ({"type": "console"},))
        self.assertIsNone(config.earliest)
        self.assertFalse(config.history_enabled)

    def test_history_enabled_accepts_boolean_values(self):
        self.assertFalse(parse_config({**BASE, "history": False}).history_enabled)
        self.assertTrue(parse_config({**BASE, "history": True}).history_enabled)

    def test_history_enabled_rejects_non_boolean_values(self):
        for value in (None, 0, 1, "true", "false", [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(
                ConfigError, "'history' must be true or false"
            ):
                parse_config({**BASE, "history": value})

    def test_date_window(self):
        config = parse_config({**BASE, "earliest": "2026-09-01", "latest": "2026-12-31"})
        self.assertEqual(config.earliest, date(2026, 9, 1))
        self.assertEqual(config.latest, date(2026, 12, 31))

    def test_rejects_inverted_window(self):
        with self.assertRaises(ConfigError):
            parse_config({**BASE, "earliest": "2026-12-31", "latest": "2026-09-01"})

    def test_watch_filters_default_to_inherit(self):
        config = parse_config(BASE)
        self.assertEqual(config.min_seats, 1)
        watch = config.watches[0]
        self.assertEqual((watch.earliest, watch.latest, watch.min_seats), (None, None, None))

    def test_watch_filters(self):
        watch = {**BASE["watches"][0], "earliest": "2026-10-01", "min_seats": 2}
        config = parse_config(
            {"watches": [watch], "latest": "2026-12-31", "min_seats": 3}
        )
        self.assertEqual(config.min_seats, 3)
        parsed = config.watches[0]
        self.assertEqual(parsed.earliest, date(2026, 10, 1))
        self.assertIsNone(parsed.latest)
        self.assertEqual(parsed.min_seats, 2)

    def test_rejects_empty_effective_watch_window(self):
        for top, watch in (
            ({}, {"earliest": "2026-12-31", "latest": "2026-09-01"}),
            ({"latest": "2026-09-30"}, {"earliest": "2026-10-01"}),
            ({"earliest": "2026-10-01"}, {"latest": "2026-09-30"}),
        ):
            with self.subTest(top=top, watch=watch), self.assertRaisesRegex(
                ConfigError, "empty date window"
            ):
                parse_config({**top, "watches": [{**BASE["watches"][0], **watch}]})
        with self.assertRaisesRegex(ConfigError, "watch 'earliest'"):
            parse_config({"watches": [{**BASE["watches"][0], "earliest": "01/10/2026"}]})

    def test_min_seats_validation(self):
        self.assertEqual(parse_config({**BASE, "min_seats": 2.0}).min_seats, 2)
        for value in (0, -1, 1.5, True, "many", [], float("inf"), float("nan")):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ConfigError, "'min_seats' must be a positive"):
                    parse_config({**BASE, "min_seats": value})
                with self.assertRaisesRegex(ConfigError, "watch 'min_seats'"):
                    parse_config(
                        {"watches": [{**BASE["watches"][0], "min_seats": value}]}
                    )

    def test_within_days_and_weekdays(self):
        default = parse_config(BASE)
        self.assertEqual((default.within_days, default.weekdays), (None, None))
        self.assertEqual(
            (default.watches[0].within_days, default.watches[0].weekdays), (None, None)
        )
        watch = {**BASE["watches"][0], "within_days": 14.0, "weekdays": ["Fri", "monday", "MON"]}
        config = parse_config({"watches": [watch], "within_days": 60, "weekdays": ["sat"]})
        self.assertEqual((config.within_days, config.weekdays), (60, (5,)))
        self.assertEqual((config.watches[0].within_days, config.watches[0].weekdays), (14, (0, 4)))

    def test_within_days_and_weekdays_validation(self):
        for value in (0, 3651, 1.5, True, "soon"):
            with self.subTest(within_days=value):
                with self.assertRaisesRegex(
                    ConfigError, "'within_days' must be a positive integer no greater than 3650"
                ):
                    parse_config({**BASE, "within_days": value})
                with self.assertRaisesRegex(ConfigError, "watch 'within_days'"):
                    parse_config({"watches": [{**BASE["watches"][0], "within_days": value}]})
        for value, message in (
            ([], "non-empty list"),
            ("mon", "non-empty list"),
            (["funday"], "unknown weekday 'funday'"),
            ([0], "unknown weekday 0"),
        ):
            with self.subTest(weekdays=value), self.assertRaisesRegex(
                ConfigError, f"watch 'weekdays' .*{message}"
            ):
                parse_config({"watches": [{**BASE["watches"][0], "weekdays": value}]})

    def test_heartbeat(self):
        self.assertIsNone(parse_config(BASE).heartbeat)
        url = "https://hc-ping.example.invalid/0f3c-token"
        env = {"OPENCLAW_TEST_HEARTBEAT": url, "OPENCLAW_TEST_FTP": "ftp://x.invalid/0f3c-token"}
        placeholder = "${OPENCLAW_TEST_HEARTBEAT}"
        with patch.dict(os.environ, env):
            os.environ.pop("OPENCLAW_TEST_UNSET", None)
            config = parse_config({**BASE, "heartbeat": {"url": placeholder, "timeout": 3}})
            self.assertEqual(config.heartbeat, {"url": url, "timeout": 3.0})
            for heartbeat, message in (
                ({"url": url}, "must use a \\$\\{ENV_VAR\\} placeholder"),
                ({"url": "${OPENCLAW_TEST_UNSET}"}, "must not be empty"),
                ({"url": "${OPENCLAW_TEST_FTP}"}, "must be an http\\(s\\) URL"),
                ({"url": placeholder, "timeout": 0}, "greater than 0"),
                ({"url": placeholder, "method": "POST"}, "unknown settings: method"),
                (placeholder, "must be an object"),
            ):
                with self.subTest(heartbeat=heartbeat):
                    with self.assertRaisesRegex(ConfigError, message) as caught:
                        parse_config({**BASE, "heartbeat": heartbeat})
                    self.assertNotIn("0f3c-token", str(caught.exception))

    def test_rejects_missing_watches(self):
        with self.assertRaises(ConfigError):
            parse_config({"watches": []})

    def test_rejects_missing_watch_keys(self):
        with self.assertRaises(ConfigError):
            parse_config({"watches": [{"country_from": "IE"}]})

    def test_rejects_non_object_watch_options(self):
        for options in ([], "invalid", None):
            with self.subTest(options=options), self.assertRaisesRegex(
                ConfigError, "watch 'options' must be an object"
            ):
                parse_config(
                    {
                        "watches": [
                            {
                                "country_from": "IE",
                                "country_to": "FR",
                                "city": "Dublin",
                                "options": options,
                            }
                        ]
                    }
                )

    def test_waitlist_config_validation_is_offline(self):
        base = {**BASE["watches"][0], "mode": "waitlist"}
        invalid = (
            ("mock", {}),
            ("mock", {"waitlist": {}}),
            ("mock", {"waitlist": {"open": True, "position": "first"}}),
            ("http-json", {}),
            ("http-json", {"waitlist": []}),
            ("http-json", {"waitlist": {"open_key": ""}}),
            ("http-json", {"waitlist": {"open_key": "list..open"}}),
            ("http-json", {"waitlist": {"open_key": "open", "position_key": 7}}),
        )
        with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            for provider, options in invalid:
                with self.subTest(provider=provider, options=options):
                    with self.assertRaises(ConfigError):
                        parse_config(
                            {"watches": [{**base, "provider": provider, "options": options}]}
                        )
            for provider, options in (
                ("mock", {"waitlist": {"open": False, "position": 0}}),
                ("HTTP-JSON", {"waitlist": {"open_key": "list.open"}}),
                ("private-provider", {}),
            ):
                with self.subTest(provider=provider):
                    parse_config(
                        {"watches": [{**base, "provider": provider, "options": options}]}
                    )

    def test_builtin_slot_adapters_reject_waitlist_config(self):
        for provider in ("vfs-global", "tlscontact", "bls-international", "VISAMETRIC"):
            with self.subTest(provider=provider), self.assertRaisesRegex(
                ConfigError, "does not support waitlist mode"
            ):
                parse_config(
                    {"watches": [{**BASE["watches"][0], "provider": provider, "mode": "waitlist"}]}
                )

    def test_validate_config_rejects_bad_waitlist_without_network(self):
        from openclaw.cli import EXIT_CONFIG_ERROR, main

        watch = {
            **BASE["watches"][0], "provider": "http-json", "mode": "waitlist",
            "options": {"url": "https://example.invalid", "waitlist": {}},
        }
        with patch.object(Path, "read_text", return_value=json.dumps({"watches": [watch]})):
            with patch("urllib.request.urlopen", side_effect=AssertionError("network")) as request:
                self.assertEqual(
                    main(["--config", "unused.json", "--validate-config"]), EXIT_CONFIG_ERROR
                )
                request.assert_not_called()

    def test_rejects_bad_poll_interval(self):
        with self.assertRaises(ConfigError):
            parse_config({**BASE, "poll_interval": 0})

    def test_env_expansion(self):
        import os

        os.environ["OPENCLAW_TEST_HOOK"] = "https://hooks.example.invalid/abc"
        try:
            config = parse_config(
                {**BASE, "notifiers": [{"type": "webhook", "url": "${OPENCLAW_TEST_HOOK}"}]}
            )
        finally:
            del os.environ["OPENCLAW_TEST_HOOK"]
        self.assertEqual(config.notifiers[0]["url"], "https://hooks.example.invalid/abc")

    def test_url_query_and_fragment_env_values_are_encoded(self):
        secret = "a&b=c#d+e /%"
        encoded = "a%26b%3Dc%23d%2Be%20%2F%25"
        with patch.dict(os.environ, {"OPENCLAW_TEST_URL_VALUE": secret}):
            watch = {
                **BASE["watches"][0],
                "provider": "http-json",
                "options": {
                    "url": (
                        "https://api.example.invalid/slots?token=${OPENCLAW_TEST_URL_VALUE}"
                        "#/slots?return=${OPENCLAW_TEST_URL_VALUE}"
                    ),
                    "query": {"token": "${OPENCLAW_TEST_URL_VALUE}"},
                    "headers": {"X-Token": "${OPENCLAW_TEST_URL_VALUE}"},
                },
            }
            config = parse_config({"watches": [watch]})

        self.assertEqual(
            config.watches[0].options["url"],
            f"https://api.example.invalid/slots?token={encoded}#/slots?return={encoded}",
        )
        self.assertEqual(
            config.watches[0].options["query"]["token"], secret
        )
        self.assertEqual(config.watches[0].options["headers"]["X-Token"], secret)

        with patch.dict(os.environ, {"OPENCLAW_TEST_URL_VALUE": secret}):
            watch["options"] = {
                "url": "https://api.example.invalid/slots#token=${OPENCLAW_TEST_URL_VALUE}"
            }
            fragment_config = parse_config({"watches": [watch]})
        self.assertEqual(
            fragment_config.watches[0].options["url"],
            f"https://api.example.invalid/slots#token={encoded}",
        )

    def test_whole_url_env_placeholder_expands_without_encoding(self):
        url = "https://api.example.invalid/slots?token=a&mode=full#tab"
        with patch.dict(os.environ, {"OPENCLAW_TEST_FULL_URL": url}):
            watch = {
                **BASE["watches"][0],
                "provider": "http-json",
                "options": {"url": "${OPENCLAW_TEST_FULL_URL}"},
            }
            config = parse_config({"watches": [watch]})
        self.assertEqual(config.watches[0].options["url"], url)

    def test_fragment_route_parameters_encode_values_and_expand_keys(self):
        with patch.dict(
            os.environ,
            {
                "OPENCLAW_TEST_ROUTE_TOKEN": "a&b=c",
                "OPENCLAW_TEST_ROUTE_KEY": "lang",
            },
        ):
            watch = {
                **BASE["watches"][0],
                "provider": "http-json",
                "options": {
                    "url": (
                        "https://api.example.invalid/slots"
                        "#/book;token=${OPENCLAW_TEST_ROUTE_TOKEN}"
                        "?${OPENCLAW_TEST_ROUTE_KEY}=en"
                    )
                },
            }
            config = parse_config({"watches": [watch]})

        self.assertEqual(
            config.watches[0].options["url"],
            "https://api.example.invalid/slots#/book;token=a%26b%3Dc?lang=en",
        )

    def test_expanded_sensitive_values_remain_single_and_are_redacted(self):
        token = "credential&suffix=secret#fragment-secret"
        with patch.dict(os.environ, {"OPENCLAW_TEST_SENSITIVE_TOKEN": token}):
            watch = {
                **BASE["watches"][0],
                "provider": "http-json",
                "options": {
                    "url": (
                        "https://api.example.invalid/slots"
                        "?token=${OPENCLAW_TEST_SENSITIVE_TOKEN}"
                        "#/book;auth=${OPENCLAW_TEST_SENSITIVE_TOKEN}?lang=en"
                    )
                },
            }
            config = parse_config({"watches": [watch]})

        expanded_url = config.watches[0].options["url"]
        parsed = urlsplit(expanded_url)
        self.assertEqual(parse_qsl(parsed.query), [("token", token)])
        route, fragment_query = parsed.fragment.split("?", 1)
        self.assertEqual(
            parse_qsl(route.split(";", 1)[1]), [("auth", token)]
        )
        self.assertEqual(parse_qsl(fragment_query), [("lang", "en")])
        for safe_url in (redact_url(expanded_url), redact_log_text(expanded_url)):
            self.assertNotIn(token, safe_url)
            self.assertNotIn("suffix=secret", safe_url)
            self.assertNotIn("fragment-secret", safe_url)

    def test_semicolon_joined_placeholders_stay_inside_their_value(self):
        suffix = "&extra=private-marker;more=x#y"
        template = "${OPENCLAW_TEST_PREFIX};${OPENCLAW_TEST_SUFFIX}"
        with patch.dict(
            os.environ,
            {"OPENCLAW_TEST_PREFIX": "head", "OPENCLAW_TEST_SUFFIX": suffix},
        ):
            watch = {
                **BASE["watches"][0],
                "provider": "http-json",
                "options": {
                    "url": (
                        f"https://api.example.invalid/slots?token={template}"
                        f"#/book;auth={template}?pass={template}"
                    )
                },
            }
            config = parse_config({"watches": [watch]})

        expanded_url = config.watches[0].options["url"]
        value = "head;%26extra%3Dprivate-marker%3Bmore%3Dx%23y"
        self.assertEqual(
            expanded_url,
            f"https://api.example.invalid/slots?token={value}"
            f"#/book;auth={value}?pass={value}",
        )
        for safe_url in (redact_url(expanded_url), redact_log_text(expanded_url)):
            self.assertNotIn("private-marker", safe_url)

    def test_url_and_relative_path_templates_expand_outside_query_values(self):
        secret = "a&b=c"
        with patch.dict(
            os.environ,
            {
                "OPENCLAW_TEST_HOST": "api.example.invalid",
                "OPENCLAW_TEST_PATH": "open/slots",
                "OPENCLAW_TEST_ROUTE": "booking/step",
                "OPENCLAW_TEST_VALUE": secret,
            },
        ):
            watch = {
                **BASE["watches"][0],
                "provider": "http-json",
                "options": {
                    "url": (
                        "https://${OPENCLAW_TEST_HOST}/api/${OPENCLAW_TEST_PATH}"
                        "?token=${OPENCLAW_TEST_VALUE}"
                        "#/slots/${OPENCLAW_TEST_ROUTE}?return=${OPENCLAW_TEST_VALUE}"
                    ),
                    "availability_path": (
                        "/availability/${OPENCLAW_TEST_PATH}"
                        "?token=${OPENCLAW_TEST_VALUE}"
                    ),
                    "booking_path": (
                        "/book/${OPENCLAW_TEST_PATH}?token=${OPENCLAW_TEST_VALUE}"
                    ),
                    "auth": {
                        "type": "form",
                        "login_url": "https://auth.example.invalid/login",
                        "fields": {"username": "${OPENCLAW_TEST_VALUE}"},
                    },
                },
            }
            config = parse_config({"watches": [watch]})

        options = config.watches[0].options
        self.assertEqual(
            options["url"],
            "https://api.example.invalid/api/open/slots"
            "?token=a%26b%3Dc#/slots/booking/step?return=a%26b%3Dc",
        )
        self.assertEqual(
            options["availability_path"],
            "/availability/open/slots?token=a%26b%3Dc",
        )
        self.assertEqual(options["booking_path"], "/book/open/slots?token=a%26b%3Dc")
        self.assertEqual(options["auth"]["fields"]["username"], secret)

    def test_telegram_notifier_env_expansion(self):
        import os

        os.environ["OPENCLAW_TELEGRAM_BOT_TOKEN"] = "env-token"
        os.environ["OPENCLAW_TELEGRAM_CHAT_ID"] = "987654"
        try:
            config = parse_config(
                {
                    **BASE,
                    "notifiers": [
                        {
                            "type": "telegram",
                            "bot_token": "${OPENCLAW_TELEGRAM_BOT_TOKEN}",
                            "chat_id": "${OPENCLAW_TELEGRAM_CHAT_ID}",
                        }
                    ],
                }
            )
        finally:
            del os.environ["OPENCLAW_TELEGRAM_BOT_TOKEN"]
            del os.environ["OPENCLAW_TELEGRAM_CHAT_ID"]
        self.assertEqual(config.notifiers[0]["bot_token"], "env-token")
        self.assertEqual(config.notifiers[0]["chat_id"], "987654")

    def test_telegram_bot_token_must_use_env_placeholder(self):
        with self.assertRaisesRegex(ConfigError, "telegram bot_token"):
            parse_config(
                {
                    **BASE,
                    "notifiers": [
                        {
                            "type": "telegram",
                            "bot_token": "123456:literal-token",
                            "chat_id": "${OPENCLAW_TELEGRAM_CHAT_ID}",
                        }
                    ],
                }
            )

    def test_load_dublin_telegram_example(self):
        import os

        os.environ["OPENCLAW_TELEGRAM_BOT_TOKEN"] = "env-token"
        os.environ["OPENCLAW_TELEGRAM_CHAT_ID"] = "987654"
        try:
            config = load_config(
                Path(__file__).resolve().parents[1] / "examples" / "dublin_telegram.json"
            )
        finally:
            del os.environ["OPENCLAW_TELEGRAM_BOT_TOKEN"]
            del os.environ["OPENCLAW_TELEGRAM_CHAT_ID"]
        self.assertEqual(config.notifiers[0]["type"], "telegram")

    def test_slack_and_discord_webhook_urls_must_use_env_placeholders(self):
        for kind in ("slack", "discord"):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(ConfigError, f"{kind} webhook_url"):
                    parse_config(
                        {
                            **BASE,
                            "notifiers": [
                                {"type": kind, "webhook_url": "https://hooks.invalid/literal"}
                            ],
                        }
                    )
                with self.assertRaisesRegex(ConfigError, f"{kind} notifier requires"):
                    parse_config({**BASE, "notifiers": [{"type": kind}]})

    def test_email_notifier_requires_fields_and_env_password(self):
        with self.assertRaisesRegex(ConfigError, "email notifier requires 'host'"):
            parse_config({**BASE, "notifiers": [{"type": "email"}]})
        with self.assertRaisesRegex(ConfigError, "email " + PW):
            parse_config(
                {
                    **BASE,
                    "notifiers": [
                        {
                            "type": "email",
                            "host": "smtp.invalid",
                            "sender": "a@b.invalid",
                            "recipients": ["c@d.invalid"],
                            PW: "literal-secret",
                        }
                    ],
                }
            )
        for value in (123, ["${OPENCLAW_SMTP_PASSWORD}"], {"env": "OPENCLAW_SMTP_PASSWORD"}):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "email " + PW):
                parse_config(
                    {
                        **BASE,
                        "notifiers": [
                            {
                                "type": "email",
                                "host": "smtp.invalid",
                                "sender": "a@b.invalid",
                                "recipients": ["c@d.invalid"],
                                PW: value,
                            }
                        ],
                    }
                )

    def test_ntfy_and_pushover_secrets_must_use_env_placeholders(self):
        def notifier(spec):
            return {**BASE, "notifiers": [spec]}

        with self.assertRaisesRegex(ConfigError, "ntfy notifier requires 'topic'"):
            parse_config(notifier({"type": "ntfy"}))
        for token in ("tk_literal", 123):
            with self.subTest(token=token), self.assertRaisesRegex(ConfigError, "ntfy token"):
                parse_config(notifier({"type": "ntfy", "topic": "alerts", "token": token}))
        # Like a Telegram chat id, the topic is not forced into the environment.
        parse_config(notifier({"type": "ntfy", "topic": "alerts"}))

        with self.assertRaisesRegex(ConfigError, "pushover notifier requires 'user'"):
            parse_config(notifier({"type": "pushover", "token": "${OPENCLAW_PUSHOVER_TOKEN}"}))
        for token in ("a" * 30, 123):
            with self.subTest(token=token), self.assertRaisesRegex(ConfigError, "pushover token"):
                parse_config(notifier({"type": "pushover", "token": token, "user": "u" * 30}))

    def test_load_integration_examples(self):
        import os

        examples = {
            "dublin_slack.json": {"OPENCLAW_SLACK_WEBHOOK_URL": "https://hooks.invalid/a"},
            "dublin_discord.json": {"OPENCLAW_DISCORD_WEBHOOK_URL": "https://discord.invalid/a"},
            "dublin_email.json": {
                "OPENCLAW_SMTP_USERNAME": "user",
                "OPENCLAW_SMTP_PASSWORD": "secret",
            },
            "dublin_ntfy.json": {"OPENCLAW_NTFY_TOPIC": "openclaw-test-topic"},
            "dublin_pushover.json": {
                "OPENCLAW_PUSHOVER_TOKEN": "a" * 30,
                "OPENCLAW_PUSHOVER_USER": "u" * 30,
            },
        }
        for name, env in examples.items():
            with self.subTest(example=name):
                os.environ.update(env)
                try:
                    config = load_config(
                        Path(__file__).resolve().parents[1] / "examples" / name
                    )
                finally:
                    for key in env:
                        del os.environ[key]
                self.assertEqual(len(config.notifiers), 1)
                self.assertEqual(len(config.watches), 1)
                build_notifier(config.notifiers[0])

    def test_load_dublin_example(self):
        config = load_config(Path(__file__).resolve().parents[1] / "examples" / "dublin.json")
        self.assertEqual(len(config.watches), 2)
        self.assertTrue(all(watch.city == "Dublin" for watch in config.watches))

    def test_load_dublin_auth_example(self):
        config = load_config(Path(__file__).resolve().parents[1] / "examples" / "dublin_auth.json")
        self.assertEqual(len(config.watches), 1)
        self.assertEqual(config.watches[0].options["auth"]["type"], "form")

    def test_load_dublin_visametric_example(self):
        config = load_config(
            Path(__file__).resolve().parents[1] / "examples" / "dublin_visametric.json"
        )
        self.assertEqual(len(config.watches), 1)
        watch = config.watches[0]
        self.assertEqual((watch.provider, watch.country_to), ("visametric", "DE"))
        requested = []

        def fake_get_json_with_auth(provider, watch, url, headers, auth):
            requested.append(url)
            return {"availableDates": []}

        with patch.object(HttpJsonProvider, "_get_json_with_auth", fake_get_json_with_auth):
            self.assertEqual(get_provider(watch.provider).fetch(watch), [])
        self.assertEqual(len(requested), 1)
        self.assertEqual(urlsplit(requested[0]).hostname, "visametric.example.invalid")

    def test_dublin_schengen_template_has_one_offline_watch_per_state(self):
        config = load_config(
            Path(__file__).resolve().parents[1] / "examples" / "dublin_schengen.json"
        )
        schengen = (
            "AT BE BG CH CZ DE DK EE ES FI FR GR HR HU IS IT LI LT LU LV MT NL NO PL PT RO SE SI SK"
        ).split()
        self.assertEqual(sorted(watch.country_to for watch in config.watches), sorted(schengen))

        requested = []

        def fake_get_json(provider, url, headers):
            requested.append(url)
            return []

        def fake_get_json_with_auth(provider, watch, url, headers, auth):
            requested.append(url)
            return []

        with patch.object(HttpJsonProvider, "_get_json", fake_get_json), patch.object(
            HttpJsonProvider, "_get_json_with_auth", fake_get_json_with_auth
        ):
            for watch in config.watches:
                with self.subTest(state=watch.country_to):
                    self.assertEqual((watch.country_from, watch.city), ("IE", "Dublin"))
                    self.assertTrue(str(watch.options.get("booking_url")).startswith("https://"))
                    # Every watch carries the options its adapter needs.
                    self.assertEqual(get_provider(watch.provider).fetch(watch), [])

        # Official websites are alert links only; the template never polls a live host.
        self.assertEqual(len(requested), len(config.watches))
        for url in requested:
            self.assertTrue(str(urlsplit(url).hostname).endswith("example.invalid"), url)

    def test_load_invalid_json(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(path)


class ModelTests(unittest.TestCase):
    def test_slot_key_is_stable_and_unique(self):
        watch = Watch("IE", "FR", "Dublin")
        first = Slot(watch, date(2026, 9, 14), "09:20")
        same = Slot(watch, date(2026, 9, 14), "09:20", booking_url="https://x.invalid")
        other = Slot(watch, date(2026, 9, 14), "10:20")
        self.assertEqual(first.key, same.key)
        self.assertNotEqual(first.key, other.key)

    def test_describe_contains_details(self):
        slot = Slot(Watch("IE", "FR", "Dublin"), date(2026, 9, 14), "09:20", seats=2)
        text = slot.describe()
        self.assertIn("2026-09-14 09:20", text)
        self.assertIn("Dublin", text)
        self.assertIn("2 seat(s)", text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
