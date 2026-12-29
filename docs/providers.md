# Providers and authentication

| Provider | Required options | Notes |
| --- | --- | --- |
| `mock` | none; optional `slots` or `file` | Offline demos and tests. Each slot sets a fixed `date` or `in_days` (days from today in UTC, so demos never go stale), plus optional `time`, `seats`, and `booking_url`. |
| `http-json` | `url` | Generic JSON list parser. |
| `vfs-global` | `base_url`, `availability_path`, `centre_code`, `category_code`, `mission_code` | Permitted JSON availability paths only. |
| `tlscontact` | `base_url`, `availability_path`, `location_code`, `category_code`, `destination_code` | Permitted JSON calendar paths only. |
| `bls-international` | `base_url`, `availability_path`, `centre_code`, `category_code`, `mission_code` | Permitted JSON availability paths only. |
| `visametric` | `base_url`, `availability_path`, `office_code`, `service_code`, `mission_code` | Permitted JSON availability paths only. |

`http-json` supports `headers`, `items_key`, `date_key` (default `date`),
`date_format` (default `%Y-%m-%d`), `time_key`, `seats_key`, `booking_url`, and
`auth`. Zero-seat entries are ignored. `headers` are sent only to `url`: without
`auth` a redirect is followed without them, and with `auth` a redirect is
refused, so set `url` to the final address. As with the partner adapters,
personal fields in booking links, such as `passportNumber` or `email` query
parameters, are replaced with `<redacted>`.

The partner adapters additionally support `sub_category_code`, static `query`
and `headers`, `booking_path`/`booking_query`, and a declarative `response`
mapping (`items_path`, date/time/seats keys, and related shape settings).
A slot whose response carries no booking link of its own links to `booking_url`
when set, such as a portal's public booking page, and otherwise to
`booking_path` and `booking_query` joined to `base_url`. `booking_url` is only
shown in alerts; it is never requested.

`visametric` sends `office_code`, `service_code`, optional `sub_category_code`,
and `mission_code` as the `officeCode`, `serviceCode`, `visaSubCategoryCode`,
and `missionCode` query parameters; rename them with `office_param`,
`service_param`, `sub_category_param`, and `mission_param`. By default it reads
`availableDates`, a list of days each with a `date` and an optional `times`
list. A time is either a string such as `"09:30"` or an object with `time`,
`quota` (seats), and `bookingUrl`. A day without `times` is one slot with the
day's `quota`. Days with `"available": false` are skipped. Override these with
`response` keys `items_path`, `date_key`, `date_format`, `available_key`,
`times_key`, `time_key`, `seats_key`, and `booking_url_key`. These defaults are
placeholders, not a documented VisaMetric API; map them to the endpoint you are
permitted to poll.

## Authentication

Authentication is lazy and in-memory. Sessions and tokens are reused across
cycles. A 401/403, login redirect, or expired token triggers one re-authentication
and one retry. Credentials are never written to state.

Form authentication posts configured fields and optionally extracts CSRF:

```jsonc
"auth": {
  "type": "form",
  "login_url": "https://portal.example/login",
  "fields": {"username": "${OPENCLAW_USER}", "password": "${OPENCLAW_PASS}"},
  "encoding": "form",
  "csrf": {"url": "https://portal.example/login", "regex": "value=\"([^\"]+)\"", "field": "_csrf"},
  "success_status": [200, 302]
}
```

Token auth posts `body`, reads `token_key` (dotted paths supported), optionally
reads `expires_key`, and applies `header`/`header_format`. Basic auth uses
`username` and `password`. All credential values should come from environment
variables.

```jsonc
"auth": {
  "type": "token",
  "login_url": "https://portal.example/api/auth",
  "body": {"email": "${OPENCLAW_USER}", "password": "${OPENCLAW_PASS}"},
  "token_key": "access_token",
  "expires_key": "expires_in",
  "header": "Authorization",
  "header_format": "Bearer {token}"
}
```

```jsonc
"auth": {
  "type": "basic",
  "username": "${OPENCLAW_USER}",
  "password": "${OPENCLAW_PASS}"
}
```

Adapters reject sign-in pages, malformed payloads, and CAPTCHA/anti-bot gates.
They do not circumvent controls. A detected CAPTCHA, anti-bot, or WAF challenge
raises `ChallengeError` and is reported as a provider-health warning so an
operator can intervene manually. Confirm portal terms and local law and stop
polling when requested.

## Rate limits and Retry-After

The HTTP providers (`http-json`, `vfs-global`, `tlscontact`,
`bls-international`, and `visametric`) raise `RateLimitError`, a `ProviderError` subclass, when a
portal answers HTTP 429, or answers HTTP 503 with a `Retry-After` header (even
an empty or malformed one). This applies to slot requests and to login, CSRF,
and token requests. A rate-limited login is not retried.
`RateLimitError.retry_after` holds the requested delay in seconds, parsed from
either a number of seconds or an HTTP date. It is `None` when the header is
missing or invalid. When such a 429 or 503 response is a CAPTCHA or anti-bot
challenge, the provider raises `ChallengeError` instead, with the same
`retry_after`; the challenge still counts toward the health warning.

The monitor then pauses that watch until the requested time, counted from when
the portal answered and capped at 24 hours, and stores the pause in the state
file. Later cycles and scheduled runs skip the watch until the pause ends. A
custom provider can do the same by raising
`RateLimitError(message, retry_after=seconds)` or
`ChallengeError(message, retry_after=seconds)`:

```python
from openclaw import RateLimitError

raise RateLimitError("portal asked us to slow down", retry_after=300)
```

Without a usable `Retry-After`, the watch simply fails that cycle and is polled
again on the next one. Keep `poll_interval` and `jitter` conservative either way.

## Waitlists

Some centres run a waiting list instead of an open calendar. A watch with
`"mode": "waitlist"` alerts when the list opens or your position changes;
closing is only logged. Open Claw never joins a list or confirms a place.

`http-json` reads a JSON object from `url`; keys may be dotted paths:

```json
{"country_from": "IE", "country_to": "ES", "city": "Dublin", "mode": "waitlist",
 "provider": "http-json",
 "options": {"url": "https://portal.example/waitlist",
             "waitlist": {"open_key": "status", "open_value": "OPEN", "position_key": "position"}}}
```

`open_value` defaults to `true`. `mock` takes `{"open": true, "position": 12}`.
The other built-in providers reject waitlist mode, because no permitted waitlist endpoint
is known for them. Offline configuration validation checks these built-in
waitlist settings; `http-json` also checks its paths before making a request.
Private providers define their own waitlist options.

## Adding a provider

An adapter turns one permitted endpoint into `Slot` values, using only the
standard library. The CLI does not load plugins, so for a private adapter,
register it in a small script and start the CLI from there:

```python
# my_watch.py: python my_watch.py --config config.json --once
import json
import sys
import urllib.error
import urllib.request
from datetime import date

from openclaw import Provider, ProviderError, RateLimitError, Slot, register_provider
from openclaw.cli import main


def parse(payload, watch):
    try:
        return [
            Slot(watch=watch, slot_date=date.fromisoformat(day["date"]),
                 slot_time=day.get("time"), seats=int(day.get("seats", 1)))
            for day in payload["days"]
        ]
    except (KeyError, TypeError, ValueError) as exc:
        raise ProviderError("unexpected calendar format") from exc


class MyPortalProvider(Provider):
    name = "my-portal"

    def fetch(self, watch):
        try:
            with urllib.request.urlopen(watch.options["url"], timeout=20) as response:
                return parse(json.load(response), watch)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 429:
                raise RateLimitError("my-portal asked us to slow down") from exc
            raise ProviderError(f"my-portal answered HTTP {exc.code}") from exc
        except (OSError, ValueError) as exc:
            raise ProviderError("my-portal request failed") from exc


register_provider(MyPortalProvider.name, MyPortalProvider)

if __name__ == "__main__":
    sys.exit(main())
```

The contract:

- Return an empty list when there are no slots. Raise `ProviderError` for
  anything unexpected, so an outage never looks like an empty calendar.
- Raise `ChallengeError` for a CAPTCHA or anti-bot page and `RateLimitError` for
  HTTP 429. Never work around either.
- Only read. Do not book, hold, submit forms, or join lists.
- Keep parsing separate from requests, and keep credentials and personal data
  out of errors and booking links.
- To support waitlists, override `fetch_waitlist` and return a `WaitlistStatus`.

To contribute an adapter, add it to `openclaw/providers/`, document the terms
that permit polling, and add offline fixtures for normal, empty, malformed, and
sign-in responses; see [CONTRIBUTING.md](../CONTRIBUTING.md).

### iDATA

There is no iDATA adapter. iDATA runs visa centres in Türkiye for
[Germany](https://de-tr-appointment.idata.com.tr/) and
[Italy](https://it-tr-appointment.idata.com.tr/). A web search in December 2026
found no public or documented availability API; booking appears to need a
personal account with passport details. If iDATA permits you to poll an
endpoint, use `http-json` or an adapter like the one above.
