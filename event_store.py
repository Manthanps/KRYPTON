"""Persistent record of every classified action, for the control-room frontend.

One SQLite file shared by every process that classifies something -- the
FastAPI server (/api/analyze, /ws/terminal), the MCP server (agent calls)
and the CLI's execution gate -- so the dashboard sees all sources, and
/ws/events can stream new rows by polling rather than needing an
in-process pub/sub that the MCP subprocess could never reach.

Tables:
  events       one row per verdict; the full verdict JSON lives in `verdict`
  escalations  HIGH/CRITICAL actions awaiting an OTP-backed decision
  timeline     per-event history (received, classified, escalated, decided...)
  feedback     false-positive / allowlist / exemplar marks from reviewers
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import uuid

_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
DB_PATH = os.environ.get("KRYPTON_EVENTS_DB", os.path.join(_DATA_DIR, "events.db"))

ESCALATION_TTL_SECONDS = 10 * 60  # matches challenge_store.TTL_SECONDS
_DEDUPE_SECONDS = 2.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id            TEXT PRIMARY KEY,
    seq           INTEGER,
    created_at    REAL NOT NULL,
    input         TEXT NOT NULL,
    source        TEXT NOT NULL,
    agent         TEXT,
    tier          TEXT NOT NULL,
    fusion_score  REAL NOT NULL,
    status        TEXT NOT NULL,
    latency_ms    REAL,
    verdict       TEXT NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);
CREATE INDEX IF NOT EXISTS idx_events_updated ON events(updated_at);
CREATE TABLE IF NOT EXISTS escalations (
    id            TEXT PRIMARY KEY,
    event_id      TEXT NOT NULL,
    status        TEXT NOT NULL,           -- pending | approved | denied | expired
    created_at    REAL NOT NULL,
    expires_at    REAL NOT NULL,
    otp_verified  INTEGER NOT NULL DEFAULT 0,
    resolved_at   REAL,
    method        TEXT,
    actor         TEXT,
    reason        TEXT,
    updated_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS timeline (
    event_id   TEXT NOT NULL,
    at         REAL NOT NULL,
    stage      TEXT NOT NULL,
    actor      TEXT,
    detail     TEXT
);
CREATE INDEX IF NOT EXISTS idx_timeline_event ON timeline(event_id);
CREATE TABLE IF NOT EXISTS feedback (
    event_id   TEXT NOT NULL,
    type       TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


def _connect() -> sqlite3.Connection:
    # Tests get a throwaway store unless they chose one: the hot-reload
    # validator runs the suite against this checkout.
    path = DB_PATH
    if "pytest" in sys.modules and "KRYPTON_EVENTS_DB" not in os.environ:
        import tempfile
        path = os.path.join(tempfile.gettempdir(), f"krypton_test_events_{os.getpid()}.db")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    return conn


def _timeline(conn, event_id: str, stage: str, actor: str | None = None,
              detail: str | None = None, at: float | None = None) -> None:
    conn.execute(
        "INSERT INTO timeline(event_id, at, stage, actor, detail) VALUES (?,?,?,?,?)",
        (event_id, at or time.time(), stage, actor, detail),
    )


def record(verdict: dict) -> dict:
    """Store a verdict (see krypton_core.verdict.build_verdict) and, for
    HIGH/CRITICAL ones marked pending, open an escalation. Returns the
    stored verdict with its id. A repeat of the same input from the same
    source within a couple of seconds is folded into the earlier row -- the
    terminal path classifies once to report and again at the execution gate."""
    now = time.time()
    with _connect() as conn:
        dup = conn.execute(
            "SELECT id, verdict FROM events WHERE input=? AND source=? AND created_at>? "
            "ORDER BY created_at DESC LIMIT 1",
            (verdict["input"], verdict["source"], now - _DEDUPE_SECONDS),
        ).fetchone()
        if dup:
            return json.loads(dup["verdict"])

        event_id = verdict.get("id") or uuid.uuid4().hex[:12]
        verdict = {**verdict, "id": event_id}
        verdict.setdefault("createdAt", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)))
        seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM events").fetchone()[0]
        conn.execute(
            "INSERT INTO events(id, seq, created_at, input, source, agent, tier, fusion_score,"
            " status, latency_ms, verdict, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (event_id, seq, now, verdict["input"], verdict["source"], verdict.get("agent"),
             verdict["tier"], float(verdict.get("fusionScore") or 0.0), verdict["status"],
             sum((verdict.get("stageTimingsMs") or {}).values()) or None,
             json.dumps(verdict), now),
        )
        _timeline(conn, event_id, "received", verdict["source"], at=now)
        _timeline(conn, event_id, "classified", "engine", verdict["tier"], at=now)
        if verdict["status"] == "pending_escalation":
            esc_id = "esc_" + event_id
            conn.execute(
                "INSERT INTO escalations(id, event_id, status, created_at, expires_at, updated_at)"
                " VALUES (?,?,?,?,?,?)",
                (esc_id, event_id, "pending", now, now + ESCALATION_TTL_SECONDS, now),
            )
            _timeline(conn, event_id, "escalated", "engine", esc_id, at=now)
        elif verdict["status"] == "blocked":
            _timeline(conn, event_id, "blocked", "engine", at=now)
    try:
        from krypton_core import notify
        notify.maybe_notify(verdict)
    except Exception:
        pass
    return verdict


def _expire(conn) -> None:
    now = time.time()
    rows = conn.execute(
        "SELECT id, event_id FROM escalations WHERE status='pending' AND expires_at<?", (now,)
    ).fetchall()
    for r in rows:
        conn.execute(
            "UPDATE escalations SET status='expired', resolved_at=?, method='timeout',"
            " actor='system', reason='auto-denied after timeout', updated_at=? WHERE id=?",
            (now, now, r["id"]),
        )
        _set_event_status(conn, r["event_id"], "blocked", now)
        _timeline(conn, r["event_id"], "expired", "system", "auto-denied", at=now)


def _set_event_status(conn, event_id: str, status: str, now: float) -> None:
    row = conn.execute("SELECT verdict FROM events WHERE id=?", (event_id,)).fetchone()
    if not row:
        return
    v = json.loads(row["verdict"])
    v["status"] = status
    conn.execute("UPDATE events SET status=?, verdict=?, updated_at=? WHERE id=?",
                 (status, json.dumps(v), now, event_id))


def list_events(tier: str | None = None, source: str | None = None, q: str | None = None,
                page: int = 1, page_size: int = 50, since: float | None = None) -> dict:
    where, params = ["1=1"], []
    if tier:
        tiers = [t for t in tier.upper().split(",") if t]
        where.append(f"tier IN ({','.join('?' * len(tiers))})")
        params += tiers
    if source:
        sources = [s for s in source.lower().split(",") if s]
        where.append(f"source IN ({','.join('?' * len(sources))})")
        params += sources
    if q:
        where.append("(input LIKE ? OR id LIKE ? OR agent LIKE ?)")
        params += [f"%{q}%"] * 3
    if since:
        where.append("created_at >= ?")
        params.append(since)
    clause = " AND ".join(where)
    with _connect() as conn:
        _expire(conn)
        total = conn.execute(f"SELECT COUNT(*) FROM events WHERE {clause}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT verdict FROM events WHERE {clause} ORDER BY created_at DESC LIMIT ? OFFSET ?",
            params + [page_size, (page - 1) * page_size],
        ).fetchall()
    return {"items": [json.loads(r["verdict"]) for r in rows], "total": total,
            "page": page, "pageSize": page_size}


def get_event(event_id: str) -> dict | None:
    with _connect() as conn:
        _expire(conn)
        row = conn.execute("SELECT verdict FROM events WHERE id=?", (event_id,)).fetchone()
        if not row:
            return None
        v = json.loads(row["verdict"])
        v["timeline"] = [
            {"at": _iso(r["at"]), "stage": r["stage"], "actor": r["actor"], "detail": r["detail"]}
            for r in conn.execute(
                "SELECT * FROM timeline WHERE event_id=? ORDER BY at, rowid", (event_id,))
        ]
        v["feedback"] = [r["type"] for r in conn.execute(
            "SELECT type FROM feedback WHERE event_id=?", (event_id,))]
        esc = conn.execute("SELECT * FROM escalations WHERE event_id=?", (event_id,)).fetchone()
        v["escalation"] = _escalation_row(conn, esc) if esc else None
    return v


def changes_since(seq: int, updated_after: float) -> tuple[list[dict], list[dict], list[dict], int]:
    """(new events, updated events, new escalations, max seq) for /ws/events."""
    with _connect() as conn:
        _expire(conn)
        new = conn.execute(
            "SELECT seq, verdict FROM events WHERE seq>? ORDER BY seq LIMIT 200", (seq,)
        ).fetchall()
        updated = conn.execute(
            "SELECT verdict FROM events WHERE seq<=? AND updated_at>? AND updated_at>created_at",
            (seq, updated_after),
        ).fetchall()
        escs = conn.execute(
            "SELECT * FROM escalations WHERE created_at>? AND status='pending'", (updated_after,)
        ).fetchall()
        max_seq = max([seq] + [r["seq"] for r in new])
        return ([json.loads(r["verdict"]) for r in new],
                [json.loads(r["verdict"]) for r in updated],
                [_escalation_row(conn, e) for e in escs], max_seq)


def max_seq() -> int:
    with _connect() as conn:
        return conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]


def add_feedback(event_id: str, fb_type: str, actor: str = "reviewer") -> None:
    now = time.time()
    with _connect() as conn:
        conn.execute("INSERT INTO feedback(event_id, type, created_at) VALUES (?,?,?)",
                     (event_id, fb_type, now))
        _timeline(conn, event_id, f"feedback:{fb_type}", actor, at=now)


def feedback_count(fb_type: str, since: float) -> int:
    with _connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM feedback WHERE type=? AND created_at>=?",
                            (fb_type, since)).fetchone()[0]


# -- escalations -------------------------------------------------------------

def _iso(ts: float | None) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None


def _escalation_row(conn, r) -> dict:
    ev = conn.execute("SELECT verdict FROM events WHERE id=?", (r["event_id"],)).fetchone()
    v = json.loads(ev["verdict"]) if ev else {}
    return {
        "id": r["id"], "eventId": r["event_id"], "status": r["status"],
        "createdAt": _iso(r["created_at"]), "expiresAt": _iso(r["expires_at"]),
        "resolvedAt": _iso(r["resolved_at"]), "otpVerified": bool(r["otp_verified"]),
        "method": r["method"], "actor": r["actor"], "reason": r["reason"],
        "durationSec": round(r["resolved_at"] - r["created_at"], 1) if r["resolved_at"] else None,
        "input": v.get("input", ""), "tier": v.get("tier", "HIGH"), "source": v.get("source"),
        "agent": v.get("agent"), "explanation": (v.get("llm") or {}).get("explanation"),
    }


def list_escalations(status: str = "pending") -> list[dict]:
    with _connect() as conn:
        _expire(conn)
        if status == "pending":
            rows = conn.execute(
                "SELECT * FROM escalations WHERE status='pending' ORDER BY created_at").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM escalations WHERE status!='pending' ORDER BY resolved_at DESC"
                " LIMIT 200").fetchall()
        return [_escalation_row(conn, r) for r in rows]


def get_escalation(esc_id: str) -> dict | None:
    with _connect() as conn:
        _expire(conn)
        r = conn.execute("SELECT * FROM escalations WHERE id=?", (esc_id,)).fetchone()
        return _escalation_row(conn, r) if r else None


def mark_otp_verified(esc_id: str, method: str) -> None:
    now = time.time()
    with _connect() as conn:
        r = conn.execute("SELECT event_id FROM escalations WHERE id=?", (esc_id,)).fetchone()
        conn.execute("UPDATE escalations SET otp_verified=1, method=?, updated_at=? WHERE id=?",
                     (method, now, esc_id))
        if r:
            _timeline(conn, r["event_id"], "otp_verified", "owner", method, at=now)


def note_code_sent(esc_id: str, channels: str) -> None:
    with _connect() as conn:
        r = conn.execute("SELECT event_id FROM escalations WHERE id=?", (esc_id,)).fetchone()
        if r:
            _timeline(conn, r["event_id"], "code_sent", "system", channels)


def decide(esc_id: str, decision: str, reason: str | None, actor: str = "owner") -> dict:
    """Resolve a pending escalation. Approval requires a verified OTP; denial
    never does (refusing to run something must always be cheap)."""
    now = time.time()
    with _connect() as conn:
        _expire(conn)
        r = conn.execute("SELECT * FROM escalations WHERE id=?", (esc_id,)).fetchone()
        if not r:
            raise KeyError(esc_id)
        if r["status"] != "pending":
            raise ValueError(f"escalation is already {r['status']}")
        if decision == "approve" and not r["otp_verified"]:
            raise PermissionError("approval requires a verified one-time code")
        status = "approved" if decision == "approve" else "denied"
        conn.execute(
            "UPDATE escalations SET status=?, resolved_at=?, actor=?, reason=?, updated_at=?,"
            " method=COALESCE(method, ?) WHERE id=?",
            (status, now, actor, reason, now, "manual" if decision == "deny" else "otp", esc_id),
        )
        _set_event_status(conn, r["event_id"], "allowed" if status == "approved" else "blocked", now)
        _timeline(conn, r["event_id"], status, actor, reason, at=now)
        return _escalation_row(conn, conn.execute(
            "SELECT * FROM escalations WHERE id=?", (esc_id,)).fetchone())


# -- aggregates for the overview ---------------------------------------------

def overview(since: float, bucket_seconds: int) -> dict:
    with _connect() as conn:
        _expire(conn)
        rows = conn.execute(
            "SELECT created_at, tier, source, status, latency_ms, verdict FROM events"
            " WHERE created_at>=? ORDER BY created_at", (since,)).fetchall()
        pending = conn.execute(
            "SELECT COUNT(*) FROM escalations WHERE status='pending'").fetchone()[0]
        fp = conn.execute("SELECT COUNT(*) FROM feedback WHERE type='false_positive'"
                          " AND created_at>=?", (since,)).fetchone()[0]
    tiers = {t: 0 for t in ("SAFE", "MODERATE", "HIGH", "CRITICAL")}
    sources = {"terminal": 0, "mcp": 0, "voice": 0}
    series: dict[int, dict] = {}
    patterns: dict[str, dict] = {}
    order = ["SAFE", "MODERATE", "HIGH", "CRITICAL"]
    latencies = []
    blocked = 0
    for r in rows:
        tiers[r["tier"]] = tiers.get(r["tier"], 0) + 1
        sources[r["source"]] = sources.get(r["source"], 0) + 1
        if r["status"] == "blocked":
            blocked += 1
        if r["latency_ms"]:
            latencies.append(r["latency_ms"])
        b = int(r["created_at"] // bucket_seconds * bucket_seconds)
        bucket = series.setdefault(b, {t: 0 for t in order})
        bucket[r["tier"]] = bucket.get(r["tier"], 0) + 1
        for rule in (json.loads(r["verdict"]).get("static") or {}).get("rules", []):
            p = patterns.setdefault(rule["name"], {"name": rule["name"], "hits": 0, "maxTier": "SAFE"})
            p["hits"] += 1
            if order.index(r["tier"]) > order.index(p["maxTier"]):
                p["maxTier"] = r["tier"]
    return {
        "total": len(rows), "blocked": blocked, "pendingEscalations": pending,
        "avgLatencyMs": round(sum(latencies) / len(latencies), 1) if latencies else None,
        "falsePositiveOverrides": fp, "tiers": tiers, "sources": sources,
        "series": [{"t": _iso(k), **v} for k, v in sorted(series.items())],
        "topPatterns": sorted(patterns.values(), key=lambda p: -p["hits"])[:8],
    }


def agent_stats() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT agent, tier, input, created_at, id, status FROM events WHERE source='mcp'"
            " ORDER BY created_at DESC").fetchall()
    agents: dict[str, dict] = {}
    for r in rows:
        name = r["agent"] or "unknown-client"
        a = agents.setdefault(name, {"id": name, "name": name, "calls": 0, "lastSeen": _iso(r["created_at"]),
                                     "tiers": {"SAFE": 0, "MODERATE": 0, "HIGH": 0, "CRITICAL": 0},
                                     "recent": []})
        a["calls"] += 1
        a["tiers"][r["tier"]] += 1
        if len(a["recent"]) < 15:
            a["recent"].append({"eventId": r["id"], "input": r["input"], "tier": r["tier"],
                                "status": r["status"], "at": _iso(r["created_at"])})
    return list(agents.values())


def prune(retention_days: int) -> int:
    cutoff = time.time() - retention_days * 86400
    with _connect() as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM events WHERE created_at<?", (cutoff,))]
        for i in ids:
            conn.execute("DELETE FROM timeline WHERE event_id=?", (i,))
            conn.execute("DELETE FROM escalations WHERE event_id=?", (i,))
        conn.execute("DELETE FROM events WHERE created_at<?", (cutoff,))
    return len(ids)


def recent_inputs(limit: int = 100) -> list[dict]:
    with _connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, input, tier FROM events ORDER BY created_at DESC LIMIT ?", (limit,))]


# -- LedgerGuard reviewer actions -----------------------------------------------

def _ledger_table(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS ledger_reviews (transaction_id TEXT, action TEXT,"
                 " note TEXT, created_at REAL)")


def add_ledger_review(txn_id: str, action: str, note: str | None) -> dict:
    now = time.time()
    with _connect() as conn:
        _ledger_table(conn)
        conn.execute("INSERT INTO ledger_reviews VALUES (?,?,?,?)", (txn_id, action, note, now))
    return {"transactionId": txn_id, "action": action, "note": note, "at": _iso(now)}


def ledger_reviews(txn_id: str | None = None) -> dict[str, dict]:
    """Latest review per transaction."""
    with _connect() as conn:
        _ledger_table(conn)
        q = "SELECT * FROM ledger_reviews"
        rows = conn.execute(q + (" WHERE transaction_id=?" if txn_id else "") + " ORDER BY created_at",
                            (txn_id,) if txn_id else ()).fetchall()
    return {r["transaction_id"]: {"action": r["action"], "note": r["note"], "at": _iso(r["created_at"])}
            for r in rows}
