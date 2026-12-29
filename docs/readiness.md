# Application readiness

An alert only helps if you can act on it. These opt-in features help you
prepare for an appointment and stop reminders once you have one. They work on
the local config and state file, and Open Claw still never books, holds, or
submits anything.

`examples/family_readiness.json` shows most of them offline:

```bash
python -m openclaw -c examples/family_readiness.json --once
python -m openclaw -c examples/family_readiness.json --checklist
```

## Setup wizard

```bash
python -m openclaw --init                      # uses an existing config, or config.json
python -m openclaw --init --config paris.json  # or another path
```

The wizard asks for the countries, city, provider, notifier, and filters,
checks the result, and writes it. It makes no network requests and does not ask
for secrets: it writes `${VAR}` references and lists the variables to set. It
refuses an address with a login or a key in its query, but it cannot recognise a
secret inside a path, so use a `${VAR}` there yourself.
`--validate-config` reports an error until they are set.

## Document checklist

Set `"checklist": true` on a watch for the usual short-stay documents, or list
your own items. `"default"` in a list adds the usual ones:

```json
"checklist": [
  "default",
  "Flight reservation",
  {"id": "marriage-certificate", "title": "Marriage certificate", "shared": true,
   "note": "with translation", "url": "https://example.invalid/official-page"}
]
```

An item may also set `done`, `expires` (`YYYY-MM-DD`), and `valid_days_after`,
the number of days it must stay valid after the appointment. Record progress
from the command line; it is saved in the state file:

```bash
python -m openclaw --checklist
python -m openclaw --watch FR --tick passport --expires 2031-04-30
python -m openclaw --watch FR --untick photos
```

Alerts then say how many items are ready on the date of the first slot listed,
name up to five that are not, and link the watch's `info_url`, which should be
the official page for that destination.
Checklist commands also print item and guidance links after removing URL
credentials and redacting sensitive query values.

- **It is a reminder, not a check.** Open Claw does not look at documents. The
  official page decides what you need.
- **The passport rule is a minimum here.** A passport must be valid for three
  months after you *leave* the Schengen area. Open Claw does not know your
  travel dates, so it counts 90 days from the appointment.
- **Item titles are sent to your notifiers**, including traveller names. Use
  initials if a channel is shared.

## Travelling together

```json
"traveller_groups": {"family": ["Ada", "Grace"]},
"watches": [{"country_from": "IE", "country_to": "FR", "city": "Dublin",
             "travellers": "family", "checklist": true}]
```

A watch with `travellers` only alerts for slots with room for the whole group.
Checklist items are repeated per person, except items marked `shared`, such as
accommodation. `--checklist` shows their IDs, for example
`person:416461:passport` for Ada's passport. IDs encode the exact name and do
not change when the group is reordered. Renaming a person creates new IDs.

### Previous traveller checklist records

Older versions used IDs such as `ada:passport` or `traveller-2:passport`.
Those records remain in the state file but are **not automatically applied**:
old IDs did not record the person's identity and can be ambiguous, especially
after a reorder or rename. Verify the old group and its ordering before
transferring any records. Shared and non-group checklist IDs are unchanged.
Where a legacy record exists for a personal item, that item is shown as not
ready for each person without a new record, even if its config says `done`.

To transfer verified records, stop all Open Claw processes, back up the state
file, then run `--checklist` to see the new IDs. In the state file's
`_openclaw.checklist` object, find the watch label and copy each verified old
item's entire record to its new ID, without overwriting an existing new
record. Leave uncertain records untouched and use `--tick` to record the
correct status instead. Review the result with `--checklist` before restarting
the monitor. Old records can be kept for reference; they are not read for the
new IDs.

The portal must report seats. `http-json` without `seats_key` counts every slot
as one seat, so a group watch would never alert.

## Stop reminders

```bash
python -m openclaw --watch FR --ack                 # handled: silent until --resume
python -m openclaw --watch FR --snooze 7d           # or 12h, or 2027-02-01 (UTC)
python -m openclaw --watch FR --resume
```

A snoozed watch is still polled and its history still recorded if enabled, but it sends no
alerts, including health warnings, and its queued alerts are dropped. Slots
that are still open when it wakes are alerted then. With only `improved` in
`alert_on`, that means slots better than the best one already announced. `--stats` shows
`snoozed_until=`.

These commands and `--tick` change the state file, so they exit `4` while
another run holds it. Scheduled `--once` runs hold it briefly: add
`--lock-timeout 60`. A process that loops holds it all the time: stop it, run
the command, and start it again.

## Calendar entry

`"calendar": true` adds a calendar entry for the first slot in an alert, and a
note to book quickly. Email attaches `appointment.ics`, webhooks get an `ics`
field, and the alert text has a Google Calendar link. The entry is titled
"NOT BOOKED YET", because creating it reserves nothing. Set `timezone` to the
centre's timezone, or calendars will read the time as your local time.

## Availability history

```bash
python -m openclaw --history
python -m openclaw --history-html history.html
```

Set `"history": true` at the top level of the config to enable recording.
Turning it off stops recording but does not erase previously saved history.
When recording is off, both commands explain that `"history": true` at the top
level is required to record new openings.
Open Claw then records when slots appear, before your filters are applied. The first
poll is only a baseline. After five openings, `--history` also shows the
weekdays and hours they appeared most often. This describes the past and
predicts nothing, and times are only as precise as your poll interval. It keeps
the last 365 days, and at most 500 openings, per watch, with the 20 soonest
slots of each opening; the rest are counted. Watches with the same country, city,
and visa category share one history.

The HTML page is a single file with no scripts, booking links, traveller names,
or checklist details, so it can be published on any static host. It does show
which routes you watch.

## Common reasons for refusal

Every Schengen state uses the same standard refusal form, in Annex VI of the
[Visa Code](https://www.legislation.gov.uk/eur/2009/810/annex/VI). In short,
its reasons relate to:

| Reason | Checklist items that help |
| --- | --- |
| Travel document false, forged, or not accepted | Passport |
| Purpose and conditions of the stay not justified | Travel plan, accommodation |
| Not enough proof of funds | Proof of funds |
| No adequate travel medical insurance | Insurance |
| Information about the trip not reliable | Form, travel plan: check they agree |
| Intention to leave before the visa expires not established | Travel plan, residence permit |
| 90 days in any 180 already used | None: check earlier stays |
| An alert or objection by a state | None: ask the consulate |

The link shows the 2009 text, which has been amended since. The Visa Code does
not rank these reasons, and Open Claw has no per-country refusal data, so none
is claimed here. For what one state asks for, use its official page:
[Applying from Dublin](dublin.md#schengen-states) lists them for Ireland, and
the European Commission has a
[general guide](https://home-affairs.ec.europa.eu/policies/schengen/visa-policy/applying-schengen-visa_en).
These two links were confirmed through a web search index in late December
2026, not opened directly.
