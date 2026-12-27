"""Cron Chaos Lab core: simulate a year of cron fires before production does.

Deterministic, zero-dependency, offline. Never runs a job, never touches a
scheduler. Parses crontab / JSON / GitHub Actions / Kubernetes CronJob
schedules, expands every fire over a horizon in the job's real timezone
(zoneinfo), and detects the failures that only appear twice a year:
DST-skipped runs, DST-doubled runs, self-overlap, thundering herds,
day-of-month/day-of-week OR surprises, and impossible dates.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MONTHS = {n: i + 1 for i, n in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}
DOWS = {n: i for i, n in enumerate(["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"])}
ALIASES = {
    "@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}
SEVERITY_ORDER = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
PENALTY = {"critical": 25, "high": 14, "medium": 7, "low": 3, "info": 0}
MAX_STORED_EVENTS = 60000


class CronError(ValueError):
    pass


@dataclass
class CronExpr:
    raw: str
    minutes: set
    hours: set
    dom: set
    months: set
    dow: set
    dom_restricted: bool
    dow_restricted: bool
    reboot: bool = False

    def day_matches(self, d: date) -> bool:
        if d.month not in self.months:
            return False
        dom_ok = d.day in self.dom
        # Python Mon=0..Sun=6 -> cron Sun=0..Sat=6
        dow_ok = ((d.weekday() + 1) % 7) in self.dow
        if self.dom_restricted and self.dow_restricted:
            return dom_ok or dow_ok  # Vixie OR semantics
        return dom_ok and dow_ok


def _parse_field(spec: str, lo: int, hi: int, names: dict | None = None) -> tuple[set, bool]:
    spec = spec.strip().upper()
    if names:
        for name, val in names.items():
            spec = re.sub(rf"\b{name}\b", str(val), spec)
    restricted = spec not in ("*", "*/1")
    values: set[int] = set()
    for part in spec.split(","):
        if not part:
            raise CronError(f"empty list item in field {spec!r}")
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) < 1:
                raise CronError(f"bad step in {spec!r}")
            step = int(step_s)
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                raise CronError(f"bad range {part!r}")
            start, end = int(a), int(b)
        elif part.isdigit():
            start = end = int(part)
            if step != 1:  # "2/5" means 2..hi step 5 in Vixie cron
                end = hi
        else:
            raise CronError(f"unparseable field part {part!r}")
        if start < lo or end > hi or start > end:
            raise CronError(f"value out of range {lo}-{hi}: {part!r}")
        values.update(range(start, end + 1, step))
    if not values:
        raise CronError(f"field selects nothing: {spec!r}")
    return values, restricted


def parse_cron(expr: str) -> CronExpr:
    raw = expr.strip()
    low = raw.lower()
    if low == "@reboot":
        return CronExpr(raw, set(), set(), set(), set(), set(), False, False, reboot=True)
    if low in ALIASES:
        raw = ALIASES[low]
    parts = raw.split()
    if len(parts) == 6:  # seconds-first (Quartz/Spring) -> drop seconds, note via raw
        parts = parts[1:]
    if len(parts) != 5:
        raise CronError(f"expected 5 fields, got {len(parts)}: {expr!r}")
    minutes, _ = _parse_field(parts[0], 0, 59)
    hours, _ = _parse_field(parts[1], 0, 23)
    dom, dom_r = _parse_field(parts[2], 1, 31)
    months, _ = _parse_field(parts[3], 1, 12, MONTHS)
    dow, dow_r = _parse_field(parts[4], 0, 7, DOWS)
    dow = {0 if d == 7 else d for d in dow}
    return CronExpr(expr.strip(), minutes, hours, dom, months, dow, dom_r, dow_r)


@dataclass
class Job:
    name: str
    schedule: str
    tz: str = "UTC"
    duration_min: float | None = None
    lock: bool | None = None
    idempotent: bool | None = None
    critical: bool = False
    source: str = ""


@dataclass
class Finding:
    code: str
    severity: str
    job: str
    title: str
    detail: str
    fix: str


@dataclass
class JobResult:
    job: Job
    fires: int = 0
    first_fire: str | None = None
    min_gap_min: float | None = None
    dst_skipped: int = 0
    dst_doubled: int = 0
    dst_examples: list = field(default_factory=list)
    truncated: bool = False
    suggested_minute: int | None = None


def _wall_status(wall: datetime, tz: ZoneInfo) -> str:
    """'normal', 'nonexistent' (spring-forward gap) or 'ambiguous' (fall-back)."""
    ok = []
    for fold in (0, 1):
        aware = wall.replace(tzinfo=tz, fold=fold)
        back = aware.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)
        if back == wall:
            ok.append(aware.utcoffset())
    if not ok:
        return "nonexistent"
    if len(set(ok)) > 1:
        return "ambiguous"
    return "normal"


def simulate(job: Job, start: date, days: int) -> tuple[JobResult, list[datetime]]:
    """Expand fires over the horizon. Returns result + UTC fire instants."""
    res = JobResult(job=job)
    expr = parse_cron(job.schedule)
    if expr.reboot:
        return res, []
    try:
        tz = ZoneInfo(job.tz)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise CronError(f"unknown timezone {job.tz!r}") from e
    events: list[datetime] = []
    prev_utc: datetime | None = None
    min_gap: float | None = None
    hours = sorted(expr.hours)
    minutes = sorted(expr.minutes)
    for offset in range(days):
        d = start + timedelta(days=offset)
        if not expr.day_matches(d):
            continue
        for h in hours:
            for m in minutes:
                wall = datetime(d.year, d.month, d.day, h, m)
                status = _wall_status(wall, tz)
                res.fires += 1
                if res.first_fire is None:
                    res.first_fire = wall.isoformat(sep=" ") + f" {job.tz}"
                if status == "nonexistent":
                    res.dst_skipped += 1
                    if len(res.dst_examples) < 3:
                        res.dst_examples.append(f"skipped {wall:%Y-%m-%d %H:%M} {job.tz} (does not exist)")
                    continue
                if status == "ambiguous":
                    res.dst_doubled += 1
                    if len(res.dst_examples) < 3:
                        res.dst_examples.append(f"doubled {wall:%Y-%m-%d %H:%M} {job.tz} (happens twice)")
                utc = wall.replace(tzinfo=tz, fold=0).astimezone(timezone.utc)
                if prev_utc is not None:
                    gap = (utc - prev_utc).total_seconds() / 60
                    if gap > 0 and (min_gap is None or gap < min_gap):
                        min_gap = gap
                prev_utc = utc
                if len(events) < MAX_STORED_EVENTS:
                    events.append(utc)
                else:
                    res.truncated = True
    res.min_gap_min = min_gap
    if len(expr.minutes) == 1:
        digest = hashlib.sha256(job.name.encode()).digest()
        res.suggested_minute = 1 + digest[0] % 58
    return res, events


# ---------------------------------------------------------------- parsing

_ANNOT = re.compile(r"(duration|lock|idempotent|tz|critical)\s*=\s*([A-Za-z0-9_./+-]+)")


def _apply_annotations(job: Job, text: str) -> None:
    for key, val in _ANNOT.findall(text):
        v = val.lower()
        if key == "duration":
            try:
                job.duration_min = float(val)
            except ValueError:
                pass
        elif key == "lock":
            job.lock = v in ("yes", "true", "1")
        elif key == "idempotent":
            job.idempotent = v in ("yes", "true", "1")
        elif key == "tz":
            job.tz = val
        elif key == "critical":
            job.critical = v in ("yes", "true", "1")


def parse_crontab(text: str, source: str, default_tz: str) -> list[Job]:
    jobs = []
    pending_comment = ""
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            pending_comment = s
            continue
        if re.match(r"^[A-Z_]+\s*=", s):  # SHELL=, PATH=, CRON_TZ handled below
            if s.startswith("CRON_TZ"):
                default_tz = s.split("=", 1)[1].strip()
            continue
        m = re.match(r"^(@\w+|\S+\s+\S+\s+\S+\s+\S+\s+\S+)\s+(.+)$", s)
        if not m:
            continue
        schedule, command = m.group(1), m.group(2)
        # strip user field in /etc/crontab style is ambiguous; keep command as-is
        name = re.split(r"[\s;|&]+", command.strip())[0].rstrip("/").split("/")[-1] or "job"
        job = Job(name=name, schedule=schedule, tz=default_tz, source=source)
        _apply_annotations(job, pending_comment + " " + command)
        jobs.append(job)
        pending_comment = ""
    return jobs


def parse_json_jobs(text: str, source: str, default_tz: str) -> list[Job]:
    data = json.loads(text)
    rows = data["jobs"] if isinstance(data, dict) else data
    jobs = []
    for i, row in enumerate(rows):
        jobs.append(Job(
            name=str(row.get("name", f"job-{i + 1}")),
            schedule=str(row["schedule"]),
            tz=str(row.get("timezone", row.get("tz", default_tz))),
            duration_min=row.get("duration_min"),
            lock=row.get("lock"),
            idempotent=row.get("idempotent"),
            critical=bool(row.get("critical", False)),
            source=source,
        ))
    return jobs


def parse_yaml_schedules(text: str, source: str, default_tz: str) -> list[Job]:
    """Extract GitHub Actions `cron:` and k8s CronJob `schedule:` entries."""
    jobs = []
    current_name = None
    for line in text.splitlines():
        nm = re.match(r"^\s*-?\s*name:\s*[\"']?([^\"'\n]+)", line)
        if nm:
            current_name = nm.group(1).strip()
        sm = re.search(r"^\s*-?\s*(?:cron|schedule):\s*[\"']([^\"']+)[\"']", line)
        if sm:
            jobs.append(Job(name=current_name or f"schedule-{len(jobs) + 1}",
                            schedule=sm.group(1), tz=default_tz, source=source))
    return jobs


def load_jobs(path: Path, default_tz: str) -> list[Job]:
    files = [path] if path.is_file() else sorted(
        p for p in path.rglob("*") if p.is_file()
        and p.suffix.lower() in (".json", ".yml", ".yaml", ".cron", ".crontab", ".txt", ""))
    jobs: list[Job] = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if f.suffix.lower() == ".json":
            try:
                jobs += parse_json_jobs(text, str(f), default_tz)
            except (json.JSONDecodeError, KeyError, TypeError):
                pass
        elif f.suffix.lower() in (".yml", ".yaml"):
            jobs += parse_yaml_schedules(text, str(f), default_tz)
        else:
            jobs += parse_crontab(text, str(f), default_tz)
    return jobs


# ---------------------------------------------------------------- analysis

def analyze(jobs: list[Job], start: date, days: int = 370) -> dict:
    findings: list[Finding] = []
    results: list[JobResult] = []
    all_events: list[tuple[datetime, Job]] = []

    def add(code, sev, job, title, detail, fix):
        findings.append(Finding(code, sev, job.name if job else "-", title, detail, fix))

    for job in jobs:
        try:
            expr = parse_cron(job.schedule)
        except CronError as e:
            add("CG001", "critical", job, "Unparseable schedule",
                f"{job.schedule!r}: {e}", "Fix the expression; the scheduler may reject or ignore it.")
            results.append(JobResult(job=job))
            continue
        if expr.reboot:
            add("CG002", "medium", job, "@reboot has no schedule guarantee",
                "Runs only if the daemon restarts cleanly; missed during downtime with no catch-up.",
                "Use a service/timer with persistence for must-run startup work.")
            results.append(JobResult(job=job))
            continue
        try:
            res, events = simulate(job, start, days)
        except CronError as e:
            add("CG001", "critical", job, "Bad timezone", str(e), "Use an IANA zone like Europe/Berlin or UTC.")
            results.append(JobResult(job=job))
            continue
        results.append(res)
        all_events += [(ev, job) for ev in events]

        if res.fires == 0:
            add("CG003", "critical", job, "Never fires in the horizon",
                f"{job.schedule!r} produced 0 fires in {days} days from {start} "
                "(impossible date like Feb 30, or rarer than the horizon).",
                "Check day/month combination; Feb 29 fires only in leap years.")
        if res.dst_skipped:
            sev = "critical" if job.critical else "high"
            add("CG004", sev, job, "DST spring-forward: run silently skipped",
                f"{res.dst_skipped} fire(s) fall in the nonexistent hour. " + "; ".join(res.dst_examples),
                "Move fixed-time jobs outside 01:00-03:00 local, or schedule in UTC and make the job catch up.")
        if res.dst_doubled:
            sev = "critical" if (job.critical or job.idempotent is False) else "high"
            add("CG005", sev, job, "DST fall-back: run happens twice",
                f"{res.dst_doubled} fire(s) fall in the repeated hour. " + "; ".join(res.dst_examples),
                "Make the job idempotent (dedupe key per scheduled instant) or move it outside 01:00-03:00 local.")
        if expr.dom_restricted and expr.dow_restricted:
            add("CG006", "high", job, "Day-of-month AND day-of-week restricted = OR, not AND",
                f"{job.schedule!r} fires when EITHER matches: {res.fires} fires in {days} days, "
                "far more than the 'both' reading most people expect.",
                "Restrict only one of the two fields, or guard inside the job.")
        big_dom = sorted(d for d in expr.dom if d >= 29)
        if big_dom and len(expr.months) == 12 and expr.dom_restricted:
            missing = [m for m in range(1, 13)
                       if any(d > [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1] for d in big_dom)]
            if missing:
                add("CG007", "medium", job, "Month-end trap: some months never fire",
                    f"Day(s) {big_dom} do not exist in month(s) {missing}; a 'monthly' job silently skips them.",
                    "Run on day 28 and guard, or use a scheduler with last-day-of-month support.")
        if res.min_gap_min is not None and res.min_gap_min <= 1:
            add("CG008", "medium", job, "Fires every minute",
                "A slow run, a deploy, or a clock step stacks copies with no gap to recover.",
                "Confirm this rate is intended; add a lock and alerting on duration.")
        if (job.duration_min and res.min_gap_min is not None
                and job.duration_min > res.min_gap_min):
            copies = int(job.duration_min // res.min_gap_min) + 1
            sev = "high" if job.lock is not True else "medium"
            add("CG009", sev, job, "Run outlasts its interval: self-overlap",
                f"Duration ~{job.duration_min:g} min vs smallest gap {res.min_gap_min:g} min "
                f"-> up to {copies} copies at once" + ("" if job.lock else " and no lock declared") + ".",
                "flock -n / concurrencyPolicy: Forbid / a distributed lock, plus a duration alert.")
        if job.critical and job.lock is not True and res.min_gap_min is not None and res.min_gap_min < 1440:
            add("CG010", "medium", job, "Critical job with no declared lock",
                "Two hosts, a retry, or an overlap can run it concurrently.",
                "Declare lock=true once a real lock exists; cron itself provides none.")
        if job.critical and job.idempotent is not True:
            add("CG011", "medium", job, "Critical job not declared idempotent",
                "DST doubling, retries and catch-up runs will repeat its effects.",
                "Dedupe on the scheduled instant; declare idempotent=true when proven.")
        if expr.minutes == {0} and len(expr.hours) >= 1 and res.fires >= 300:
            add("CG012", "low", job, "Top-of-the-hour alignment",
                f"Fires at minute :00 ({res.fires} times in horizon) — the most contended minute "
                "on every shared scheduler, database and API.",
                f"Shift to a hashed minute, e.g. :{res.suggested_minute:02d} for this job name.")

    # ---- herd analysis across jobs
    by_minute: dict[datetime, list[str]] = defaultdict(list)
    for ev, job in all_events:
        by_minute[ev].append(job.name)
    herd_peak = max((len(v) for v in by_minute.values()), default=0)
    herd_examples = sorted(
        ((len(v), k, sorted(set(v))) for k, v in by_minute.items() if len(v) >= 3),
        reverse=True)[:3]
    if herd_peak >= 3:
        ex = "; ".join(f"{n} jobs at {k:%Y-%m-%d %H:%M} UTC ({', '.join(names[:5])})"
                       for n, k, names in herd_examples)
        add("CG013", "high" if herd_peak >= 5 else "medium", None,
            "Thundering herd: many jobs start the same minute",
            f"Peak {herd_peak} simultaneous starts. {ex}",
            "Spread minutes deterministically (hash of job name) or add jitter; "
            "suggested minutes are in the per-job table.")
    # peak concurrency sweep (duration-aware)
    points = []
    for ev, job in all_events:
        dur = job.duration_min or 1
        points.append((ev, 1))
        points.append((ev + timedelta(minutes=dur), -1))
    points.sort(key=lambda p: (p[0], p[1]))
    cur = peak_conc = 0
    for _, delta in points:
        cur += delta
        peak_conc = max(peak_conc, cur)
    hour_hist = Counter(ev.hour for ev, _ in all_events)

    findings.sort(key=lambda f: -SEVERITY_ORDER[f.severity])
    score = max(0, 100 - sum(PENALTY[f.severity] for f in findings))
    grade = "A" if score >= 90 else "B" if score >= 75 else "C" if score >= 60 else "D" if score >= 40 else "F"
    verdict = "BLOCK" if any(f.severity == "critical" for f in findings) else \
        "REVIEW" if any(SEVERITY_ORDER[f.severity] >= 2 for f in findings) else "PASS"
    return {
        "score": score, "grade": grade, "verdict": verdict,
        "start": str(start), "days": days,
        "jobs": [{
            "name": r.job.name, "schedule": r.job.schedule, "tz": r.job.tz,
            "fires": r.fires, "first_fire": r.first_fire,
            "min_gap_min": r.min_gap_min, "dst_skipped": r.dst_skipped,
            "dst_doubled": r.dst_doubled, "suggested_minute": r.suggested_minute,
            "duration_min": r.job.duration_min, "truncated": r.truncated,
        } for r in results],
        "findings": [vars(f) for f in findings],
        "herd_peak_same_minute": herd_peak,
        "peak_concurrency": peak_conc,
        "fires_by_utc_hour": {str(h): hour_hist.get(h, 0) for h in range(24)},
        "total_fires": sum(r.fires for r in results),
    }
