"""Dallas Mem0 memory for the phone agent (Dec 11, 2026). OFF unless DALLAS_MEM0_KEY is set on Render.
Namespace: DALLAS_AGENT_ID (default phone_agent) on https://mem0.bnbbutler.net/webhook (mem0-search / mem0-add, header X-Mem0-Key).
Reads: property_info adds Dallas matches when the pack has no documented answer. Writes: one short redacted call note per end-of-call report.
Never sends codes, passwords, Wi-Fi details, full phone numbers or emails; the key is never logged."""
from __future__ import annotations
import hashlib, json, os, re, urllib.request

BASE = os.environ.get("DALLAS_BASE", "https://mem0.bnbbutler.net/webhook").rstrip("/")
AGENT = os.environ.get("DALLAS_AGENT_ID", "phone_agent")
TIMEOUT = float(os.environ.get("DALLAS_TIMEOUT", "4"))
_SECRET = re.compile(r"(?i)\b(code|password|passcode|pin|wi-?fi|ssid|combination)\b.{0,30}\b[A-Za-z0-9#*-]{4,}\b|\b\d{4,8}#\b")
_PHONE = re.compile(r"\+?1?[\s.-]?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


def enabled():
    return bool(os.environ.get("DALLAS_MEM0_KEY", "").strip())


def _post(endpoint, body):
    req = urllib.request.Request(f"{BASE}/{endpoint}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "curl/8.5.0", "X-Mem0-Key": os.environ["DALLAS_MEM0_KEY"].strip()})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read() or b"{}")


def clean(text):
    t = _EMAIL.sub("[email]", _PHONE.sub("[phone]", text or ""))
    return None if _SECRET.search(t) else t[:740]


def search(query, limit=4):
    """Return a list of short memory texts, or [] when off or on any error (answers never wait long on Dallas)."""
    if not enabled():
        return []
    try:
        d = _post("mem0-search", {"agent_id": AGENT, "query": query[:500], "limit": limit})
        rows = d.get("results") or d.get("memories") or d.get("data") or (d if isinstance(d, list) else [])
        out = []
        for r in rows:
            t = r.get("memory") or r.get("text") or r.get("content") if isinstance(r, dict) else str(r)
            t = clean(t or "")
            if t:
                out.append(t)
        return out[:limit]
    except Exception:
        return []


def add(text, request_id=None):
    if not enabled():
        return False
    t = clean(text)
    if not t:
        return False
    body = {"agent_id": AGENT, "source": "grokbot", "text": t,
            "request_id": request_id or "pa-" + hashlib.sha256(t.encode()).hexdigest()[:20]}
    try:
        _post("mem0-add", body)
        return True
    except Exception:
        return False


def call_note(rec):
    """One-line redacted call note from the webhook's learning record."""
    parts = ["[PA:call] Phone agent call", (rec.get("started_at") or rec.get("start") or "")[:16],
             "property: " + str(rec.get("property") or "unknown"), "ended: " + str(rec.get("ended_reason") or ""),
             "forwarded_to_answerpoint" if rec.get("forwarded_to_answerpoint") else "",
             "summary: " + str(rec.get("summary") or "")]
    return add(" | ".join(p for p in parts if p), request_id="pa-call-" + str(rec.get("call_id") or "")[:40])
