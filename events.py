"""Persistent event stream for the phone agent (Dec 3, 2026): approvals, flags and new Enso upgrade requests.
The webhook runs on Render and cannot write the owner's box, so every event is kept here and a box routine polls GET/POST /admin/events?since=<seq>.
Storage: Upstash Redis REST (FEED_STORE_URL/FEED_STORE_TOKEN, values Fernet-encrypted with FEED_ENC_KEY) when configured, always mirrored in memory.
Events carry property nickname, last 4 of the confirmation code, dates, kind and a short text. Never codes, links, contact details or transcripts."""
from __future__ import annotations
import collections, json, os, threading, time
from datetime import datetime, timezone
import feed_store

LIST_KEY, SEQ_KEY, SEEN_KEY, MAX = "bo_events", "bo_event_seq", "bo_seen", 500
_MEM = collections.deque(maxlen=MAX)
_SEEN = set()
_LOCK = threading.Lock()
_LAST_SEQ = [0]
_ERR = {"last": None}


def _ext():
    return feed_store.external_ready()


def emit(kind, text, urgent=False, data=None):
    """Record one event; returns it. kind: approved | flag | request_new | approval_error."""
    with _LOCK:
        seq = None
        if _ext():
            try:
                seq = int(feed_store._redis(["INCR", SEQ_KEY]))
            except Exception as e:
                _ERR["last"] = type(e).__name__
        if seq is None or seq <= _LAST_SEQ[0]:
            seq = _LAST_SEQ[0] + 1
        _LAST_SEQ[0] = seq
        rec = {"seq": seq, "at": datetime.now(timezone.utc).isoformat(), "kind": kind, "urgent": bool(urgent), "text": str(text)[:400], "data": data or {}}
        _MEM.append(rec)
    if _ext():
        try:
            blob = feed_store._enc().encrypt(json.dumps(rec).encode()).decode()
            feed_store._redis(["LPUSH", LIST_KEY, blob]); feed_store._redis(["LTRIM", LIST_KEY, 0, MAX - 1])
        except Exception as e:
            _ERR["last"] = type(e).__name__
    return rec


def since(seq=0, limit=200):
    """Events with seq > given, oldest first. Redis is the source of truth when configured; memory is the fallback."""
    rows = []
    if _ext():
        try:
            for blob in feed_store._redis(["LRANGE", LIST_KEY, 0, MAX - 1]) or []:
                try:
                    rows.append(json.loads(feed_store._enc().decrypt(blob.encode())))
                except Exception:
                    continue
        except Exception as e:
            _ERR["last"] = type(e).__name__
            rows = []
    if not rows:
        with _LOCK:
            rows = list(_MEM)
    rows = [r for r in rows if int(r.get("seq", 0)) > int(seq)]
    rows.sort(key=lambda r: r["seq"])
    return rows[:limit]


def seen_new(key):
    """True the first time this key is seen (persisted in Redis when configured), False after."""
    k = str(key)[:200]
    with _LOCK:
        if k in _SEEN:
            return False
        _SEEN.add(k)
    if _ext():
        try:
            return int(feed_store._redis(["SADD", SEEN_KEY, k])) == 1
        except Exception as e:
            _ERR["last"] = type(e).__name__
    return True


def status():
    return {"persistent": _ext(), "in_memory": len(_MEM), "last_seq": _LAST_SEQ[0], "last_error": _ERR["last"]}
