"""Shared helpers for declarative Schengen portal adapters."""

from __future__ import annotations

import math
import re
import urllib.parse
from datetime import date, datetime
from typing import Any, Mapping

from ..auth import is_sensitive_query_key, normalize_query_key, redact_url, split_query_fields
from ..models import Slot, WaitlistStatus, Watch
from .base import AuthenticationError, ChallengeError, ProviderError, RateLimitError

#: Markers that identify CAPTCHA, anti-bot, or WAF interstitial responses.
CHALLENGE_MARKERS = (
    "captcha",
    "recaptcha",
    "hcaptcha",
    "turnstile",
    "are you a robot",
    "are you a human",
    "bot detection",
    "anti-bot",
    "cf-chl",
    "cf_chl",
    "just a moment",
    "attention required",
    "checking your browser",
)

CHALLENGE_HINT = (
    "portal returned a CAPTCHA/anti-bot challenge; Open Claw never solves or "
    "bypasses challenges — use a permitted endpoint or complete the challenge "
    "manually"
)

# Matched exactly after normalize_query_key, so "passportNumber" equals "passport_number".
# These links are what people open, so a broader match could break a booking link.
_PII_QUERY_KEYS = {
    "applicant",
    "application",
    "applicationid",
    "applicationnumber",
    "birthdate",
    "dob",
    "dateofbirth",
    "email",
    "emailaddress",
    "familyname",
    "firstname",
    "fullname",
    "givenname",
    "lastname",
    "mobile",
    "name",
    "passport",
    "passportnumber",
    "phone",
    "phonenumber",
    "reference",
    "surname",
}


def value_at(payload: Any, dotted_path: str | None, *, default: Any = None) -> Any:
    """Return a nested value from ``payload`` using dotted-path syntax."""
    if not dotted_path:
        return payload
    current = payload
    for part in dotted_path.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
            continue
        return default
    return current


def parse_slot_date(raw: Any, date_format: str) -> date:
    """Parse one slot date using the configured format."""
    try:
        return datetime.strptime(str(raw), date_format).date()
    except ValueError as exc:  # pragma: no cover - message asserted by callers
        raise ProviderError(f"cannot parse slot date: {exc}") from exc


def build_url(base_url: str, path: str, query: Mapping[str, Any] | None = None) -> str:
    """Join ``base_url`` and ``path`` and append ``query`` parameters."""
    url = urllib.parse.urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))
    if query:
        encoded = urllib.parse.urlencode(
            [(str(key), str(value)) for key, value in query.items() if value not in (None, "")]
        )
        if encoded:
            separator = "&" if urllib.parse.urlsplit(url).query else "?"
            url = f"{url}{separator}{encoded}"
    return url


def fallback_booking_url(options: Mapping[str, Any]) -> str:
    """Return the booking link for slots whose response carries none.

    A static ``booking_url`` wins; otherwise ``booking_path`` and
    ``booking_query`` are joined to ``base_url``.
    """
    booking_url = options.get("booking_url")
    if booking_url:
        return str(booking_url)
    return build_url(
        str(options.get("base_url") or ""),
        str(options.get("booking_path") or ""),
        dict(options.get("booking_query") or {}),
    )


def redact_booking_url(url: str | None) -> str | None:
    """Redact personal identifiers and credential material from booking links."""
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None

    netloc = parsed.netloc.rsplit("@", 1)[1] if "@" in parsed.netloc else parsed.netloc
    query_text = _redact_booking_query(parsed.query)
    fragment = parsed.fragment
    if "?" in fragment:
        route, fragment_query = fragment.split("?", 1)
        if route.startswith(("/", "!")):
            route = _redact_booking_query("route=" + route).removeprefix("route=")
        elif "=" in route:
            route = _redact_booking_query(route)
        fragment_query = _redact_booking_query(fragment_query)
        fragment = f"{route}?{fragment_query}" if fragment_query else route
    elif fragment.startswith(("/", "!")):
        fragment = _redact_booking_query("route=" + fragment).removeprefix("route=")
    elif "=" in fragment:
        fragment = _redact_booking_query(fragment)
    return urllib.parse.urlunsplit(
        (parsed.scheme, netloc, parsed.path, query_text, fragment)
    )


def _redact_booking_query(query: str) -> str:
    # A semicolon may be part of a value. Treat it as a separator only when
    # either neighboring field contains a credential or personal-data key.
    def sensitive(key: str) -> bool:
        return is_sensitive_query_key(key) or normalize_query_key(key) in _PII_QUERY_KEYS

    kept: list[str] = []
    for separator, field in split_query_fields(query, sensitive):
        raw_key, _, _ = field.partition("=")
        key = urllib.parse.unquote_plus(raw_key)
        if is_sensitive_query_key(key):
            continue
        if normalize_query_key(key) in _PII_QUERY_KEYS:
            field = raw_key + "=%3Credacted%3E"
        if kept:
            kept.append(separator)
        kept.append(field)
    return "".join(kept)


def looks_like_challenge(text: str) -> bool:
    """True when ``text`` contains a CAPTCHA/anti-bot challenge marker."""
    lowered = text.lower()
    return any(marker in lowered for marker in CHALLENGE_MARKERS)


def ensure_not_html(payload: Any, context_url: str) -> None:
    """Reject payloads that are HTML documents or snippets."""
    if isinstance(payload, str):
        lowered = payload.lstrip().lower()
        if lowered.startswith("<!doctype html") or lowered.startswith("<html"):
            if looks_like_challenge(lowered):
                raise ChallengeError(
                    f"{CHALLENGE_HINT} (from {redact_url(context_url)!r})"
                )
            raise ProviderError(
                f"response from {redact_url(context_url)!r} looks like an HTML page, not JSON — "
                "the portal may require sign in via a supported access path"
            )


def ensure_no_sign_in_wall(payload: Any, context_url: str) -> None:
    """Raise when payload appears to be a sign-in/captcha challenge response."""
    text_candidates: list[str] = []
    if isinstance(payload, Mapping):
        for key in ("message", "error", "detail", "status"):
            value = payload.get(key)
            if isinstance(value, str):
                text_candidates.append(value)
    elif isinstance(payload, str):
        text_candidates.append(payload)

    marker_text = "\n".join(text_candidates)
    if looks_like_challenge(marker_text):
        raise ChallengeError(f"{CHALLENGE_HINT} (from {redact_url(context_url)!r})")
    if isinstance(payload, Mapping) and (
        payload.get("authenticated") is False or payload.get("requiresLogin") is True
    ):
        raise AuthenticationError(
            f"portal response from {redact_url(context_url)!r} indicates sign-in is required"
        )
    marker_text = marker_text.lower()
    if "sign in" in marker_text or "login" in marker_text or "log in" in marker_text:
        raise AuthenticationError(
            f"portal response from {redact_url(context_url)!r} indicates sign-in is required"
        )


def coerce_seats(raw: Any, default: int = 1) -> int:
    """Convert seat-count values to integers."""
    try:
        seats = int(raw if raw is not None else default)
    except (TypeError, ValueError):
        seats = default
    return seats


def build_slot(
    watch: Watch,
    *,
    date_value: Any,
    date_format: str,
    slot_time: str | None,
    seats: int,
    booking_url: str | None,
) -> Slot | None:
    """Create a :class:`Slot`, skipping non-positive seat entries."""
    if seats <= 0:
        return None
    return Slot(
        watch=watch,
        slot_date=parse_slot_date(date_value, date_format),
        slot_time=slot_time,
        seats=seats,
        booking_url=redact_booking_url(booking_url),
    )


def http_status_from_error(exc: ProviderError) -> int | None:
    """Best-effort extraction of HTTP status code from provider error text."""
    match = re.search(r"HTTP\s+(\d{3})", str(exc))
    if not match:
        return None
    return int(match.group(1))


def clarify_http_error(exc: ProviderError, url: str) -> ProviderError:
    """Return a clearer error for rate limiting and portal outages.

    A :class:`RateLimitError` or :class:`ChallengeError` (either may carry the
    portal's ``Retry-After``) and errors without an HTTP 429 or 5xx status are
    returned unchanged.
    """
    if isinstance(exc, (RateLimitError, ChallengeError)):
        return exc
    status = http_status_from_error(exc)
    if status == 429:
        return RateLimitError(
            f"request to {redact_url(url)!r} was rate limited (HTTP 429); "
            "keep poll interval/jitter conservative"
        )
    if status is not None and 500 <= status <= 599:
        return ProviderError(
            f"request to {redact_url(url)!r} failed with HTTP {status}; "
            "portal appears temporarily unavailable"
        )
    return exc


def parse_waitlist(payload: Any, settings: Any) -> WaitlistStatus:
    """Read a waitlist status using the ``options.waitlist`` mapping.

    ``open_key`` and ``position_key`` are dotted paths. The list is open when
    the value at ``open_key`` equals ``open_value`` (default ``true``).
    """
    if not isinstance(settings, Mapping) or not settings.get("open_key"):
        raise ProviderError("waitlist mode needs the 'waitlist.open_key' option")
    missing = object()
    raw_open = value_at(payload, str(settings["open_key"]), default=missing)
    if raw_open is missing:
        raise ProviderError(f"response has no {settings['open_key']!r} value")
    position: int | None = None
    if settings.get("position_key"):
        raw_position = value_at(payload, str(settings["position_key"]))
        if raw_position is not None:
            if isinstance(raw_position, bool):
                raise ProviderError("waitlist position is not a whole number")
            try:
                if isinstance(raw_position, float) and not math.isfinite(raw_position):
                    raise ValueError("non-finite value is not a position")
                position = int(raw_position)
                if not isinstance(raw_position, str) and raw_position != position:
                    raise ValueError("fractional value is not a position")
            except (TypeError, ValueError, OverflowError) as exc:
                raise ProviderError("waitlist position is not a whole number") from exc
    return WaitlistStatus(open=raw_open == settings.get("open_value", True), position=position)
