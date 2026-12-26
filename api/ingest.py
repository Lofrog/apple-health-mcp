"""
Health data ingestion endpoint.
Receives data from iOS Shortcuts and stores in Redis.
"""
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, unquote
from upstash_redis import Redis
from datetime import datetime, timedelta, timezone
import json
import os

API_KEY = os.environ.get("API_KEY", "")

redis = Redis(
    url=os.environ.get("UPSTASH_REDIS_REST_URL"),
    token=os.environ.get("UPSTASH_REDIS_REST_TOKEN")
)


def check_auth(headers) -> bool:
    if not API_KEY:
        return True
    auth = headers.get("Authorization", "")
    return auth == f"Bearer {API_KEY}"


def parse_values(raw: str) -> list:
    """Parse newline-separated values from iOS Shortcuts."""
    decoded = unquote(raw).replace("\r\n", "\n").replace("\r", "\n")
    values = []
    for v in decoded.split("\n"):
        v = v.strip()
        if v:
            try:
                values.append(float(v))
            except ValueError:
                values.append(v)
    return values


def compute_hr_zones(values: list) -> dict:
    """
    Calculate time spent in each heart rate zone.
    Zones based on typical training thresholds.
    """
    nums = [v for v in values if isinstance(v, (int, float))]
    if not nums:
        return {}

    zones = {
        "rest": 0,      # < 100 bpm
        "light": 0,     # 100-120 bpm (yoga, walking)
        "moderate": 0,  # 120-140 bpm (strength, easy cardio)
        "hard": 0,      # 140-160 bpm (tempo, harder cardio)
        "max": 0        # 160+ bpm (intervals, sprints)
    }

    for hr in nums:
        if hr < 100:
            zones["rest"] += 1
        elif hr < 120:
            zones["light"] += 1
        elif hr < 140:
            zones["moderate"] += 1
        elif hr < 160:
            zones["hard"] += 1
        else:
            zones["max"] += 1

    total = len(nums)
    return {
        "zones": zones,
        "zone_pct": {k: round(v / total * 100) for k, v in zones.items()},
        "training_load": zones["moderate"] + zones["hard"] + zones["max"],
        "high_intensity": zones["hard"] + zones["max"]
    }


def heart_rate_by_minute(values: list, times: list) -> dict:
    """Average bpm per minute as {date: {"HH:MM": bpm}}, in the phone's local time."""
    n = len(values)
    if len(times) not in (n, 2 * n):
        raise ValueError(f"{n} values but {len(times)} times, first times: {times[:2]}")
    for time in times:
        if "T" not in str(time):
            raise ValueError(f"not an ISO 8601 date with time: {time}")
    at = [datetime.fromisoformat(t) for t in times]
    if len(at) == 2 * n:
        # iOS sends start and end when the variable is typed as Date. Start and end of one
        # sample are close, so the layout with the smaller gaps is the right one.
        layouts = [(at[::2], at[1::2]), (at[:n], at[n:])]
        at = [min(pair) for pair in zip(*min(
            layouts, key=lambda x: sum(abs((b - a).total_seconds()) for a, b in zip(*x))))]
    minutes = {}
    for bpm, start in zip(values, at):
        if not isinstance(bpm, float):
            raise ValueError(f"not a number: {bpm}")
        minutes.setdefault(start.strftime("%Y-%m-%d"), {}).setdefault(start.strftime("%H:%M"), []).append(bpm)
    return {day: {m: round(sum(v) / len(v)) for m, v in by_minute.items()}
            for day, by_minute in minutes.items()}


# iOS may send stage names in the phone's language
SLEEP_STAGES = {
    "awake": ("awake", "бодр", "без сна"),
    "rem": ("rem", "быстр", "бдг"),
    "deep": ("deep", "глубок"),
    "core": ("core", "light", "основн", "базов", "легк", "лёгк"),
    "in_bed": ("bed", "кроват", "постел"),
    "unspecified": ("asleep", "сон", "спит"),
}


def union_minutes(intervals: list) -> int:
    """Minutes covered by the intervals, counting overlaps once."""
    total, covered_to = timedelta(), datetime.min.replace(tzinfo=timezone.utc)
    for start, end in sorted(intervals):
        total += max(end - max(start, covered_to), timedelta())
        covered_to = max(covered_to, end)
    return round(total.total_seconds() / 60)


def parse_sleep_line(line: str) -> tuple:
    """Split "stage|ISO start|ISO end" in any order: the iOS editor reorders the fields."""
    times, labels = [], []
    for part in line.split("|"):
        try:
            times.append(datetime.fromisoformat(part.strip()))
        except ValueError:
            labels.append(part.lower())
    (label,), (start, end) = labels, sorted(times)
    if start.tzinfo is None:
        raise ValueError("time without timezone")
    stage = next((s for s, words in SLEEP_STAGES.items() if any(w in label for w in words)), None)
    if stage is None:
        raise ValueError("unknown stage")
    return start, end, stage


def compute_sleep_timeline(lines: list) -> dict:
    """Durations and clock times from sleep sample lines."""
    samples, skipped = [], []
    for line in lines:
        try:
            start, end, stage = parse_sleep_line(line)
        except (ValueError, TypeError):
            skipped.append(line)
            continue
        if stage != "in_bed":
            samples.append((start, end, stage))

    # A gap over 2 hours starts a separate sleep, so naps don't stretch the night
    sessions, last_end = [], None
    for sample in sorted(samples):
        if last_end is None or sample[0] - last_end > timedelta(hours=2):
            sessions.append([])
            last_end = sample[1]
        sessions[-1].append(sample)
        last_end = max(last_end, sample[1])

    def asleep(session):
        return [(s, e) for s, e, stage in session if stage != "awake"]

    result = {}
    main = max(sessions, key=lambda x: union_minutes(asleep(x)), default=[])
    asleep_min = union_minutes(asleep(main))
    if asleep_min:
        minutes = {name: union_minutes([(s, e) for s, e, stage in main if stage == name])
                   for name in ("deep", "core", "rem", "awake", "unspecified")}
        fragmentation = round(minutes["awake"] / (asleep_min + minutes["awake"]) * 100, 1)
        result = {
            "start": min(s for s, _ in asleep(main)).strftime("%Y-%m-%d %H:%M"),
            "end": max(e for _, e in asleep(main)).strftime("%Y-%m-%d %H:%M"),
            "asleep_min": asleep_min,
            "stage_min": minutes,
            "other_sleep_min": sum(union_minutes(asleep(x)) for x in sessions if x is not main),
            "fragmentation_pct": fragmentation,
            "quality": "good" if fragmentation < 20 and minutes["rem"] and minutes["deep"] else
                       "fair" if fragmentation < 35 else "poor",
            "has_rem": minutes["rem"] > 0,
            "has_deep": minutes["deep"] > 0
        }
    if skipped:
        result["skipped"] = {"count": len(skipped), "example": skipped[0]}
    return result


def compute_sleep_stats(values: list) -> dict:
    """Analyze sleep. Bare stage names (no times) only give a stage count."""
    lines = [v for v in values if isinstance(v, str) and "|" in v]
    if lines:
        return compute_sleep_timeline(lines)

    stages = {"REM": 0, "Core": 0, "Deep": 0, "Awake": 0}
    for v in values:
        if isinstance(v, str):
            if "REM" in v:
                stages["REM"] += 1
            elif "Core" in v or "Light" in v:
                stages["Core"] += 1
            elif "Deep" in v:
                stages["Deep"] += 1
            elif "Awake" in v or "Wake" in v:
                stages["Awake"] += 1

    total = sum(stages.values())
    if total == 0:
        return {"values": values}

    fragmentation = round(stages["Awake"] / total * 100, 1)
    quality = "good" if fragmentation < 20 and stages["REM"] > 0 and stages["Deep"] > 0 else \
              "fair" if fragmentation < 35 else "poor"

    return {
        "stages": stages,
        "fragmentation_pct": fragmentation,
        "quality": quality,
        "has_rem": stages["REM"] > 0,
        "has_deep": stages["Deep"] > 0
    }


def compute_stats(values: list, key: str = "") -> dict:
    """Compute statistics for health samples."""
    key_lower = key.lower().strip()

    if key_lower == "sleep":
        return compute_sleep_stats(values)

    nums = [v for v in values if isinstance(v, (int, float))]
    if not nums:
        return {"count": len(values)}

    # Cumulative metrics: daily totals from Watch (filtered in iOS Shortcuts)
    # Steps, Exercise, Active Energy use "Group by: Day" + Watch source filter
    cumulative_metrics = ["steps", "exercise", "activeenergy"]

    if key_lower in cumulative_metrics:
        return {
            "total": round(max(nums)),
            "sources": len(nums)
        }

    # Discrete metrics: compute full statistics
    result = {
        "avg": round(sum(nums) / len(nums), 2),
        "min": round(min(nums), 2),
        "max": round(max(nums), 2),
        "count": len(nums)
    }

    # Add HR zones for heart rate data
    if key_lower == "heartrate":
        result["hr_zones"] = compute_hr_zones(nums)

    return result


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if not check_auth(self.headers):
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "unauthorized"}).encode())
            return

        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8")

        form_data = parse_qs(body)
        times = form_data.pop("heartRateTime", None)
        heart_rate = None
        if times:
            try:
                by_day = heart_rate_by_minute(
                    parse_values(form_data.get("heartRate", [""])[0]), parse_values(times[0]))
                for day, minutes in by_day.items():
                    redis.hset(f"hr:{day}", values=minutes)
                heart_rate = {"minutes": sum(len(m) for m in by_day.values())}
            except ValueError as e:
                heart_rate = {"error": str(e)}

        # Data from iOS Shortcuts is "last 1 day" = yesterday's data
        yesterday = datetime.now() - timedelta(days=1)
        date_key = yesterday.strftime("%Y-%m-%d")
        redis_key = f"health:{date_key}"

        existing = redis.get(redis_key)
        health_data = json.loads(existing) if existing else {}

        for key, values in form_data.items():
            raw = values[0] if values else ""
            parsed = parse_values(raw)
            health_data[key] = compute_stats(parsed, key)

        health_data["_updated"] = datetime.now().isoformat()
        redis.set(redis_key, json.dumps(health_data))

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "ok": True,
            "date": date_key,
            "keys": list(form_data.keys()),
            "sleep": health_data["sleep"] if "sleep" in form_data else None,
            "heart_rate_by_minute": heart_rate
        }, ensure_ascii=False).encode())

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "endpoint": "ingest",
            "method": "POST",
            "description": "Receives health data from iOS Shortcuts"
        }).encode())
