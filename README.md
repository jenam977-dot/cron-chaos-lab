# Cron Chaos Lab

**Simulate a year of cron fires before production does.**

Your billing job runs at `30 1 * * *`. It works 364 days a year. On the
fall-back Sunday, 01:30 happens **twice** — and your customers get charged
twice. Your reconciliation at `30 2 * * *` works 364 days a year. On the
spring-forward Sunday, 02:30 **does not exist** — and the run silently
never happens. Nobody's test suite catches this, because the bug only
exists on two days a year.

Cron Chaos Lab expands every fire of every schedule over a full horizon
(default 370 days) in each job's real IANA timezone and reports the
failures that only appear at the edges:

- **DST spring-forward skips** — fires inside the nonexistent hour, with exact dates
- **DST fall-back doubles** — fires inside the repeated hour (critical if the job isn't idempotent)
- **Self-overlap** — declared duration vs the smallest real gap between fires (DST makes some "daily" gaps 23h)
- **Thundering herd** — peak same-minute starts across all jobs + duration-aware peak concurrency, with a deterministic hashed-minute suggestion per job
- **Day-of-month/day-of-week OR surprise** — `0 0 1 * 1` is Mondays *and* firsts (65 fires/year), not "first Monday"
- **Month-end trap** — `0 0 31 * *` silently skips 5 months a year
- **Never fires** — Feb 30, and other impossible dates
- **Every-minute jobs, top-of-the-hour alignment, critical jobs with no lock / no idempotency**

Deterministic, zero-dependency, offline. It never runs a job and never
touches a scheduler — it just does the calendar math your scheduler won't
warn you about.

## Install

```bash
pip install cron-chaos-lab
```

## Use

```bash
cron-chaos scan crontab.txt
cron-chaos scan jobs.json --from 2026-01-01 --days 370
cron-chaos scan .github/workflows/          # GitHub Actions cron: entries
cron-chaos scan k8s/ --format html > report.html
cron-chaos scan jobs.json --fail-on high --min-score 80   # CI gate
```

Exit codes: `0` clean, `1` findings at/above `--fail-on` (or score below
`--min-score`), `2` usage error. Formats: `table`, `json`, `markdown`,
`html` (self-contained, with a fires-by-UTC-hour chart).

## Inputs

**JSON** — richest, declare what cron can't express:

```json
{"jobs": [
  {"name": "billing", "schedule": "30 1 * * *", "timezone": "America/New_York",
   "critical": true, "idempotent": false, "duration_min": 20, "lock": false}
]}
```

**Crontab** — annotations in the comment above a job:
`# duration=90 lock=no idempotent=yes tz=Europe/Berlin critical=yes`.
`CRON_TZ=` lines are honoured.

**YAML** — GitHub Actions `- cron: '...'` and Kubernetes CronJob
`schedule: "..."` entries are extracted.

Cron syntax: 5 fields, names (`JAN`, `MON`), ranges, steps, lists,
`@daily`-style aliases, Sunday as 0 or 7, and 6-field seconds-first
expressions (seconds dropped). Day matching uses real Vixie OR semantics.

## Example

`examples/bad.json` → **BLOCK**: billing doubles on 2026-11-01, reconcile
is skipped on 2026-03-08, a "monthly" report fires 7 times a year, three
backups plus two more jobs herd at midnight, and a 12-minute poller on a
5-minute schedule runs 3 copies deep.

`examples/good.json` → **PASS 100/100**: fixed-time jobs outside the
01:00–03:00 danger window, hashed minutes, locks and idempotency declared.

## Honest limits

- Schedulers disagree on DST edge behaviour (skip vs run-late vs run-once);
  this tool flags the *risk window* with exact dates — verify your
  scheduler's policy for those two days.
- Duration/lock/idempotency are only as true as what you declare.
- Stored events are capped per job for herd analysis (counts stay exact).

MIT © Manas Jena. Built with AI assistance; check the code yourself.
