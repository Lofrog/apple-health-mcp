"""Run: python tests/test_sleep.py"""
import os
import sys
import types

sys.modules["upstash_redis"] = types.SimpleNamespace(Redis=lambda **kw: None)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))
from ingest import compute_stats, parse_values


def sleep(*lines):
    return compute_stats(parse_values("\n".join(lines)), "sleep")


def row(stage, start, end, day="2026-12-23", end_day=None):
    return f"{stage}|{day}T{start}:00+07:00|{end_day or day}T{end}:00+07:00"


r = sleep(
    row("In Bed", "10:50", "19:00"), row("Core", "11:00", "13:00"),
    row("Core", "12:00", "13:00"),  # overlap counts once
    row("Глубокий сон", "13:00", "14:30"), row("Awake", "14:30", "14:40"),
    row("REM", "14:40", "16:00"), row("Core", "16:00", "18:30"),
    row("Core", "01:00", "01:40"),  # nap
)
assert (r["start"], r["end"]) == ("2026-12-23 11:00", "2026-12-23 18:30"), r
assert (r["asleep_min"], r["other_sleep_min"], r["quality"]) == (440, 40, "good"), r
assert r["stage_min"] == {"deep": 90, "core": 270, "rem": 80, "awake": 10, "unspecified": 0}, r
assert "skipped" not in r

assert sleep(row("Core", "23:00", "02:00", end_day="2026-12-24"))["asleep_min"] == 180
assert sleep("Core|вчера|сегодня") == {"skipped": {"count": 1, "example": "Core|вчера|сегодня"}}
a, b = "2026-12-23T11:00:00+07:00", "2026-12-23T12:00:00+07:00"
for line in (f"REM|{a}|{b}", f"{a}|{b}|REM", f"{a}|REM|{b}", f"{b}|{a}|REM"):
    assert sleep(line)["stage_min"]["rem"] == 60, line
for line in (f"REM|{a}", f"{a}|{b}", f"What|{a}|{b}", "REM|2026-12-23|2026-12-24", f"REM|2026-12-23|{b}"):
    assert sleep(line)["skipped"]["count"] == 1, line
assert sleep("REM", "Core", "Deep")["stages"]["REM"] == 1  # old Shortcut still works
print("ok")
