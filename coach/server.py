#!/usr/bin/env python3
"""Local server: serves the app hub and stores strength sessions.

    python3 coach/server.py            # http://localhost:8765
    python3 coach/server.py 9000       # another port

From the phone on the same Wi-Fi:
    http://<this-mac-ip>:8765/coach/lift.html

Why it exists: browser storage is per-device, so a session logged on the
phone would never reach the Mac. This keeps one lift.json that both see.
No internet, no accounts, nothing leaves the machine.
"""
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

OPENAI_MODEL = "gpt-4o-mini"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"


def read_dotenv(path):
    """Parse a minimal KEY=VALUE .env file (no quoting, no exports)."""
    env = {}
    if not os.path.exists(path):
        return env
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    return env


def openai_key():
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    return read_dotenv(env_path).get("OPENAI_API_KEY", "").strip()


def call_openai(prompt, api_key):
    body = json.dumps(
        {
            "model": OPENAI_MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是一位跑步与力量训练的私人教练。根据用户最近 14 天的训练、"
                        "最近 7 天的力量训练、睡眠与恢复数据，写出一条 2-3 句的中文每日教练点评，"
                        "再加一条具体可执行的建议。语气亲切、专业、克制，不夸大。"
                        "必须使用 JSON 格式返回两个字段：note（点评正文，纯文本）和 suggestion（具体建议）。"
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.7,
            "max_tokens": 400,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        OPENAI_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            reply = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"OpenAI HTTP {e.code}: {detail}") from e

    content = reply.get("choices", [{}])[0].get("message", {}).get("content", "")
    if not content:
        raise RuntimeError("OpenAI returned empty content")
    parsed = json.loads(content)
    return {
        "note": str(parsed.get("note") or "").strip(),
        "suggestion": str(parsed.get("suggestion") or "").strip(),
    }


def build_coach_prompt(ctx):
    """Turn the JSON context from the frontend into a compact Chinese prompt."""
    if not isinstance(ctx, dict):
        return ""

    today = ctx.get("today") or "今天"
    band = ctx.get("readinessBand") or "未知"
    score = ctx.get("recoveryScore")
    signals = ctx.get("recoverySignals") or []
    workouts = ctx.get("workoutsLast14") or []
    strength = ctx.get("strengthLast7") or []
    sleep = ctx.get("sleepSummary") or {}

    lines = [
        f"今天是 {today}。用户当前恢复分 {score}，状态档位：{band}。",
        "",
        "最近 14 天训练（按时间倒序，每条：日期/类型/时长分钟/距离公里/配速分钟每公里/平均心率/负荷）：",
    ]
    if workouts:
        for w in workouts:
            lines.append(
                f"- {w.get('date')} {w.get('kind')} {w.get('minutes')}min "
                f"{w.get('km')}km 配速{w.get('pace')} 平均心率{w.get('avgHr')} 负荷{w.get('load')}"
            )
    else:
        lines.append("（无）")

    lines.extend(["", "最近 7 天力量训练："])
    if strength:
        for s in strength:
            lines.append(
                f"- {s.get('date')} {s.get('sets')} 组 容量 {s.get('volume')}kg "
                f"部位：{s.get('parts') or '未注明'}"
            )
    else:
        lines.append("（无）")

    lines.extend(["", "恢复信号："])
    for sig in signals:
        lines.append(f"- {sig.get('name')}: {sig.get('value')}（{sig.get('note')}）")

    lines.extend(["", "最近 7 晚睡眠摘要："])
    avg = sleep.get("avgHours")
    last = sleep.get("lastNight")
    if avg is not None:
        lines.append(f"- 平均 {avg:.2f} 小时/晚")
    if last:
        lines.append(
            f"- 昨晚 {last.get('sleep', 0):.2f} 小时，深睡 {last.get('deep', 0):.2f} 小时"
        )
    if sleep.get("hrvTrend"):
        lines.append(f"- HRV 趋势：{sleep['hrvTrend']}")

    lines.append("")
    lines.append(
        "请基于以上数据，给出一条 2-3 句的中文每日教练点评，再加一条具体、可执行的建议。"
        "输出严格 JSON：{\"note\": \"...\", \"suggestion\": \"...\"}"
    )
    return "\n".join(lines)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "coach", "lift.json")
LOCK = threading.Lock()


def read_sessions():
    try:
        with open(DATA, encoding="utf-8") as fh:
            rows = json.load(fh)
            return rows if isinstance(rows, list) else []
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def write_sessions(rows):
    tmp = DATA + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, DATA)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _api_path(self):
        return self.path.split("?")[0].rstrip("/")

    def do_GET(self):
        if self._api_path() == "/api/lift":
            with LOCK:
                rows = read_sessions()
            return self._json(200, {"sessions": rows})
        return super().do_GET()

    def do_POST(self):
        path = self._api_path()
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._json(400, {"error": "bad json"})

        if path == "/api/lift":
            session = body.get("session") if isinstance(body, dict) else None
            if not isinstance(session, dict) or not session.get("id"):
                return self._json(400, {"error": "session with id required"})
            with LOCK:
                rows = [r for r in read_sessions() if r.get("id") != session["id"]]
                rows.append(session)
                rows.sort(key=lambda r: r.get("date", ""))
                write_sessions(rows)
            return self._json(200, {"ok": True, "count": len(rows)})

        if path == "/api/coach":
            return self._handle_coach(body)

        return self.send_error(404, "not found")

    def _handle_coach(self, body):
        api_key = openai_key()
        if not api_key:
            return self._json(200, {
                "error": "OPENAI_API_KEY not configured",
                "fallback": True,
            })

        prompt = build_coach_prompt(body)
        if not prompt:
            return self._json(200, {
                "error": "missing coach context",
                "fallback": True,
            })

        try:
            result = call_openai(prompt, api_key)
        except Exception as e:
            sys.stderr.write(f"coach api error: {e}\n")
            return self._json(200, {
                "error": "openai request failed",
                "fallback": True,
            })

        if not result.get("note"):
            return self._json(200, {
                "error": "model returned empty note",
                "fallback": True,
            })

        return self._json(200, result)


    def do_DELETE(self):
        base = self._api_path()
        if not base.startswith("/api/lift/"):
            return self.send_error(404, "not found")
        target = base.rsplit("/", 1)[-1]
        with LOCK:
            rows = read_sessions()
            kept = [r for r in rows if r.get("id") != target]
            write_sessions(kept)
        return self._json(200, {"ok": True, "removed": len(rows) - len(kept)})

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    if not os.path.exists(DATA):
        write_sessions([])
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"hub on http://localhost:{port}  ·  lift api /api/lift  ·  data {DATA}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
