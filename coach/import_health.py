#!/usr/bin/env python3
"""Turn an Apple Health export into workouts.json for the coach page.

Usage:
    python3 import_health.py ~/Downloads/export.zip
    python3 import_health.py ~/Downloads/apple_health_export/export.xml

Writes workouts.json next to this script with:
  workouts  - every training session, plus average/max heart rate and time in
              each heart-rate zone (zones worked out from the actual HR samples)
  weeks     - 12-week rollup for the bar chart
  days      - last 400 days of resting HR, HRV (SDNN) and sleep hours
  vo2max    - the VO2max readings, for the nearest-reading lookup
  hrMax     - the max heart rate the zones are built on

No network, nothing uploaded.
"""
import json
import os
import sys
import zipfile
import statistics
from array import array
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
import xml.etree.ElementTree as ET

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "workouts.json")

NAMES = {
    "HKWorkoutActivityTypeRunning": "跑步",
    "HKWorkoutActivityTypeWalking": "步行",
    "HKWorkoutActivityTypeCycling": "骑行",
    "HKWorkoutActivityTypeHiking": "徒步",
    "HKWorkoutActivityTypeSwimming": "游泳",
    "HKWorkoutActivityTypeFunctionalStrengthTraining": "力量训练",
    "HKWorkoutActivityTypeTraditionalStrengthTraining": "力量训练",
    "HKWorkoutActivityTypeHighIntensityIntervalTraining": "HIIT",
    "HKWorkoutActivityTypeYoga": "瑜伽",
    "HKWorkoutActivityTypeRowing": "划船",
    "HKWorkoutActivityTypeElliptical": "椭圆机",
    "HKWorkoutActivityTypeStairClimbing": "爬楼",
    "HKWorkoutActivityTypeCoreTraining": "核心训练",
    "HKWorkoutActivityTypeFlexibility": "拉伸",
    "HKWorkoutActivityTypeMindAndBody": "身心",
    "HKWorkoutActivityTypeSoccer": "足球",
    "HKWorkoutActivityTypeBasketball": "篮球",
    "HKWorkoutActivityTypeBadminton": "羽毛球",
}

DIST_TYPES = {
    "HKQuantityTypeIdentifierDistanceWalkingRunning",
    "HKQuantityTypeIdentifierDistanceCycling",
    "HKQuantityTypeIdentifierDistanceSwimming",
    "HKQuantityTypeIdentifierDistanceRowing",
    "HKQuantityTypeIdentifierDistanceWheelchair",
    "HKQuantityTypeIdentifierDistanceDownhillSnowSports",
    "HKQuantityTypeIdentifierDistanceCrossCountrySkiing",
}
ENERGY_TYPES = {"HKQuantityTypeIdentifierActiveEnergyBurned"}
KM = {"km": 1.0, "mi": 1.60934, "m": 0.001, "yd": 0.0009144, "ft": 0.0003048}
KCAL = {"cal": 1.0, "kcal": 1.0, "kj": 0.239006}

RHR = "HKQuantityTypeIdentifierRestingHeartRate"
HRV = "HKQuantityTypeIdentifierHeartRateVariabilitySDNN"
VO2 = "HKQuantityTypeIdentifierVO2Max"
SLEEP = "HKCategoryTypeIdentifierSleepAnalysis"
HR = "HKQuantityTypeIdentifierHeartRate"
SLEEP_ASLEEP = "HKCategoryValueSleepAnalysisAsleep"

ZONE_EDGES = (0.60, 0.70, 0.80, 0.90)
MAX_DAYS = 400
LOCAL_TZ = timezone(timedelta(hours=8))   # the export's timestamps are +0800


def parse_dt(raw):
    return datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S %z")


def num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def open_export(path):
    """Return (handle, closer) for the export.xml inside a zip or on disk."""
    if path.endswith(".zip"):
        zf = zipfile.ZipFile(path)
        inner = next(n for n in zf.namelist() if n.endswith("export.xml"))
        return zf.open(inner), zf.close
    return open(path, "rb"), (lambda: None)


def stats_from_children(el):
    km = kcal = 0.0
    avg_hr = max_hr = None
    for child in el:
        if child.tag != "WorkoutStatistics":
            continue
        kind = child.get("type", "")
        unit = (child.get("unit") or "").lower()
        if kind in DIST_TYPES:
            km += num(child.get("sum")) * KM.get(unit, 0.0)
        elif kind in ENERGY_TYPES:
            kcal += num(child.get("sum")) * KCAL.get(unit, 0.0)
        elif kind == HR:
            avg_hr = num(child.get("average")) or None
            max_hr = num(child.get("maximum")) or None
    return km, kcal, avg_hr, max_hr


def collect(path):
    """Pass 1: workouts, resting HR, HRV, sleep, VO2max."""
    workouts = []
    days = {}
    vo2 = []

    handle, close = open_export(path)
    try:
        for _event, el in ET.iterparse(handle, events=("end",)):
            tag = el.tag
            if tag == "Workout":
                kind_raw = el.get("workoutActivityType", "")
                kind = NAMES.get(kind_raw, kind_raw.replace("HKWorkoutActivityType", ""))
                start, end = parse_dt(el.get("startDate")), parse_dt(el.get("endDate"))
                minutes = num(el.get("duration")) if el.get("durationUnit") in ("min", "minute") \
                    else (end - start).total_seconds() / 60
                km, kcal, avg_hr, max_hr = stats_from_children(el)
                workouts.append({
                    "date": start.isoformat(),
                    "kind": kind,
                    "minutes": round(minutes, 1),
                    "km": round(km, 2),
                    "kcal": round(kcal) if kcal else 0,
                    "pace": None,
                    "source": el.get("sourceName", ""),
                    "avgHr": round(avg_hr) if avg_hr else None,
                    "maxHr": round(max_hr) if max_hr else None,
                    "zones": None,
                    "_start": start.timestamp(),
                    "_end": end.timestamp(),
                })
                el.clear()
            elif tag == "Record":
                kind = el.get("type")
                if kind in (RHR, HRV, VO2, SLEEP):
                    start, end = el.get("startDate"), el.get("endDate")
                    value = el.get("value") or ""
                    if kind == SLEEP:
                        if value.startswith(SLEEP_ASLEEP) and start and end:
                            try:
                                s, e = parse_dt(start), parse_dt(end)
                            except ValueError:
                                el.clear()
                                continue
                            hours = (e - s).total_seconds() / 3600
                            if 0 < hours < 16:
                                day = e.date().isoformat()
                                slot = days.setdefault(day, {"rhr": [], "hrv": [], "sleep": {}})
                                src = el.get("sourceName") or "?"
                                slot["sleep"].setdefault(src, []).append(
                                    (s.timestamp(), e.timestamp()))
                    elif kind == VO2:
                        if start and value:
                            vo2.append({"date": start[:10], "value": round(num(value), 1)})
                    else:
                        if start and value:
                            day = start[:10]
                            slot = days.setdefault(day, {"rhr": [], "hrv": [], "sleep": {}})
                            bucket = slot["rhr"] if kind == RHR else slot["hrv"]
                            bucket.append(num(value))
                el.clear()
    finally:
        close()

    return workouts, days, vo2


def collect_heart(path):
    """Pass 2: heart-rate samples, as (timestamp, bpm) arrays."""
    ts = array("q")
    bpm = array("h")
    handle, close = open_export(path)
    try:
        for _event, el in ET.iterparse(handle, events=("end",)):
            if el.tag == "Record" and el.get("type") == HR:
                start, value = el.get("startDate"), el.get("value")
                if start and value:
                    try:
                        t = parse_dt(start).timestamp()
                        v = int(float(value))
                    except (ValueError, OverflowError):
                        el.clear()
                        continue
                    if 25 <= v <= 235:
                        ts.append(int(t))
                        bpm.append(v)
                el.clear()
            elif el.tag == "Record":
                el.clear()
    finally:
        close()
    return ts, bpm


def estimate_hrmax(workouts):
    seen = sorted(w["maxHr"] for w in workouts if w.get("maxHr"))
    if len(seen) < 10:
        return 190
    idx = min(len(seen) - 1, int(len(seen) * 0.95))
    return int(max(170, min(205, seen[idx])))


def zone_of(value, hr_max):
    frac = value / hr_max
    for i, edge in enumerate(ZONE_EDGES):
        if frac < edge:
            return i
    return len(ZONE_EDGES)


def assign_zones(workouts, ts, bpm, hr_max):
    """Time in each zone, from the real HR samples inside each workout.

    Also fills in average / max heart rate from those samples when the workout
    record itself didn't carry them (Suunto workouts, for example).
    """
    order = sorted(range(len(workouts)), key=lambda i: workouts[i]["_start"])
    starts = [workouts[i]["_start"] for i in order]
    counts = {i: [0, 0, 0, 0, 0] for i in order}
    totals = {i: 0 for i in order}
    peak = {i: 0 for i in order}

    for t, v in zip(ts, bpm):
        pos = bisect_right(starts, t) - 1
        if pos < 0:
            continue
        idx = order[pos]
        if t <= workouts[idx]["_end"]:
            counts[idx][zone_of(v, hr_max)] += 1
            totals[idx] += v
            peak[idx] = max(peak[idx], v)

    for idx, buckets in counts.items():
        total = sum(buckets)
        if not total:
            continue
        minutes = workouts[idx]["minutes"]
        workouts[idx]["zones"] = [round(minutes * b / total, 1) for b in buckets]
        if not workouts[idx]["avgHr"]:
            workouts[idx]["avgHr"] = round(totals[idx] / total)
        if not workouts[idx]["maxHr"]:
            workouts[idx]["maxHr"] = peak[idx]


def union_hours(intervals):
    """Merged length in hours, so overlapping sleep stages don't double count."""
    total = 0.0
    cur_s = cur_e = None
    for a, b in sorted(intervals):
        if cur_e is None:
            cur_s, cur_e = a, b
        elif a <= cur_e:
            cur_e = max(cur_e, b)
        else:
            total += (cur_e - cur_s) / 3600
            cur_s, cur_e = a, b
    if cur_e is not None:
        total += (cur_e - cur_s) / 3600
    return total


def night_heart(ts, bpm):
    """Lowest tenth of the heart rate between midnight and 08:00, per day.

    A resting-heart-rate stand-in for people whose watch writes raw HR but no
    resting HR / HRV records.
    """
    buckets = {}
    for t, v in zip(ts, bpm):
        local = datetime.fromtimestamp(t, LOCAL_TZ)
        if local.hour < 8:
            buckets.setdefault(local.date().isoformat(), []).append(v)
    out = {}
    for day, values in buckets.items():
        if len(values) < 20:
            continue
        values.sort()
        out[day] = values[len(values) // 10]
    return out


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    src = os.path.expanduser(sys.argv[1])
    if not os.path.exists(src):
        sys.exit(f"No file at {src}")

    print("pass 1/2: workouts, sleep, resting HR, HRV, VO2max …")
    workouts, days, vo2 = collect(src)
    hr_max = estimate_hrmax(workouts)
    print(f"  {len(workouts)} workouts, {len(days)} days with signals, HRmax ≈ {hr_max}")

    print("pass 2/2: heart-rate samples, for the zones …")
    ts, bpm = collect_heart(src)
    print(f"  {len(ts):,} HR samples")
    assign_zones(workouts, ts, bpm, hr_max)

    for w in workouts:
        if not w["pace"] and w["km"] > 0.5 and w["kind"] in ("跑步", "步行", "徒步"):
            w["pace"] = round(w["minutes"] / w["km"], 2)

    workouts.sort(key=lambda w: w["date"])

    weeks = {}
    for w in workouts:
        d = datetime.fromisoformat(w["date"])
        monday = (d - timedelta(days=d.weekday())).date().isoformat()
        slot = weeks.setdefault(monday, {"week": monday, "minutes": 0.0, "km": 0.0, "sessions": 0})
        slot["minutes"] = round(slot["minutes"] + w["minutes"], 1)
        slot["km"] = round(slot["km"] + w["km"], 2)
        slot["sessions"] += 1

    day_rows = []
    night = night_heart(ts, bpm)
    for day in sorted(set(days) | set(night))[-MAX_DAYS:]:
        slot = days.get(day, {"rhr": [], "hrv": [], "sleep": {}})
        sleep = max(union_hours(iv) for iv in slot["sleep"].values()) if slot["sleep"] else None
        day_rows.append({
            "date": day,
            "rhr": round(statistics.fmean(slot["rhr"])) if slot["rhr"] else None,
            "hrv": round(statistics.fmean(slot["hrv"]), 1) if slot["hrv"] else None,
            "sleep": round(sleep, 1) if sleep else None,
            "nightHr": night.get(day),
        })

    vo2 = vo2[-MAX_DAYS:]
    payload = {
        "generated": datetime.now().isoformat(timespec="seconds"),
        "count": len(workouts),
        "hrMax": hr_max,
        "workouts": workouts,
        "weeks": sorted(weeks.values(), key=lambda x: x["week"])[-12:],
        "days": day_rows,
        "vo2max": vo2,
        "vo2maxLatest": vo2[-1] if vo2 else None,
    }

    for w in payload["workouts"]:
        w.pop("_start", None)
        w.pop("_end", None)

    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    size = os.path.getsize(OUT) / 1024
    print(f"Read {len(workouts)} workouts → {OUT} ({size:.0f} KB)")


if __name__ == "__main__":
    main()
