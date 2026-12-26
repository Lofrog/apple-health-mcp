"""Run: python tests/test_heart_rate.py"""
import io
import json
import os
import sys
import types
from urllib.parse import urlencode


class FakeRedis:
    def __init__(self, **kw):
        pass

    store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value):
        self.store[key] = value

    def hset(self, key, values):
        self.store.setdefault(key, {}).update({k: str(v) for k, v in values.items()})

    def hgetall(self, key):
        return self.store.get(key, {})


sys.modules["upstash_redis"] = types.SimpleNamespace(Redis=FakeRedis)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))
import ingest
import mcp


def push(**fields):
    body = urlencode(fields).encode()
    h = ingest.handler.__new__(ingest.handler)
    h.headers = {"Content-Length": len(body), "Authorization": f"Bearer {ingest.API_KEY}"}
    h.rfile, h.wfile = io.BytesIO(body), io.BytesIO()
    h.send_response = h.send_header = lambda *a: None
    h.end_headers = lambda: None
    h.do_POST()
    return json.loads(h.wfile.getvalue())


def read(start, end):
    return json.loads(mcp.handle_tool_call("get_heart_rate", {"start": start, "end": end}))


r = push(heartRate="100\n110\n130\n90", heartRateTime="\n".join(
    f"2026-01-0{t}+07:00" for t in ("1T23:59:05", "1T23:59:40", "2T00:01:00", "2T09:00:00")))
assert r["heart_rate_by_minute"] == {"minutes": 3}, r
assert r["keys"] == ["heartRate"], r
r = read("2026-01-01 23:30", "2026-01-02 00:30")  # window crosses midnight
assert r["bpm"] == {"2026-01-01 23:59": 105, "2026-01-02 00:01": 130}, r
assert (r["min"], r["max"], r["minutes_with_data"], r["minutes_in_window"]) == (105, 130, 2, 61), r

push(heartRate="95", heartRateTime="2026-01-02T10:00:00+07:00")  # a later push keeps earlier minutes
assert read("2026-01-02 09:00", "2026-01-02 10:00")["minutes_with_data"] == 2

# Typed as Date, the iOS variable sends start and end: in pairs, or all starts then all ends
starts = [f"2026-01-04T10:0{m}:00+07:00" for m in (2, 1, 0)]
ends = [t.replace(":00+", ":30+") for t in starts]
for times in ([t for pair in zip(starts, ends) for t in pair], starts + ends):
    FakeRedis.store.pop("hr:2026-01-04", None)
    push(heartRate="120\n110\n100", heartRateTime="\n".join(times))
    assert FakeRedis.store["hr:2026-01-04"] == {"10:00": "100", "10:01": "110", "10:02": "120"}, times

for hr, times in (("100\n110", "2026-01-03T10:00:00+07:00"), ("100", "2026-01-03"), ("100", "3 янв.")):
    r = push(heartRate=hr, heartRateTime=times)
    assert r["ok"] and "error" in r["heart_rate_by_minute"], r
assert "hr:2026-01-03" not in FakeRedis.store
assert push(heartRate="60\n70")["heart_rate_by_minute"] is None  # old Shortcut still works
day = next(v for k, v in FakeRedis.store.items() if k.startswith("health:"))
assert json.loads(day)["heartRate"]["avg"] == 65

for window in (("x", "y"), (None, None), ("2026-01-02 10:00", "2026-01-02 09:00"),
               ("2026-01-01 00:00", "2026-01-05 00:00"), ("2025-01-01 00:00", "2025-01-01 01:00")):
    assert "error" in read(*window), window
print("ok")
