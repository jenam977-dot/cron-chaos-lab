# Research — why Cron Chaos Lab

## The real problem
Cron expressions carry no timezone, no duration, no lock and no memory.
The failures are silent and calendrical — they exist on two days a year,
so ordinary testing never sees them:

- **Spring-forward skip:** a `30 2 * * *` job in America/New_York never
  fires on the March transition Sunday; a financial reconciliation ran
  11 months clean, then silently didn't run, caught Monday from stale
  reports. https://www.cronbase.dev/guides/cron-edge-cases-production
- **Fall-back double:** a `30 1 * * *` billing job fires twice in the
  repeated hour; one e-commerce platform double-charged annual plans and
  spent three days on refunds/chargebacks. (same source)
- Schedulers disagree: classic cron skips/doubles, cronie runs fixed-time
  jobs once after the jump, systemd timers skipped the repeated hour in
  measured tests, Kubernetes CronJobs doubled. The only safe assumption
  is that 01:00–03:00 local is a risk window twice a year.
  https://devops-daily.com/posts/cron-failure-modes-smallest-fix
  https://nodvista.com/guides/cron-jobs-production/
- **Overlap:** a 150-second job on a 1-minute schedule ran 3 copies at
  once under cron and default CronJob settings; `flock -n` fixed it by
  silently skipping runs. (devops-daily, above)
- **DOM/DOW OR:** restricting both fields means OR in Vixie cron —
  `0 0 1 * 1` fires ~65 times a year, not 12.
  https://1sec.tools/guides/cron-timezones-dst-overlap-guide
- **Month-end / leap traps:** `0 0 31 * *` fires 7×/year; Feb 29 1×/4yr.
- **Thundering herd:** everyone schedules `:00`; a dozen `0 0 * * *` jobs
  spike midnight (Jenkins docs warn of exactly this); GitHub Actions
  delays schedule events at the top of the hour under load. Fix is
  deterministic spreading / jitter.
  https://cronradar.com/learn/problems/everything-starts-at-once
  https://www.sertacyildirim.com/en/post/failure-modes

## Gap this fills
Cron expression *explainers* (crontab.guru) tell you what one expression
means. Hosted monitors tell you a job *didn't* run, after the fact.
Nothing free and offline simulates a whole fleet of schedules across a
year of real timezone transitions and says "on 2026-11-01 this job runs
twice, and at midnight five jobs collide" — before it happens, in CI.

## Design choices
- Deterministic calendar math only (zoneinfo round-trip to classify
  nonexistent vs ambiguous wall times). No LLM, no network, no scheduler.
- Fleet view, not single-expression: herd peak, duration-aware peak
  concurrency sweep, fires-by-hour histogram.
- Declared metadata (duration/lock/idempotent/critical) because cron
  itself cannot express the things that make a double-run dangerous.
- Hashed-minute suggestions so spreading is stable across runs/machines.
