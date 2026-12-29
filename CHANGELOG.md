# Changelog

All notable changes are documented here in [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
format. This project follows semantic versioning.

## [Unreleased]

### Fixed
- Reject non-positive and non-finite Telegram notifier timeouts during configuration.
- Redact credentials at the beginning of hash routes and require environment
  references for wizard URL values whose parameter names contain placeholders.
- Render only parsed appointment times in history output, including previously
  saved history, so provider time annotations cannot expose private text.

### Changed
- URL query and fragment value placeholders now percent-encode environment
  values. Store raw values rather than pre-encoded ones: for example, use
  `abc+def` rather than `abc%2Bdef`. Whole-URL placeholders remain unchanged.

### Added
- `--init` creates a validated config step by step. Secrets are written only as
  `${VAR}` references.
- Document checklists per watch (`checklist`, `info_url`), with `--checklist`,
  `--tick`, `--untick`, and `--expires`. Alerts summarise what is missing.
- `--ack`, `--snooze`, and `--resume` silence a watch and wake it again.
- `calendar` adds a calendar entry to alerts: an `.ics` attachment in email, an
  `ics` field in webhooks, and a Google Calendar link in the text.
- `--history` and `--history-html` show when slots appeared and the times they
  appeared most often.
- `traveller_groups` and `travellers` watch for slots that fit a whole group.
- `prefer` ranks slots by date, time of day, seats, or distance.
- Waitlist watches (`"mode": "waitlist"`) for `mock` and `http-json`.
- Route templates for London, Dubai, New York, New Delhi, and Lagos in
  `examples/routes/`. CI validates every example offline.
- A `Dockerfile`, a provider adapter guide, `docs/readiness.md`, and
  `docs/examples.md`.
- README screenshots of the demo website, in `docs/images/`.
- `visametric` provider adapter for VisaMetric-style JSON availability
  endpoints, with offline fixtures and `examples/dublin_visametric.json`. The
  Germany watch in `examples/dublin_schengen.json` now uses it instead of
  `http-json`.
- `docs/dublin.md` lists where each Schengen state takes short-stay visa
  applications from Ireland, with its official booking and information
  websites as checked on 3 December 2026.
- `examples/dublin_schengen.json` has one template watch per Schengen state.
  Each polls a placeholder `example.invalid` endpoint and links to the state's
  official booking website in alerts.
- The `vfs-global`, `tlscontact`, and `bls-international` adapters accept a
  static `booking_url` option, used as the alert link for a slot whose
  response carries no link of its own.
- A demo website replaces the rendered README on GitHub Pages. The new Pages
  workflow builds it from `site/`, with a real offline run of
  `examples/dublin.json` recorded at build time, and publishes it from `main`
  once the repository's Pages source is set to GitHub Actions.

### Security
- The `email` notifier verifies the SMTP server's certificate and host name for
  both STARTTLS and implicit TLS (`use_ssl`). Python's SMTP defaults accepted
  any certificate, so an attacker on the network path could read the SMTP
  password and alerts. A server whose certificate is self-signed or from a
  private certificate authority now fails until that authority is trusted; see
  the Email section of `docs/notifiers.md`.
- Webhook `headers`, the ntfy access token, and `http-json` `headers` are no
  longer sent to a server that the request is redirected to. When an `http-json`
  `url` without `auth` redirects, the redirect is now followed without the
  headers, which typically fails with HTTP 401 or 403; set `url` to the final
  address.
- `--validate-config` shows a generic webhook URL without its path or query,
  where services such as Zapier embed a secret.
- On POSIX systems the `file` notifier creates a new alert log owner-only
  (`0600`), like the state file; an existing file keeps its permissions.
- Credential query parameters are redacted from logs and errors regardless of
  case or separators (`apiKey`, `api-key`, `accessToken`, `client_secret`),
  including signatures and session IDs such as `X-Amz-Signature`, `sig`, and
  `PHPSESSID`. Personal fields in booking links are also matched regardless of
  case or separators (`passportNumber`, `firstName`, `date-of-birth`), but only
  by their exact names, and phone numbers and given, family, and full names are
  now included.
- `http-json` booking links hide personal fields such as passport numbers, as
  the partner adapters' links already did.
- Booking links in alerts and queued retries remove URL userinfo and recognized
  credential parameters; links that require those credentials may no longer work.

## [1.1.0] - 2026-11-22

Supersedes the `v1.1` tag: its release run failed the version check because the
tagged commit still declared `1.0.0`, so that release has no distributions.

### Added
- ntfy (`"type": "ntfy"`) and Pushover (`"type": "pushover"`) notifiers, with
  `examples/dublin_ntfy.json` and `examples/dublin_pushover.json`. The ntfy
  access token and the Pushover application token must be `${ENV_VAR}`
  placeholders; neither the ntfy topic nor either token appears in request URLs.
- `--test-notifiers` sends one clearly labelled `test` alert through every
  configured notifier and prints `ok` or a redacted failure for each. It exits
  `2` if any notifier fails, and never polls providers or touches state.
- Per-watch `earliest`, `latest`, and `min_seats` filters, plus a global
  `min_seats` (default `1`). A watch whose effective date window is empty is
  rejected at config load.
- Failed notifier deliveries are kept in state and retried on later cycles,
  only to the notifiers that failed, for up to 5 attempts in total (log events
  `alert_retry`, `alert_retried`, and `alert_dropped`). Retries wait for quiet
  hours but are not throttled again, and are dropped once their notifier or
  watch is no longer configured. Queued state entries gain the additive keys
  `retry_notifiers` and `attempts`.
- Mock provider slots accept `in_days` (days from today in UTC) instead of a
  fixed `date`, and a per-slot `booking_url`.
- CLI usability: `--config` is now optional and falls back to `openclaw.json`,
  `config.json`, or `.openclaw/config.json` in the working directory, with an
  error that names the paths searched; `--help` gained usage examples and the
  exit-code table; `--stats` explains what to do when no state exists yet.
- CAPTCHA/anti-bot challenge detection: providers raise `ChallengeError` for
  challenge responses, the monitor tracks `challenges` and
  `consecutive_challenges`, emits a provider-health warning (threshold
  `max_consecutive_challenges`, default 1), and `--stats` prints challenge
  counts. Challenges are reported, never solved or bypassed.
- Real-world alert integrations: Slack incoming webhooks (Block Kit), Discord
  webhooks (embeds), and plain-text email over SMTP, with example configs at
  `examples/dublin_slack.json`, `examples/dublin_discord.json`, and
  `examples/dublin_email.json`.
- Config validation requiring `${ENV_VAR}` placeholders for Slack and Discord
  webhook URLs and SMTP credentials.
- `--list-slots` polls every watch once and prints the slots that pass its
  filters (date, time, seats, booking link) and how many the portal offered.
  It sends no alerts, never writes the state file, and exits `3` if a watch
  failed or is paused.
- `within_days` and `weekdays` filters, global or per watch. `within_days`
  keeps slots at most N days after today (UTC, inclusive, still capped by
  `latest`); `weekdays` takes day names such as `["mon", "friday"]`.
- `Retry-After` support. An HTTP 429, or a 503 with any `Retry-After` header,
  from a slot, login, CSRF, or token request raises the new `RateLimitError` (a
  `ProviderError` with `retry_after` in seconds, or `None` when the header is
  missing or unusable), and a rate-limited login is not retried. A challenge
  served with such a response raises `ChallengeError` with the same
  `retry_after`. The monitor pauses that watch until the requested time,
  counted from the portal's answer and at most 24 hours, and stores the pause
  in the state file under `_openclaw.backoff_until`, so later scheduled runs
  skip the watch too. `--stats` prints `paused_until=` while a pause lasts.
- Optional `heartbeat` dead man's switch: a `GET` to a ping URL, such as a
  healthchecks.io check, after every completed cycle. The URL must be a
  `${ENV_VAR}` placeholder, diagnostics and errors show only its scheme and
  host, and a failed ping never changes the exit code. The scheduled workflow
  passes an optional `OPENCLAW_HEARTBEAT_URL` secret.
- CI tests every supported Python version from 3.10 to 3.15, type-checks in a
  separate job, and builds the distributions and smoke-tests the installed
  wheel. Dependabot also proposes grouped updates for the pinned dev tools.
- Release assets include `SHA256SUMS`, and the wheel and sdist get GitHub build
  provenance attestations (`gh attestation verify`).
- `.github/scripts/release_notes.py` runs the release workflow's tag, version,
  and changelog checks locally.

### Changed
- Email `use_ssl: true` now selects implicit TLS without also enabling STARTTLS;
  explicitly setting both `use_ssl` and `use_tls` remains invalid.
- An alert counts as dispatched (exit code `10`) only once at least one
  notifier accepts it. A run whose alerts every notifier rejected now exits `0`
  (or `3`) and logs how many alerts await a retry, and the later run whose
  retry succeeds exits `10`.
- The bundled mock examples use `in_days` instead of fixed 2026 dates and no
  longer set a fixed date window, so the quickstart keeps producing alerts. The
  demo slots move with the calendar, so the scheduled demo workflow alerts at
  most once per UTC day.
- A watch paused by the portal's `Retry-After` counts as failed: the run exits
  `3` when nothing was alerted, and the watch's alerted slots are kept.
- Packaging metadata uses the SPDX license expression `AGPL-3.0-only` with
  `license-files` instead of the deprecated `license = { file = ... }` table,
  so building from source needs setuptools 77 or newer. Project URLs, keywords,
  and classifiers for Python 3.10 to 3.15 were added.
- Development tools: mypy 2.4.1 (was 1.18.2) and build 1.6.1 (was 1.3.0), both
  pinned in the `dev` extra.
- The release workflow runs on Python 3.14, checks the tag against
  `pyproject.toml` and `CHANGELOG.md` before building, smoke-tests the wheel,
  and uses `actions/upload-artifact` v7 and `actions/download-artifact` v8.
- Rate-limit and outage errors from the VFS Global, TLScontact, and BLS
  International adapters redact the request URL in the error message itself.

### Fixed
- Past-dated slots were never filtered out, while state pruning forgot them,
  so every run re-alerted the same expired slots as new (visible in the
  scheduled demo workflow). Slots dated before today are now ignored, and a slot
  that simply expired is no longer reported as disappeared.
- Tests that hard-coded 2026 slot dates failed once those dates had passed;
  they now use dates relative to today.
- HTTP error responses from portals are now closed as soon as they are read,
  instead of when they are garbage-collected (Python 3.14+ reported this as
  `ResourceWarning`).

## [1.0.0] - 2026-09-04

First tagged release, published as `v1`. It supersedes the never-tagged `0.2.0`
version number and declares the configuration, state-file, and exit-code contract
stable.

### Added
- Configurable slot disappearance and improvement events, timezone-aware quiet
  hours, persistent alert throttling, provider-health warnings, and health stats.
- Offline `--validate-config` / `--dry-run` diagnostics and redacted structured
  JSON logging.
- Dedicated CLI, notifier, alerting, and observability tests, plus mypy CI.
- Contributor, security, issue, pull-request, and expanded operator documentation.

### Changed
- State files now retain current and best slot data, queued alerts, throttle
  history, and health tracking. Legacy list and flat-object state files still load.
- Existing configurations remain new-slot-only by default; disappearance and
  improvement events, quiet hours, throttling, and health warnings are opt-in.
- Alerting runs return exit code `10` instead of `0`, as introduced with scheduled
  execution in PR #5. Cron and CI operators must accept `10` as success.

### Fixed
- Webhook notifiers now reject hostless URLs and non-positive timeouts and report
  non-2xx responses as delivery failures.
- Diagnostic and structured-log output removes URL query strings and redacts
  credential and personal-data fields.

## [0.1.0] - 2026-09-03

### Added
- PR #1: core watcher, config, state, mock/HTTP providers, and console/file/webhook notifiers.
- PR #2: authenticated reusable sessions and one re-authentication retry.
- PR #3: VFS Global, TLScontact, and BLS International adapters with offline fixtures.
- PR #4: Telegram notifier with safe formatting, splitting, redaction, and bounded 429 retry.
- PR #5: scheduled execution, locking, atomic state, pruning, bootstrap, and cron exit codes.

[Unreleased]: https://github.com/charles2ke/crabs/compare/v1.1.0...HEAD
[1.1.0]: https://github.com/charles2ke/crabs/compare/v1...v1.1.0
[1.0.0]: https://github.com/charles2ke/crabs/compare/v0.1.0...v1
[0.1.0]: https://github.com/charles2ke/crabs/releases/tag/v0.1.0
