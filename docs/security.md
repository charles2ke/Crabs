# Security and responsible use

Open Claw reads only endpoints the operator configures. It contains no live
consulate endpoints, does not bypass CAPTCHA, WAF, authentication, or rate
limits, and never books, holds, or submits an appointment. The official
websites in [Applying from Dublin](dublin.md) and the `booking_url` links in
`examples/dublin_schengen.json` are for people to open; Open Claw never
requests them. When a portal answers with a CAPTCHA or anti-bot challenge, the
poll fails and a provider-health warning is raised for a human to handle; the
challenge is never solved or worked around. When a portal answers HTTP 429 or 503 with
`Retry-After`, the watch is not polled again until that time (at most 24
hours), including by later scheduled runs that share the state file.

Keep secrets in `${ENV_VAR}` references. Literal password-like fields, Telegram
bot tokens, Slack and Discord webhook URLs, SMTP passwords, ntfy and Pushover
tokens, and heartbeat ping URLs are rejected; keep an ntfy topic on the public
server and a Pushover user key in the environment as well. Diagnostics and
heartbeat errors show only the ping URL's scheme and host, and diagnostics show
a generic webhook URL without its path or query. Authentication state remains in
memory. Logs redact Telegram tokens, credential query parameters regardless of
case or separators (`apiKey`, `api-key`, and `API_KEY` alike), and common
personal fields in booking URLs, which are also replaced in the booking links
that `http-json` and the partner adapters put in alerts. JSON logging follows
the same rules.

Requests verify TLS certificates, and the `email` notifier checks the SMTP
server's certificate and host name before signing in. Configured headers, such
as webhook `headers`, the ntfy token, and `http-json` `headers`, are sent only
to the configured URL and never to a redirect target; authenticated JSON
requests refuse redirects altogether. On POSIX systems the `file` notifier
creates its alert log owner-only (`0600`), like the state file.

The [readiness features](readiness.md) keep the same boundary: a calendar entry
reserves nothing, and waitlist mode only reads a status. Ticked checklist items
and expiry dates are stored in the state file. Checklist titles and traveller
names appear in alerts, so choose notifiers accordingly. The page written by
`--history-html` leaves them out but shows which routes you watch.

Use generous polling intervals and jitter, validate configuration offline before
deployment, protect configuration and state files, and remember that public
Actions logs are world-readable. `--validate-config` makes no network requests,
`--list-slots` polls the configured portals once without alerting, and
`--test-notifiers` delivers a real test message to every notifier. Verify
terms, authorization, and local law for every endpoint.

For vulnerability reporting, see [SECURITY.md](../SECURITY.md).
