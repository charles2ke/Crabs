"""VisaMetric availability adapter."""

from __future__ import annotations

from typing import Any, Mapping

from ..models import Slot, Watch
from .base import Provider, ProviderError, register_provider
from .http_json import HttpJsonProvider
from ._portal_common import (
    build_slot,
    build_url,
    clarify_http_error,
    coerce_seats,
    ensure_no_sign_in_wall,
    ensure_not_html,
    fallback_booking_url,
    value_at,
)


class VisametricProvider(HttpJsonProvider, Provider):
    """Fetch slots from VisaMetric-style availability JSON endpoints."""

    name = "visametric"

    def fetch(self, watch: Watch) -> list[Slot]:
        options = dict(watch.options)
        base_url = str(options.get("base_url") or "")
        availability_path = str(options.get("availability_path") or "")
        if not base_url or not availability_path:
            raise ProviderError(
                f"watch {watch.label!r} is missing 'base_url' or 'availability_path' options"
            )
        missing = [
            key for key in ("office_code", "service_code", "mission_code") if not options.get(key)
        ]
        if missing:
            raise ProviderError(
                f"watch {watch.label!r} is missing required VisaMetric option(s): {', '.join(missing)}"
            )

        query = dict(options.get("query") or {})
        query[str(options.get("office_param", "officeCode"))] = options.get("office_code")
        query[str(options.get("service_param", "serviceCode"))] = options.get("service_code")
        query[str(options.get("sub_category_param", "visaSubCategoryCode"))] = options.get(
            "sub_category_code"
        )
        query[str(options.get("mission_param", "missionCode"))] = options.get("mission_code")

        url = build_url(base_url, availability_path, query)
        headers = dict(options.get("headers") or {})
        auth = dict(options.get("auth") or {"type": "none"})
        try:
            payload = self._get_json_with_auth(watch, url, headers, auth)
        except ProviderError as exc:
            clarified = clarify_http_error(exc, url)
            if clarified is exc:
                raise
            raise clarified from exc
        return parse_visametric_availability(watch, payload, options, request_url=url)


def parse_visametric_availability(
    watch: Watch,
    payload: Any,
    options: Mapping[str, Any],
    *,
    request_url: str,
) -> list[Slot]:
    """Convert a VisaMetric-style availability payload into :class:`Slot` entries.

    Each day entry carries a date and either a list of times (strings or
    objects) or a day-level seat count. Days marked unavailable are skipped.
    """
    ensure_not_html(payload, request_url)
    ensure_no_sign_in_wall(payload, request_url)

    response = dict(options.get("response") or {})
    items = value_at(payload, str(response.get("items_path", "availableDates")), default=payload)
    if not isinstance(items, list):
        raise ProviderError("VisaMetric response does not contain a list of available dates")

    date_key = str(response.get("date_key", "date"))
    date_format = str(response.get("date_format", "%Y-%m-%d"))
    available_key = str(response.get("available_key", "available"))
    times_key = str(response.get("times_key", "times"))
    time_key = str(response.get("time_key", "time"))
    seats_key = str(response.get("seats_key", "quota"))
    booking_key = str(response.get("booking_url_key", "bookingUrl"))
    default_booking_url = fallback_booking_url(options)

    slots: list[Slot] = []
    for day in items:
        if not isinstance(day, Mapping) or date_key not in day:
            raise ProviderError(f"VisaMetric date entry is missing required {date_key!r}")

        if available_key in day and not bool(day.get(available_key)):
            continue

        day_seats = coerce_seats(day.get(seats_key), 1)
        day_booking_url = str(day.get(booking_key) or default_booking_url)
        times = day.get(times_key)
        if times is not None and not isinstance(times, list):
            raise ProviderError(f"VisaMetric {times_key!r} must be a list")
        if isinstance(times, list):
            for entry in times:
                if isinstance(entry, str):
                    slot_time: str | None = entry or None
                    seats = day_seats
                    booking_url = day_booking_url
                elif isinstance(entry, Mapping):
                    slot_time = str(entry.get(time_key)) if entry.get(time_key) else None
                    seats = coerce_seats(entry.get(seats_key), day_seats)
                    booking_url = str(entry.get(booking_key) or day_booking_url)
                else:
                    raise ProviderError("VisaMetric time entries must be strings or objects")
                slot = build_slot(
                    watch,
                    date_value=day[date_key],
                    date_format=date_format,
                    slot_time=slot_time,
                    seats=seats,
                    booking_url=booking_url,
                )
                if slot:
                    slots.append(slot)
            continue

        slot = build_slot(
            watch,
            date_value=day[date_key],
            date_format=date_format,
            slot_time=str(day.get(time_key)) if day.get(time_key) else None,
            seats=day_seats,
            booking_url=day_booking_url,
        )
        if slot:
            slots.append(slot)
    return slots


register_provider(VisametricProvider.name, VisametricProvider)
