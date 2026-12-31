"""Interactive config generator: ``python -m openclaw --init``.

It makes no network requests and never asks for a secret: secrets are written
as ``${VAR}`` references for the user to set in the environment.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Sequence

from .auth import is_sensitive_query_key, normalize_query_key
from .config import ENV_PATTERN, ConfigError, parse_config
from .notifiers import NotifierError, build_notifier

PLACEHOLDER = "https://example.invalid/placeholder"

PROVIDERS: tuple[tuple[str, str], ...] = (
    ("mock", "offline demo, to try Open Claw first"),
    ("http-json", "any JSON endpoint you are entitled to poll"),
    ("vfs-global", "VFS Global"),
    ("tlscontact", "TLScontact"),
    ("bls-international", "BLS International"),
    ("visametric", "VisaMetric"),
)
#: Options each portal adapter needs, besides its base URL and availability path.
PORTAL_CODES = {
    "vfs-global": ("centre_code", "category_code", "mission_code"),
    "bls-international": ("centre_code", "category_code", "mission_code"),
    "tlscontact": ("location_code", "category_code", "destination_code"),
    "visametric": ("office_code", "service_code", "mission_code"),
}
#: Settings of each notifier that need no answers from the user.
NOTIFIERS: tuple[tuple[str, str, dict[str, Any]], ...] = (
    ("console", "print alerts in the terminal", {}),
    ("telegram", "Telegram bot", {"bot_token": "${TELEGRAM_BOT_TOKEN}", "chat_id": "${TELEGRAM_CHAT_ID}"}),
    ("ntfy", "ntfy phone notifications", {"topic": "${NTFY_TOPIC}"}),
    ("pushover", "Pushover", {"token": "${PUSHOVER_TOKEN}", "user": "${PUSHOVER_USER}"}),
    ("email", "email through your SMTP server", {}),
    ("slack", "Slack incoming webhook", {"webhook_url": "${SLACK_WEBHOOK_URL}"}),
    ("discord", "Discord webhook", {"webhook_url": "${DISCORD_WEBHOOK_URL}"}),
    ("webhook", "your own JSON webhook", {"url": "${OPENCLAW_WEBHOOK_URL}"}),
    ("file", "append to a JSON Lines file", {"path": ".openclaw/alerts.jsonl"}),
)

Ask = Callable[[str], str]
Say = Callable[[str], None]
Check = Callable[[str], Any]


def run_wizard(path: Path, ask: Ask = input, say: Say = print) -> bool:
    """Ask for the settings and write them to ``path``; return whether it was written."""
    say("This creates an Open Claw config. Press Enter to accept a [default].")
    say("Open Claw only watches and notifies: it never books, holds, or fills in forms.")
    say("Never type passwords or tokens here; secrets are read from environment variables.")
    say("")
    try:
        if path.exists() and not _confirm(ask, say, f"{path} exists. Replace it?", False):
            say("Nothing was changed.")
            return False
        config = _questions(ask, say)
    except (EOFError, KeyboardInterrupt) as exc:
        raise ConfigError("setup cancelled; nothing was written") from exc
    _validate(config)
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(json.dumps(config, indent=2, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    except OSError as exc:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass
        raise ConfigError(f"cannot write {path}: {exc}") from exc
    _next_steps(config, path, say)
    return True


def _questions(ask: Ask, say: Say) -> dict[str, Any]:
    config: dict[str, Any] = {"poll_interval": 900, "jitter": 180}
    watch: dict[str, Any] = {
        "country_from": _text(ask, say, "Country you apply from (2 letters)", "IE", _country),
        "country_to": _text(ask, say, "Schengen country you apply to (2 letters)", None, _country),
        "city": _text(ask, say, "City of the visa centre", "Dublin"),
        "visa_category": _text(ask, say, "Visa category", "short-stay"),
    }
    provider = _choose(ask, say, "Who runs the appointments?", PROVIDERS)
    watch["provider"] = provider
    options = _provider_options(ask, say, provider)

    travellers = _text(
        ask, say, "Travellers applying together, comma-separated (blank for just you)", "", _names
    )
    if travellers:
        config["traveller_groups"] = {"travellers": travellers}
        watch["travellers"] = "travellers"
    if provider == "http-json":
        seats_key = _text(ask, say, "Field with the number of free places (blank if none)", "")
        if seats_key:
            options["seats_key"] = seats_key
        elif len(travellers) > 1:
            say(
                "Warning: without that field every slot counts as 1 place, so a group "
                "of travellers never gets an alert."
            )
    watch["options"] = options

    for key, question in (
        ("earliest", "Earliest useful date, YYYY-MM-DD (blank for any)"),
        ("latest", "Latest useful date, YYYY-MM-DD (blank for any)"),
    ):
        value = _text(ask, say, question, "", _checked_setting(config, watch, key))
        if value:
            config[key] = value
    weekdays = _text(
        ask,
        say,
        "Useful weekdays, such as mon,tue (blank for any)",
        "",
        _checked_setting(config, watch, "weekdays", _split),
    )
    if weekdays:
        config["weekdays"] = weekdays
    zone = _text(
        ask,
        say,
        "Timezone of the centre, such as Europe/Dublin (blank to skip)",
        "",
        _checked_setting(config, watch, "timezone"),
    )
    if zone:
        config["timezone"] = zone
    if _confirm(ask, say, "Add a document checklist?", True):
        watch["checklist"] = True
    if _confirm(ask, say, "Add a calendar entry to slot alerts?", True):
        config["calendar"] = True

    kind = _choose(
        ask, say, "How should alerts reach you?", [(name, text) for name, text, _ in NOTIFIERS]
    )
    config["notifiers"] = [_notifier(ask, say, kind)]
    config["state_file"] = _text(ask, say, "State file", ".openclaw/state.json")
    config["watches"] = [watch]
    return config


def _provider_options(ask: Ask, say: Say, provider: str) -> dict[str, Any]:
    if provider == "mock":
        return {"slots": [{"in_days": 14, "time": "09:20", "seats": 9}]}
    say("Only use an endpoint you are entitled to poll, and follow the portal's terms.")
    say("The defaults below are placeholders that do not work until you replace them.")
    options: dict[str, Any] = {}
    if provider == "http-json":
        options["url"] = _text(
            ask, say, "Availability URL", "https://example.invalid/availability", _url
        )
        items_key = _text(ask, say, "Field holding the list of dates (blank if top level)", "")
        if items_key:
            options["items_key"] = items_key
        options["date_key"] = _text(ask, say, "Field with the date", "date")
        time_key = _text(ask, say, "Field with the time (blank if none)", "")
        if time_key:
            options["time_key"] = time_key
    else:
        options["base_url"] = _text(ask, say, "Portal base URL", "https://example.invalid", _base_url)
        options["availability_path"] = _text(ask, say, "Availability path", "/availability", _path)
        for key in PORTAL_CODES[provider]:
            options[key] = _text(ask, say, key.replace("_", " ").capitalize())
    booking = _text(ask, say, "Booking page to link in alerts (blank for none)", "", _optional_url)
    if booking:
        options["booking_url"] = booking
    say("If the endpoint needs a login, add 'auth' later: see docs/providers.md.")
    return options


def _notifier(ask: Ask, say: Say, kind: str) -> dict[str, Any]:
    spec: dict[str, Any] = {"type": kind, **next(item for name, _, item in NOTIFIERS if name == kind)}
    if kind == "email":
        spec["host"] = _text(ask, say, "SMTP server")
        spec["port"] = _text(ask, say, "SMTP port", "587", _port)
        if spec["port"] == 465:
            spec["use_ssl"] = True
        spec["username"] = "${SMTP_USERNAME}"
        spec["password"] = "${SMTP_PASSWORD}"
        spec["sender"] = _text(ask, say, "Send from address", None, _address)
        spec["recipients"] = [_text(ask, say, "Send to address", None, _address)]
    return spec


def _validate(config: dict[str, Any]) -> None:
    """Check the config as a run would; notifiers get placeholders for their secrets."""
    parse_config(config)
    try:
        for spec in config["notifiers"]:
            build_notifier(_fill_placeholders(spec))
    except NotifierError as exc:
        raise ConfigError(str(exc)) from exc


def _fill_placeholders(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        key: ENV_PATTERN.sub(PLACEHOLDER, value) if isinstance(value, str) else value
        for key, value in spec.items()
    }


def _next_steps(config: dict[str, Any], path: Path, say: Say) -> None:
    say("")
    say(f"Wrote {path}.")
    names = sorted({match.group(1) for match in ENV_PATTERN.finditer(json.dumps(config))})
    if names:
        say("Set these environment variables before running it:")
        for name in names:
            say(f"  export {name}='...'")
    command = f'python -m openclaw --config "{path}"'
    say("Then:")
    say(f"  {command} --validate-config")
    say(f"  {command} --test-notifiers")
    say(f"  {command} --once --bootstrap")


def _text(
    ask: Ask, say: Say, question: str, default: str | None = None, check: Check | None = None
) -> Any:
    """Ask until the answer passes ``check``; return what ``check`` returns."""
    hint = f" [{default}]" if default else ""
    while True:
        answer = ask(f"{question}{hint}: ").strip() or (default or "")
        if not answer and default is None:
            say("  Please enter a value.")
            continue
        if check is None:
            return answer
        try:
            return check(answer)
        except ValueError as exc:
            say(f"  {exc}")


def _confirm(ask: Ask, say: Say, question: str, default: bool) -> bool:
    def check(answer: str) -> bool:
        if answer.lower() in ("y", "yes"):
            return True
        if answer.lower() in ("n", "no"):
            return False
        raise ValueError("Please answer y or n.")

    return bool(_text(ask, say, f"{question} (y/n)", "y" if default else "n", check))


def _choose(ask: Ask, say: Say, question: str, choices: Sequence[tuple[str, str]]) -> str:
    say(question)
    for number, (name, text) in enumerate(choices, start=1):
        say(f"  {number}. {name} - {text}")

    def check(answer: str) -> str:
        names = [name for name, _ in choices]
        if answer.lower() in names:
            return answer.lower()
        if answer.isascii() and answer.isdigit() and 1 <= int(answer) <= len(names):
            return names[int(answer) - 1]
        raise ValueError(f"Please enter a number from 1 to {len(names)}.")

    return str(_text(ask, say, "Choice", "1", check))


def _checked_setting(
    config: dict[str, Any], watch: dict[str, Any], key: str, convert: Check = str
) -> Check:
    """Check one answer with the real config parser, so the rules never differ."""

    def check(answer: str) -> Any:
        if not answer:
            return ""
        value = convert(answer)
        try:
            parse_config({**config, key: value, "watches": [{**watch, "options": {}}]})
        except ConfigError as exc:
            raise ValueError(str(exc)) from exc
        return value

    return check


def _country(answer: str) -> str:
    if not re.fullmatch(r"[A-Za-z]{2}", answer):
        raise ValueError("Please use a two-letter country code, such as IE or FR.")
    return answer.upper()


def _split(answer: str) -> list[str]:
    return [part.strip() for part in answer.split(",") if part.strip()]


def _names(answer: str) -> list[str]:
    names = _split(answer)
    if len(set(names)) != len(names):
        raise ValueError("Please give each traveller a different name.")
    return names


def _port(answer: str) -> int:
    if not (answer.isascii() and answer.isdigit() and 1 <= int(answer) <= 65535):
        raise ValueError("Please enter a port from 1 to 65535.")
    return int(answer)


def _address(answer: str) -> str:
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", answer):
        raise ValueError("Please enter an email address.")
    return answer


def _path(answer: str) -> str:
    _refuse_secrets(answer)
    return answer


def _optional_url(answer: str) -> str:
    return _url(answer) if answer else ""


def _base_url(answer: str) -> str:
    answer = _url(answer)
    if urllib.parse.urlsplit(answer).query:
        raise ValueError("Portal base URLs cannot contain query parameters.")
    return answer


def _url(answer: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(answer)
        valid = parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Please enter a full http(s) address.")
    _refuse_secrets(answer)
    return answer


def _refuse_secrets(url: str) -> None:
    """Refuse a URL holding a password or key, unless it is a ``${VAR}`` reference.

    Broader than log redaction: any name ending in "key" counts, because a
    wrong guess only asks the user to use a variable.
    """
    parsed = urllib.parse.urlsplit(url)
    values = urllib.parse.parse_qsl(parsed.query.replace(";", "&"), keep_blank_values=True)

    fragment = parsed.fragment
    if "?" in fragment:
        fragment_route, fragment_query = fragment.split("?", 1)
        values += urllib.parse.parse_qsl(
            "&".join(field for field in re.split(r"[;&]", fragment_route) if "=" in field),
            keep_blank_values=True,
        )
        values += urllib.parse.parse_qsl(
            fragment_query.replace(";", "&"), keep_blank_values=True
        )
    elif fragment:
        values += urllib.parse.parse_qsl(
            "&".join(field for field in re.split(r"[;&]", fragment) if "=" in field),
            keep_blank_values=True,
        )
    if "@" in parsed.netloc or any(
        (
            ENV_PATTERN.search(key)
            or is_sensitive_query_key(key)
            or normalize_query_key(key).endswith("key")
        )
        and not ENV_PATTERN.fullmatch(value)
        for key, value in values
    ):
        raise ValueError(
            "That address contains a secret. Put it in an environment variable and "
            "write, for example, ?api_key=${OPENCLAW_API_KEY}."
        )
