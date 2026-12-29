# Example configs

CI validates every file in `examples/` offline, so they always match the
current config format. That check cannot tell whether a portal or an official
page has changed.

## Runs offline

| File | Shows |
| --- | --- |
| [`dublin.json`](../examples/dublin.json) | The quickstart: two watches |
| [`family_readiness.json`](../examples/family_readiness.json) | Traveller group, checklist, calendar entry, slot ranking |
| [`waitlist.json`](../examples/waitlist.json) | Waitlist alerts |

## Routes

These are templates. Their endpoints are `example.invalid` placeholders and
their codes say `REPLACE_ME`. **Only configure an endpoint you are entitled to
poll**; see [Security and responsible use](security.md). Each links the
official page for the route.

| File | Apply in | For | Centre | Official page |
| --- | --- | --- | --- | --- |
| [`london_netherlands.json`](../examples/routes/london_netherlands.json) | London | Netherlands | VFS Global | [Netherlands Worldwide](https://www.netherlandsworldwide.nl/visa-the-netherlands/schengen-visa/apply-united-kingdom) |
| [`london_france.json`](../examples/routes/london_france.json) | London | France | TLScontact | [TLScontact](https://visas-fr.tlscontact.com/en-us/country/gb/vac/gbLON2fr/application-process), [French Embassy](https://uk.diplomatie.gouv.fr/en/applying-for-a-visa) |
| [`dubai_netherlands.json`](../examples/routes/dubai_netherlands.json) | Dubai | Netherlands | VFS Global | [Netherlands Worldwide](https://www.netherlandsworldwide.nl/visa-the-netherlands/schengen-visa/apply-united-arab-emirates) |
| [`new_york_netherlands.json`](../examples/routes/new_york_netherlands.json) | New York | Netherlands | VFS Global | [Netherlands Worldwide](https://www.netherlandsworldwide.nl/visa-the-netherlands/schengen-visa/apply-united-states) |
| [`new_delhi_netherlands.json`](../examples/routes/new_delhi_netherlands.json) | New Delhi | Netherlands | VFS Global | [Netherlands Worldwide](https://www.netherlandsworldwide.nl/visa-the-netherlands/schengen-visa/apply-india) |
| [`lagos_netherlands.json`](../examples/routes/lagos_netherlands.json) | Lagos | Netherlands | TLScontact | [Netherlands Worldwide](https://www.netherlandsworldwide.nl/visa-the-netherlands/schengen-visa/apply-nigeria) |

The routes and links were confirmed through a web search index in late December
2026; the pages could not be opened directly. Which centre you use can depend on
where you live. In Nigeria, for example, some states apply in Abuja instead.
Confirm on the official page first.

For Ireland, `dublin_schengen.json` has one template per Schengen state; see
[Applying from Dublin](dublin.md).

## Providers and notifiers

- Providers: `dublin_http.json`, `dublin_auth.json`, `dublin_vfs.json`,
  `dublin_tls.json`, `dublin_bls.json`, `dublin_visametric.json`
- Notifiers: `dublin_telegram.json`, `dublin_slack.json`,
  `dublin_discord.json`, `dublin_email.json`, `dublin_ntfy.json`,
  `dublin_pushover.json`

## Adding one

Use `example.invalid` for endpoints, `${VAR}` for secrets, and an `info_url`
from the consulate, foreign ministry, or visa centre. New official sites must
be added to `OFFICIAL_HOSTS` in `tests/test_examples.py`.
