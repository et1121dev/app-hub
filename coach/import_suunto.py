#!/usr/bin/env python3
"""Turn a Suunto app export folder into suunto.json for the coach page.

Usage:
    python3 import_suunto.py ~/Downloads/super87

The export has one .ndjson per month in activity/, recovery/, sleep/,
sleep_stages/, plus 226 .fit/.gpx workout files and user/user.json.

What we keep (the things Apple Health never gets from this watch):
  profile  - hrRest, hrMax, weight, height, birth date
  days     - per night: sleep hours and stages, quality, HRV, lowest HR,
             SpO2; per day: morning recovery peak, evening low, stress level
  latest   - the very last recovery reading, with its timestamp
  range    - first and last day covered

Everything is duplicated in the export (each sync rewrites the same night),
so records are de-duplicated: sleep by sleepId, recovery by timestamp.

No network, nothing uploaded.
"""
import glob
import json
import os
import statistics
import sys
from datetime import datetime

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "suunto.json")


def rows(path):
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue


def month_files(folder, name):
    return sorted(glob.glob(os.path.join(folder, name, "*.ndjson")))


def load_profile(folder):
    path = os.path.join(folder, "user", "user.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (ValueError, OSError):
        return {}
    keep = ("username", "gender", "birthDate", "weight", "height", "hrRest", "hrMax", "timezone")
    return {k: raw[k] for k in keep if k in raw}


def load_sleep(folder):
    """Longest real sleep per night, de-duplicated by sleepId."""
    by_id = {}
    for path in month_files(folder, "sleep"):
        for r in rows(path):
            e = r.get("entryData") or {}
            sid = e.get("sleepId")
            if sid is None or e.get("isNap"):
                continue
            seconds = e.get("duration") or 0
            if seconds < 3600:          # shorter than an hour is a fragment, not a night
                continue
            prev = by_id.get(sid)
            if prev is None or seconds > prev["seconds"]:
                by_id[sid] = {"seconds": seconds, "entry": e, "when": r.get("timestamp", "")}

    per_day = {}
    for item in by_id.values():
        e = item["entry"]
        day = item["when"][:10]
        if day not in per_day or item["seconds"] > per_day[day]["seconds"]:
            per_day[day] = item

    def hours(key):
        return round((per_day[day]["entry"].get(key) or 0) / 3600, 2)

    out = {}
    for day, item in per_day.items():
        e = item["entry"]
        hrv = e.get("avgHrv")
        out[day] = {
            "sleep": round(item["seconds"] / 3600, 2),
            "deep": round((e.get("deepSleepDuration") or 0) / 3600, 2),
            "light": round((e.get("lightSleepDuration") or 0) / 3600, 2),
            "rem": round((e.get("remSleepDuration") or 0) / 3600, 2),
            "quality": e.get("quality"),
            "hrv": round(hrv, 1) if hrv else None,
            "hrMin": round((e.get("hrMin") or 0) * 60) if e.get("hrMin") else None,
            "hrAvg": round((e.get("hrAvg") or 0) * 60) if e.get("hrAvg") else None,
            "spo2": e.get("maxSpo2"),
        }
    return out


def load_recovery(folder):
    """Recovery balance 0–1 in ten-minute steps, plus the stress state."""
    seen = set()
    per_day = {}
    latest = None
    for path in month_files(folder, "recovery"):
        for r in rows(path):
            ts = r.get("timestamp")
            if not ts or ts in seen:
                continue
            seen.add(ts)
            e = r.get("entryData") or {}
            balance = e.get("balance")
            if balance is None:
                continue
            slot = per_day.setdefault(ts[:10], {"rows": [], "stress": []})
            slot["rows"].append((ts[11:16], balance))
            if e.get("stressState") is not None:
                slot["stress"].append(e["stressState"])
            if latest is None or ts > latest["at"]:
                latest = {"at": ts, "balance": balance, "stress": e.get("stressState")}

    out = {}
    for day, slot in per_day.items():
        slot["rows"].sort()
        values = [b for _, b in slot["rows"]]
        morning = [b for t, b in slot["rows"] if t <= "10:00"]
        out[day] = {
            "morning": round(max(morning) * 100) if morning else round(max(values) * 100),
            "evening": round(slot["rows"][-1][1] * 100),
            "low": round(min(values) * 100),
            "stress": round(statistics.fmean(slot["stress"]), 1) if slot["stress"] else None,
        }
    return out, latest


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    folder = os.path.expanduser(sys.argv[1])
    if not os.path.isdir(folder):
        sys.exit(f"No folder at {folder}")

    profile = load_profile(folder)
    sleep = load_sleep(folder)
    recovery, latest = load_recovery(folder)

    days = []
    for day in sorted(set(sleep) | set(recovery))[-400:]:
        s = sleep.get(day, {})
        r = recovery.get(day, {})
        days.append({
            "date": day,
            "sleep": s.get("sleep"),
            "deep": s.get("deep"),
            "light": s.get("light"),
            "rem": s.get("rem"),
            "quality": s.get("quality"),
            "hrv": s.get("hrv"),
            "hrMin": s.get("hrMin"),
            "spo2": s.get("spo2"),
            "recovery": r.get("morning"),
            "evening": r.get("evening"),
            "low": r.get("low"),
            "stress": r.get("stress"),
        })

    payload = {
        "generated": datetime.now().isoformat(timespec="seconds"),
        "source": os.path.basename(folder.rstrip("/")),
        "profile": profile,
        "latest": latest,
        "firstDay": days[0]["date"] if days else None,
        "lastDay": days[-1]["date"] if days else None,
        "nights": len(sleep),
        "days": days,
    }
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"{len(days)} days ({payload['firstDay']} → {payload['lastDay']}), "
          f"{len(sleep)} nights → {OUT} ({os.path.getsize(OUT)/1024:.0f} KB)")
    if latest:
        print(f"last recovery reading: {latest['at']} · {round(latest['balance']*100)}/100")


if __name__ == "__main__":
    main()
