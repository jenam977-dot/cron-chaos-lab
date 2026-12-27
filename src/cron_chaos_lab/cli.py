"""cron-chaos CLI."""
from __future__ import annotations

import argparse
import html
import json
import sys
from datetime import date
from pathlib import Path

from . import __version__
from .core import SEVERITY_ORDER, analyze, load_jobs


def _table(rep: dict) -> str:
    lines = [f"Cron Chaos Lab — {rep['verdict']}  score {rep['score']}/100 ({rep['grade']})",
             f"Simulated {rep['days']} days from {rep['start']}: {len(rep['jobs'])} job(s), "
             f"{rep['total_fires']} fires, herd peak {rep['herd_peak_same_minute']} same-minute, "
             f"peak concurrency {rep['peak_concurrency']}", ""]
    for j in rep["jobs"]:
        lines.append(f"  {j['name']:<24} {j['schedule']:<16} {j['tz']:<18} fires={j['fires']:<7} "
                     f"gap={j['min_gap_min']}m dst_skip={j['dst_skipped']} dst_double={j['dst_doubled']} "
                     f"suggest=:{j['suggested_minute']:02d}" if j["suggested_minute"] is not None else
                     f"  {j['name']:<24} {j['schedule']:<16} {j['tz']:<18} fires={j['fires']}")
    if rep["findings"]:
        lines.append("")
        for f in rep["findings"]:
            lines.append(f"[{f['severity'].upper()}] {f['code']} {f['job']}: {f['title']}")
            lines.append(f"    {f['detail']}")
            lines.append(f"    fix: {f['fix']}")
    else:
        lines.append("\nNo findings. Schedules survive DST, overlap and herd checks.")
    return "\n".join(lines)


def _markdown(rep: dict) -> str:
    out = [f"# Cron Chaos Lab — {rep['verdict']} ({rep['score']}/100 {rep['grade']})", "",
           f"Simulated {rep['days']} days from {rep['start']}: {rep['total_fires']} fires, "
           f"herd peak {rep['herd_peak_same_minute']}, peak concurrency {rep['peak_concurrency']}.", "",
           "| Job | Schedule | TZ | Fires | DST skip | DST double | Suggested minute |",
           "|---|---|---|---|---|---|---|"]
    for j in rep["jobs"]:
        sug = f":{j['suggested_minute']:02d}" if j["suggested_minute"] is not None else "-"
        out.append(f"| {j['name']} | `{j['schedule']}` | {j['tz']} | {j['fires']} | "
                   f"{j['dst_skipped']} | {j['dst_doubled']} | {sug} |")
    out.append("")
    for f in rep["findings"]:
        out += [f"## [{f['severity'].upper()}] {f['code']} {f['job']}: {f['title']}",
                f["detail"], f"**Fix:** {f['fix']}", ""]
    return "\n".join(out)


def _html(rep: dict) -> str:
    esc = html.escape
    hist = rep["fires_by_utc_hour"]
    peak = max(hist.values()) or 1
    bars = "".join(
        f'<div class="bar" title="{h}:00 UTC — {hist[str(h)]} fires">'
        f'<div style="height:{max(2, hist[str(h)] * 100 // peak)}%"></div><span>{h}</span></div>'
        for h in range(24))
    rows = "".join(
        f"<tr><td>{esc(j['name'])}</td><td><code>{esc(j['schedule'])}</code></td>"
        f"<td>{esc(j['tz'])}</td><td>{j['fires']}</td><td>{j['dst_skipped']}</td>"
        f"<td>{j['dst_doubled']}</td></tr>" for j in rep["jobs"])
    finds = "".join(
        f'<div class="f {f["severity"]}"><b>[{f["severity"].upper()}] {f["code"]} '
        f'{esc(f["job"])}: {esc(f["title"])}</b><p>{esc(f["detail"])}</p>'
        f'<p class="fix">Fix: {esc(f["fix"])}</p></div>' for f in rep["findings"])
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Cron Chaos Lab — {rep['verdict']}</title><style>
body{{font-family:system-ui,sans-serif;margin:2rem;background:#0d1117;color:#e6edf3}}
table{{border-collapse:collapse}}td,th{{border:1px solid #30363d;padding:.4rem .7rem}}
.chart{{display:flex;align-items:flex-end;gap:3px;height:140px;margin:1rem 0}}
.bar{{flex:1;display:flex;flex-direction:column;justify-content:flex-end;height:100%;text-align:center}}
.bar div{{background:#f0883e;min-height:2px}}.bar span{{font-size:.65rem;color:#8b949e}}
.f{{border-left:4px solid #8b949e;padding:.5rem 1rem;margin:.6rem 0;background:#161b22}}
.f.critical{{border-color:#f85149}}.f.high{{border-color:#f0883e}}.f.medium{{border-color:#d29922}}
.fix{{color:#3fb950}}</style></head><body>
<h1>Cron Chaos Lab — {rep['verdict']} · {rep['score']}/100 ({rep['grade']})</h1>
<p>Simulated {rep['days']} days from {rep['start']}: {rep['total_fires']} fires,
herd peak {rep['herd_peak_same_minute']} same-minute starts,
peak concurrency {rep['peak_concurrency']}.</p>
<h2>Fires by UTC hour</h2><div class="chart">{bars}</div>
<table><tr><th>Job</th><th>Schedule</th><th>TZ</th><th>Fires</th><th>DST skip</th><th>DST double</th></tr>
{rows}</table>{finds}</body></html>"""


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="cron-chaos",
                                description="Simulate a year of cron fires: DST skips/doubles, "
                                            "overlap, thundering herds, impossible dates.")
    p.add_argument("--version", action="version", version=f"cron-chaos {__version__}")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("scan", help="scan a crontab / JSON / YAML file or directory")
    s.add_argument("path")
    s.add_argument("--days", type=int, default=370)
    s.add_argument("--from", dest="start", default=None, help="start date YYYY-MM-DD")
    s.add_argument("--tz", default="UTC", help="default timezone for jobs without one")
    s.add_argument("--format", choices=["table", "json", "markdown", "html"], default="table")
    s.add_argument("--fail-on", choices=list(SEVERITY_ORDER), default="high")
    s.add_argument("--min-score", type=int, default=0)
    args = p.parse_args(argv)
    if args.cmd != "scan":
        p.print_help()
        return 2
    path = Path(args.path)
    if not path.exists():
        print(f"error: no such path: {path}", file=sys.stderr)
        return 2
    jobs = load_jobs(path, args.tz)
    if not jobs:
        print("error: no schedules found (crontab lines, JSON jobs, or YAML cron:/schedule:)",
              file=sys.stderr)
        return 2
    try:
        start = date.fromisoformat(args.start) if args.start else date.today()
    except ValueError:
        print("error: --from must be YYYY-MM-DD", file=sys.stderr)
        return 2
    rep = analyze(jobs, start, days=args.days)
    print({"table": _table, "markdown": _markdown, "html": _html}.get(
        args.format, lambda r: json.dumps(r, indent=2))(rep))
    worst = max((SEVERITY_ORDER[f["severity"]] for f in rep["findings"]), default=-1)
    if worst >= SEVERITY_ORDER[args.fail_on] or rep["score"] < args.min_score:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
