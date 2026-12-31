"""Generic HTTP/JSON provider.

Most public appointment portals expose (or are fronted by) a JSON endpoint that
lists open days for a centre. Rather than hard-coding one portal, this provider
is configured declaratively so a new consulate can be watched by editing the
config file only.

Expected ``options``::

    {
      "url": "https://example.org/api/slots?centre=dublin",
      "headers": {"Accept": "application/json"},
      "items_key": "dates",          # optional: key holding the list
      "date_key": "date",
      "date_format": "%Y-%m-%d",
      "time_key": "time",            # optional
      "seats_key": "available",      # optional
      "booking_url": "https://example.org/book"
    }

A watch in ``waitlist`` mode instead reads ``"waitlist": {"open_key": "list.open",
"position_key": "list.position"}`` (dotted paths) from the same endpoint.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Mapping

from ..auth import (
    MAX_RESPONSE_BYTES,
    Session,
    lower_headers,
    raise_if_rate_limited,
    redact_url,
    requested_delay,
)
from ..models import Slot, WaitlistStatus, Watch
from ._portal_common import (
    CHALLENGE_HINT,
    looks_like_challenge,
    parse_waitlist,
    redact_booking_url,
)
from .base import (
    AuthenticationError,
    ChallengeError,
    Provider,
    ProviderError,
    register_provider,
)

DEFAULT_TIMEOUT = 20.0
UNSUPPORTED_WAITLIST_PROVIDERS = frozenset(
    ("vfs-global", "tlscontact", "bls-international", "visametric")
)


def validate_waitlist_settings(settings: Any) -> None:
    """Validate the response paths before requesting a waitlist endpoint."""
    if not isinstance(settings, Mapping):
        raise ProviderError("waitlist mode needs the 'waitlist.open_key' option")
    for key in ("open_key", "position_key"):
        if key == "position_key" and key not in settings:
            continue
        path = settings.get(key)
        if not isinstance(path, str) or not path or any(not part for part in path.split(".")):
            raise ProviderError(f"waitlist.{key} must be a non-empty dotted path")


class HttpJsonProvider(Provider):
    """Fetch slots from a JSON HTTP endpoint described by the watch options."""

    name = "http-json"

    def __init__(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.timeout = timeout
        self._sessions: dict[str, Session] = {}

    def fetch(self, watch: Watch) -> list[Slot]:
        options = dict(watch.options)
        items = self._extract_items(self._payload(watch), options.get("items_key"))
        return self._build_slots(watch, items, options)

    def fetch_waitlist(self, watch: Watch) -> WaitlistStatus:
        if self.name in UNSUPPORTED_WAITLIST_PROVIDERS:
            raise ProviderError(f"provider {self.name!r} does not support waitlist mode")
        settings = watch.options.get("waitlist")
        validate_waitlist_settings(settings)
        return parse_waitlist(self._payload(watch), settings)

    def _payload(self, watch: Watch) -> Any:
        options = dict(watch.options)
        url = options.get("url")
        if not url:
            raise ProviderError(f"watch {watch.label} is missing the 'url' option")

        headers = options.get("headers") or {}
        auth = options.get("auth") or {"type": "none"}
        if str(auth.get("type", "none")).lower() == "none":
            return self._get_json(url, headers)
        return self._get_json_with_auth(watch, url, headers, auth)

    def _session_for(self, watch: Watch, auth: dict[str, Any]) -> Session:
        key = "|".join(
            [
                watch.country_from,
                watch.country_to,
                watch.city,
                watch.visa_category,
                str(auth.get("type", "none")).lower(),
                str(auth.get("login_url", "")),
            ]
        )
        if key not in self._sessions:
            self._sessions[key] = Session(auth, timeout=self.timeout)
        return self._sessions[key]

    def _get_json(self, url: str, headers: dict[str, str]) -> Any:
        scheme = urllib.parse.urlparse(url).scheme.lower()
        if scheme not in ("http", "https"):
            raise ProviderError(f"unsupported URL scheme {scheme!r} for {redact_url(url)!r}")

        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        for key, value in headers.items():
            # Configured headers may hold an API key, so a redirect target never receives them.
            # Dropping a same-named default lets a configured Accept win on Python 3.13+.
            request.remove_header(key.capitalize())
            request.add_unredirected_header(key, value)
        try:
            with urllib.request.urlopen(  # noqa: S310 - scheme validated above
                request, timeout=self.timeout
            ) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read(MAX_RESPONSE_BYTES + 1)
            finally:
                exc.close()
            response_headers = lower_headers(exc.headers)
            self._raise_if_challenge(url, raw, exc.code, response_headers)
            raise_if_rate_limited(url, exc.code, response_headers)
            raise ProviderError(
                f"request to {redact_url(url)!r} failed: HTTP {exc.code}"
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise ProviderError(f"request to {redact_url(url)!r} failed: {exc}") from exc

        if len(raw) > MAX_RESPONSE_BYTES:
            raise ProviderError(f"response from {redact_url(url)!r} is too large")
        return self._decode_json(url, raw)

    def _get_json_with_auth(
        self, watch: Watch, url: str, headers: dict[str, str], auth: dict[str, Any]
    ) -> Any:
        session = self._session_for(watch, auth)
        try:
            status, raw = self._authenticated_request(session, url, headers, force=False)
        except AuthenticationError as exc:
            return self._retry_after_auth_failure(watch, session, url, headers, exc)

        if status >= 400:
            self._raise_if_challenge(url, raw, status, session.last_headers)
        if status in (401, 403):
            return self._retry_after_auth_failure(watch, session, url, headers, None)
        if status >= 400:
            raise_if_rate_limited(url, status, session.last_headers)
            raise ProviderError(f"request to {redact_url(url)!r} failed: HTTP {status}")
        return self._decode_json(url, raw)

    def _authenticated_request(
        self, session: Session, url: str, headers: dict[str, str], *, force: bool
    ) -> tuple[int, bytes]:
        session.ensure_authenticated(force=force)
        return session.request(
            url,
            headers={"Accept": "application/json", **headers},
            expect_json=True,
        )

    def _retry_after_auth_failure(
        self,
        watch: Watch,
        session: Session,
        url: str,
        headers: dict[str, str],
        original: AuthenticationError | None,
    ) -> Any:
        try:
            status, raw = self._authenticated_request(session, url, headers, force=True)
        except AuthenticationError as exc:
            raise AuthenticationError(
                f"session expired and re-login failed for watch {watch.label!r}"
            ) from (original or exc)

        if status >= 400:
            self._raise_if_challenge(url, raw, status, session.last_headers)
        if status in (401, 403):
            raise AuthenticationError(
                f"session expired and re-login failed for watch {watch.label!r}: HTTP {status}"
            ) from original
        if status >= 400:
            raise_if_rate_limited(url, status, session.last_headers)
            raise ProviderError(f"request to {redact_url(url)!r} failed: HTTP {status}")
        return self._decode_json(url, raw)

    @staticmethod
    def _raise_if_challenge(
        url: str,
        raw: bytes,
        status: int | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        text = raw.decode("utf-8", "replace")
        if looks_like_challenge(text):
            # A challenge served with 429/503 keeps the portal's requested delay.
            raise ChallengeError(
                f"{CHALLENGE_HINT} (from {redact_url(url)!r})",
                retry_after=requested_delay(status, headers or {}) if status else None,
            )

    @staticmethod
    def _decode_json(url: str, raw: bytes) -> Any:
        stripped = raw.lstrip().lower()
        if stripped.startswith(b"<!doctype html") or stripped.startswith(b"<html"):
            HttpJsonProvider._raise_if_challenge(url, stripped)
            raise ProviderError(
                f"response from {redact_url(url)!r} looks like an HTML page, not JSON — "
                "the portal may require sign in (configure an 'auth' block)"
            )
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderError(f"response from {redact_url(url)!r} is not valid JSON: {exc}") from exc

    @staticmethod
    def _extract_items(payload: Any, items_key: str | None) -> list[Any]:
        if items_key:
            if not isinstance(payload, dict) or items_key not in payload:
                raise ProviderError(f"response has no {items_key!r} key")
            payload = payload[items_key]
        if not isinstance(payload, list):
            raise ProviderError("expected a list of slots in the response")
        return payload

    @staticmethod
    def _build_slots(watch: Watch, items: list[Any], options: dict[str, Any]) -> list[Slot]:
        date_key = options.get("date_key", "date")
        date_format = options.get("date_format", "%Y-%m-%d")
        time_key = options.get("time_key")
        seats_key = options.get("seats_key")
        booking_url = options.get("booking_url")

        slots: list[Slot] = []
        for item in items:
            if not isinstance(item, dict) or date_key not in item:
                raise ProviderError(f"slot entry is missing the {date_key!r} key")
            try:
                slot_date = datetime.strptime(str(item[date_key]), date_format).date()
            except ValueError as exc:
                raise ProviderError(f"cannot parse slot date: {exc}") from exc

            seats = 1
            if seats_key:
                try:
                    seats = int(item.get(seats_key, 1))
                except (TypeError, ValueError):
                    seats = 1
            if seats <= 0:
                continue

            slot_time = None
            if time_key and item.get(time_key):
                slot_time = str(item[time_key])

            link = item.get("url") or booking_url
            slots.append(
                Slot(
                    watch=watch,
                    slot_date=slot_date,
                    slot_time=slot_time,
                    booking_url=redact_booking_url(str(link)) if link else None,
                    seats=seats,
                )
            )
        return slots


register_provider(HttpJsonProvider.name, HttpJsonProvider)
