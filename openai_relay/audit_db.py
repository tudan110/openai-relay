"""Compressed, three-month request/response audit storage."""

import gzip
import calendar
import hashlib
import json
import os
import sqlite3
import shutil
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("RELAY_AUDIT_DB", os.path.join(_ROOT, "relay-audit.db"))
_init_lock = threading.Lock()
_cleanup_started = False


def _secure_files():
    for path in (DB_PATH, DB_PATH + "-wal", DB_PATH + "-shm"):
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    _secure_files()
    return conn


def init_db():
    with _init_lock:
        conn = connect()
        try:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conn.execute("""CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                username TEXT NOT NULL,
                model TEXT,
                path TEXT NOT NULL,
                stream INTEGER NOT NULL,
                status INTEGER NOT NULL,
                response_complete INTEGER NOT NULL DEFAULT 1,
                request_gzip BLOB NOT NULL,
                response_gzip BLOB NOT NULL
            )""")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(audit)")}
            if "response_complete" not in columns:
                conn.execute("ALTER TABLE audit ADD COLUMN response_complete INTEGER NOT NULL DEFAULT 1")
            for name, declaration in (
                ("session_key", "TEXT"),
                ("session_source", "TEXT"),
                ("response_id_hash", "TEXT"),
                ("context_hash", "TEXT"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE audit ADD COLUMN {name} {declaration}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_user_ts ON audit(username, ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_user_session_ts ON audit(username,session_key,ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_user_response_id ON audit(username,response_id_hash)")
            conn.commit()
            _secure_files()
        finally:
            conn.close()
    purge_expired()


def backfill_sessions(batch_size=100):
    """Populate session metadata for retained legacy rows in bounded batches."""
    conn = connect()
    updated = 0
    try:
        while True:
            rows = conn.execute(
                "SELECT id,ts,username,request_gzip,response_gzip FROM audit "
                "WHERE session_key IS NULL ORDER BY ts,id LIMIT ?", (max(1, int(batch_size)),)
            ).fetchall()
            if not rows:
                break
            for row in rows:
                try:
                    request_raw = gzip.decompress(row["request_gzip"])
                    response_raw = gzip.decompress(row["response_gzip"])
                    payload = _json_payload(request_raw)
                    key, source, response_hash, context_hash = _assign_session(
                        conn, row["username"], row["ts"], payload, response_raw, row["id"]
                    )
                    conn.execute(
                        "UPDATE audit SET session_key=?,session_source=?,response_id_hash=?,context_hash=? WHERE id=?",
                        (key, source, response_hash, context_hash, row["id"]),
                    )
                    updated += 1
                except (OSError, ValueError, TypeError, RecursionError):
                    key = _hash_text(f"{row['username']}\0record\0{row['id']}")
                    conn.execute("UPDATE audit SET session_key=?,session_source='new' WHERE id=?",
                                 (key, row["id"]))
                    updated += 1
            conn.commit()
        return updated
    finally:
        conn.close()


def purge_expired():
    now = datetime.now(timezone.utc)
    month = now.month - 3
    year = now.year
    while month <= 0:
        month += 12
        year -= 1
    day = min(now.day, calendar.monthrange(year, month)[1])
    cutoff_dt = now.replace(year=year, month=month, day=day)
    cutoff = int(cutoff_dt.timestamp() * 1000)
    conn = connect()
    try:
        conn.execute("DELETE FROM audit WHERE ts < ?", (cutoff,))
        conn.execute("PRAGMA incremental_vacuum")
        conn.commit()
    finally:
        conn.close()


def _cleanup_loop():
    while True:
        time.sleep(6 * 60 * 60)
        try:
            purge_expired()
        except Exception as exc:
            print(f"[audit] retention cleanup failed: {exc}", flush=True)


def start_cleanup():
    global _cleanup_started
    if _cleanup_started:
        return
    _cleanup_started = True
    threading.Thread(target=_cleanup_loop, daemon=True, name="audit-retention").start()


def _compressed_payload(source):
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b") as target:
        with gzip.GzipFile(fileobj=target, mode="wb", mtime=0) as gz:
            if hasattr(source, "read"):
                source.seek(0)
                shutil.copyfileobj(source, gz, length=1024 * 1024)
            else:
                gz.write(source or b"")
        target.seek(0)
        return target.read()


def _source_prefix(source, limit=4 * 1024 * 1024):
    if hasattr(source, "read"):
        source.seek(0)
        data = source.read(limit)
        source.seek(0)
        return data
    return (source or b"")[:limit]


def _json_payload(raw):
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, AttributeError, RecursionError):
        return None


def _find_values(value, names, found=None):
    found = found if found is not None else {}
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() in names and isinstance(item, str) and 0 < len(item) <= 512:
                found.setdefault(key.lower(), item)
            _find_values(item, names, found)
    elif isinstance(value, list):
        for item in value:
            _find_values(item, names, found)
    return found


def _explicit_identity(payload):
    found = _find_values(payload, {"conversation_id", "thread_id", "session_id"})
    for key in ("conversation_id", "thread_id", "session_id"):
        if found.get(key):
            return key, found[key]
    return None


def _hash_text(value):
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()


def _message_windows(payload, width=4):
    if not isinstance(payload, dict):
        return set(), None
    messages = payload.get("input", payload.get("messages", []))
    if isinstance(messages, dict):
        messages = [messages]
    if not isinstance(messages, list):
        return set(), None
    normalized = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
            continue
        stable = {k: v for k, v in message.items() if k not in ("id", "metadata", "timestamp")}
        normalized.append(json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    if len(normalized) < width or not any(
            isinstance(m, dict) and m.get("role") == "assistant" for m in messages):
        return set(), None
    signatures = {
        _hash_text("\n".join(normalized[i:i + width]))
        for i in range(len(normalized) - width + 1)
    }
    return signatures, _hash_text("\n".join(normalized[-width:]))


def _response_id_hash(raw):
    payload = _json_payload(raw)
    candidates = []
    if isinstance(payload, dict):
        if isinstance(payload.get("id"), str):
            candidates.append(payload["id"])
        response = payload.get("response")
        if isinstance(response, dict) and isinstance(response.get("id"), str):
            candidates.append(response["id"])
    if not candidates:
        for line in raw.decode("utf-8", "replace").splitlines():
            if not line.startswith("data:"):
                continue
            event = _json_payload(line[5:].strip().encode())
            if isinstance(event, dict):
                response = event.get("response")
                if isinstance(response, dict) and isinstance(response.get("id"), str):
                    candidates.append(response["id"])
                elif isinstance(event.get("id"), str):
                    candidates.append(event["id"])
    return _hash_text(candidates[-1]) if candidates else None


def _assign_session(conn, username, ts, request_payload, response_raw, row_id=None):
    identity = _explicit_identity(request_payload)
    if identity:
        source, identifier = identity
        session_key = _hash_text(f"{username}\0{source}\0{identifier}")
        session_source = source
    else:
        previous = _find_values(request_payload, {"previous_response_id"}).get("previous_response_id")
        linked = None
        if previous:
            linked = conn.execute(
                "SELECT session_key FROM audit WHERE username=? AND response_id_hash=? "
                "AND session_key IS NOT NULL ORDER BY ts DESC,id DESC LIMIT 1",
                (username, _hash_text(previous)),
            ).fetchone()
        windows, context_hash = _message_windows(request_payload)
        if not linked and windows:
            for item in conn.execute(
                    "SELECT context_hash,session_key FROM audit WHERE username=? AND context_hash IS NOT NULL "
                    "AND session_key IS NOT NULL ORDER BY ts DESC,id DESC LIMIT 500", (username,)):
                if item["context_hash"] in windows:
                    linked = item
                    break
        if linked:
            session_key = linked["session_key"]
            session_source = "previous_response_id" if previous else "history_overlap"
        else:
            last = conn.execute(
                "SELECT ts,session_key FROM audit WHERE username=? AND session_key IS NOT NULL "
                "ORDER BY ts DESC,id DESC LIMIT 1", (username,),
            ).fetchone()
            if last and 0 <= int(ts) - int(last["ts"]) <= 24 * 60 * 60 * 1000:
                session_key = last["session_key"]
                session_source = "idle_24h"
            else:
                seed = f"{username}\0record\0{row_id or uuid.uuid4().hex}"
                session_key = _hash_text(seed)
                session_source = "new"
    _, context_hash = _message_windows(request_payload)
    return session_key, session_source, _response_id_hash(response_raw), context_hash


def record(username, model, path, stream, status, request_body, response_body,
           response_complete=True):
    conn = connect()
    try:
        request_raw = _source_prefix(request_body)
        response_raw = _source_prefix(response_body)
        request_payload = _json_payload(request_raw)
        ts = int(time.time() * 1000)
        session_key, session_source, response_id_hash, context_hash = _assign_session(
            conn, username, ts, request_payload, response_raw,
        )
        conn.execute(
            "INSERT INTO audit(ts,username,model,path,stream,status,response_complete,request_gzip,response_gzip,"
            "session_key,session_source,response_id_hash,context_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, username, model, path, int(bool(stream)), int(status),
             int(bool(response_complete)),
             _compressed_payload(request_body or b""), _compressed_payload(response_body or b""),
             session_key, session_source, response_id_hash, context_hash),
        )
        conn.commit()
        _secure_files()
    finally:
        conn.close()


def list_records(username="", page=1, page_size=50):
    page = max(int(page), 1)
    page_size = min(max(int(page_size), 1), 100)
    conn = connect()
    try:
        where = " WHERE username=?" if username else ""
        params = (username,) if username else ()
        total = conn.execute("SELECT COUNT(*) FROM audit" + where, params).fetchone()[0]
        rows = conn.execute(
            "SELECT id,ts,username,model,path,stream,status,response_complete,request_gzip FROM audit" + where +
            " ORDER BY ts DESC LIMIT ? OFFSET ?", params + (page_size, (page - 1) * page_size)
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                import json
                payload = json.loads(gzip.decompress(item.pop("request_gzip")).decode("utf-8", "replace"))
                inputs = payload.get("messages", payload.get("input", [])) if isinstance(payload, dict) else []
                if isinstance(inputs, dict):
                    inputs = [inputs]
                texts = []
                for message in inputs if isinstance(inputs, list) else []:
                    if isinstance(message, dict) and message.get("role", "user") == "user":
                        content = message.get("content", message.get("text", ""))
                        if isinstance(content, str):
                            texts.append(content)
                        elif isinstance(content, list):
                            texts.extend(part.get("text", "") for part in content if isinstance(part, dict))
                item["preview"] = " ".join(" ".join(texts).split())[:180]
            except Exception:
                item["preview"] = ""
            result.append(item)
        return total, result
    finally:
        conn.close()


def _session_preview(blob):
    try:
        import json
        payload = json.loads(gzip.decompress(blob).decode("utf-8", "replace"))
        inputs = payload.get("messages", payload.get("input", [])) if isinstance(payload, dict) else []
        if isinstance(inputs, str):
            return " ".join(inputs.split())[:180]
        if isinstance(inputs, dict):
            inputs = [inputs]
        texts = []
        for message in inputs if isinstance(inputs, list) else []:
            if isinstance(message, dict) and message.get("role", "user") == "user":
                content = message.get("content", message.get("text", ""))
                if isinstance(content, str):
                    texts.append(content)
                elif isinstance(content, list):
                    texts.extend(part.get("text", "") for part in content if isinstance(part, dict))
        return " ".join(" ".join(texts).split())[:180]
    except Exception:
        return ""


def list_audit_users():
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT username,COUNT(DISTINCT session_key) AS session_count,COUNT(*) AS request_count,"
            "MAX(ts) AS last_ts FROM audit WHERE session_key IS NOT NULL GROUP BY username ORDER BY last_ts DESC"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def list_user_sessions(username, page=1, page_size=50):
    page = max(int(page), 1)
    page_size = min(max(int(page_size), 1), 100)
    where = "WHERE username=?"
    conn = connect()
    try:
        total = conn.execute("SELECT COUNT(DISTINCT session_key) FROM audit WHERE username=?", (username,)).fetchone()[0]
        rows = conn.execute(
            "SELECT a.id,a.ts,a.username,a.model,a.path,a.stream,a.status,a.response_complete,"
            "s.request_count,s.start_ts,s.end_ts,a.request_gzip,a.session_key FROM audit a JOIN ("
            "SELECT session_key,COUNT(*) AS request_count,MIN(ts) AS start_ts,MAX(ts) AS end_ts,"
            "MAX(id) AS latest_id FROM audit WHERE username=? GROUP BY session_key"
            ") s ON a.id=s.latest_id ORDER BY s.end_ts DESC LIMIT ? OFFSET ?",
            (username, page_size, (page - 1) * page_size),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["preview"] = _session_preview(item.pop("request_gzip"))
            result.append(item)
        return total, result
    finally:
        conn.close()


def get_record(record_id):
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM audit WHERE id=?", (int(record_id),)).fetchone()
        if not row:
            return None
        item = dict(row)
        item["request_body"] = gzip.decompress(item.pop("request_gzip"))
        item["response_body"] = gzip.decompress(item.pop("response_gzip"))
        return item
    finally:
        conn.close()


def get_session(username, session_key, end_ts=None):
    conn = connect()
    try:
        if end_ts is None:
            rows = conn.execute(
                "SELECT * FROM audit WHERE username=? AND session_key=? ORDER BY ts ASC,id ASC",
                (username, str(session_key)),
            ).fetchall()
        else:  # compatibility with old time-range links
            rows = conn.execute(
                "SELECT * FROM audit WHERE username=? AND ts>=? AND ts<=? ORDER BY ts ASC,id ASC",
                (username, int(session_key), int(end_ts)),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["request_body"] = gzip.decompress(item.pop("request_gzip"))
            item["response_body"] = gzip.decompress(item.pop("response_gzip"))
            result.append(item)
        return result
    finally:
        conn.close()
