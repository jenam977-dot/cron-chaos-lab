import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cron_chaos_lab.cli import main
from cron_chaos_lab.core import Job, analyze, parse_cron, parse_crontab, parse_yaml_schedules

START = date(2026, 1, 1)


def codes(rep):
    return {f["code"] for f in rep["findings"]}


def test_parse_names_steps_ranges():
    e = parse_cron("*/15 9-17 * JAN-MAR MON-FRI")
    assert e.minutes == {0, 15, 30, 45}
    assert e.months == {1, 2, 3}
    assert e.dow == {1, 2, 3, 4, 5}
    assert parse_cron("0 0 * * 7").dow == {0}  # Sunday 7 == 0
    assert parse_cron("@daily").hours == {0}


def test_dst_skip_and_double_new_york():
    rep = analyze([Job("a", "30 2 * * *", tz="America/New_York"),
                   Job("b", "30 1 * * *", tz="America/New_York")], START, days=370)
    jobs = {j["name"]: j for j in rep["jobs"]}
    assert jobs["a"]["dst_skipped"] >= 1   # spring-forward 02:30 never exists
    assert jobs["b"]["dst_doubled"] >= 1   # fall-back 01:30 happens twice
    assert {"CG004", "CG005"} <= codes(rep)


def test_utc_has_no_dst():
    rep = analyze([Job("a", "30 2 * * *", tz="UTC")], START, days=370)
    assert rep["jobs"][0]["dst_skipped"] == 0
    assert rep["jobs"][0]["fires"] == 370


def test_dom_dow_or_surprise():
    rep = analyze([Job("x", "0 0 1 * 1")], START, days=365)
    assert "CG006" in codes(rep)
    assert rep["jobs"][0]["fires"] > 60  # Mondays + firsts, not ~2


def test_month_end_and_never():
    rep = analyze([Job("m", "0 0 31 * *"), Job("never", "0 0 30 2 *")], START, days=370)
    assert "CG007" in codes(rep)
    assert "CG003" in codes(rep)
    assert rep["verdict"] == "BLOCK"


def test_overlap_and_herd():
    jobs = [Job(f"b{i}", "0 0 * * *", duration_min=90) for i in range(3)]
    jobs.append(Job("poller", "*/5 * * * *", duration_min=12))
    rep = analyze(jobs, START, days=60)
    assert "CG013" in codes(rep)          # 3 jobs same minute
    assert "CG009" in codes(rep)          # poller 12m > 5m gap
    assert rep["herd_peak_same_minute"] >= 3
    assert rep["peak_concurrency"] >= 3


def test_good_schedule_passes():
    rep = analyze([Job("billing", "17 4 * * *", tz="America/New_York",
                       critical=True, idempotent=True, lock=True, duration_min=20)],
                  START, days=370)
    assert rep["verdict"] == "PASS"
    assert rep["score"] == 100


def test_parsers():
    jobs = parse_crontab("# duration=90 lock=no tz=Europe/Berlin\n30 2 * * * /bin/etl --full\n"
                         "@daily /bin/report\nSHELL=/bin/bash\n", "t", "UTC")
    assert len(jobs) == 2
    assert jobs[0].duration_min == 90 and jobs[0].tz == "Europe/Berlin"
    y = parse_yaml_schedules("jobs:\n  build:\n    steps:\n      - name: nightly\n"
                             "  schedule:\n    - cron: '30 2 * * *'\n"
                             "spec:\n  schedule: \"0 0 * * *\"\n", "t", "UTC")
    assert {j.schedule for j in y} == {"30 2 * * *", "0 0 * * *"}


def test_cli_exit_codes(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"jobs": [
        {"name": "billing", "schedule": "30 1 * * *", "timezone": "America/New_York",
         "critical": True, "idempotent": False}]}))
    assert main(["scan", str(bad), "--from", "2026-01-01"]) == 1
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"jobs": [
        {"name": "ok", "schedule": "17 4 * * *", "timezone": "UTC"}]}))
    assert main(["scan", str(good), "--from", "2026-01-01"]) == 0
    assert main(["scan", str(tmp_path / "missing")]) == 2
    assert main(["scan", str(good), "--from", "2026-01-01", "--format", "html"]) == 0
    assert "<!DOCTYPE html>" in capsys.readouterr().out
