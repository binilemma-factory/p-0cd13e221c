"""Small SQLite store: orders, deliveries (for exactly-once answers) and an event log."""
import json, sqlite3, threading, time
from pathlib import Path

DATA = Path(__import__("os").environ.get("HARNESS_DATA") or Path(__file__).resolve().parent.parent / "data")
DATA.mkdir(exist_ok=True)
_DB = DATA / "harness.db"
_lock = threading.Lock()


def _conn():
    c = sqlite3.connect(_DB, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    return c


with _lock, _conn() as c:
    c.execute("CREATE TABLE IF NOT EXISTS orders (order_id TEXT PRIMARY KEY, body TEXT, state TEXT, stage TEXT, note TEXT, release TEXT, product_id TEXT, created REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS deliveries (request_id TEXT PRIMARY KEY, product_id TEXT, kind TEXT, payload TEXT, result TEXT, served_by TEXT, at REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, kind TEXT, body TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS webhook_replies (webhook_id TEXT PRIMARY KEY, status INTEGER, headers TEXT, body BLOB, at REAL)")


def log_event(kind: str, body) -> None:
    with _lock, _conn() as c:
        c.execute("INSERT INTO events (at, kind, body) VALUES (?,?,?)", (time.time(), kind, json.dumps(body, default=str)))


def get_order(order_id: str):
    with _lock, _conn() as c:
        r = c.execute("SELECT body, state, stage, note, release, product_id FROM orders WHERE order_id=?", (order_id,)).fetchone()
    if not r:
        return None
    return {"body": json.loads(r[0]), "state": r[1], "stage": r[2], "note": r[3], "release": json.loads(r[4]) if r[4] else None, "product_id": r[5]}


def put_order(order_id: str, body: dict, product_id: str) -> bool:
    """Returns False if the order already existed (same order_id twice is one order)."""
    with _lock, _conn() as c:
        if c.execute("SELECT 1 FROM orders WHERE order_id=?", (order_id,)).fetchone():
            return False
        c.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?)", (order_id, json.dumps(body), "queued", "received", "", None, product_id, time.time()))
        return True


def set_order(order_id: str, state: str, stage: str, note: str = "", release: dict | None = None) -> None:
    with _lock, _conn() as c:
        if release is None:
            c.execute("UPDATE orders SET state=?, stage=?, note=? WHERE order_id=?", (state, stage, note, order_id))
        else:
            c.execute("UPDATE orders SET state=?, stage=?, note=?, release=? WHERE order_id=?", (state, stage, note, json.dumps(release), order_id))


def get_delivery(request_id: str):
    with _lock, _conn() as c:
        r = c.execute("SELECT result FROM deliveries WHERE request_id=?", (request_id,)).fetchone()
    return json.loads(r[0]) if r else None


def put_delivery(request_id: str, product_id: str, kind: str, payload, result: dict) -> dict:
    """Store the first result for a request_id; if one exists already, return that one instead."""
    with _lock, _conn() as c:
        r = c.execute("SELECT result FROM deliveries WHERE request_id=?", (request_id,)).fetchone()
        if r:
            return json.loads(r[0])
        c.execute("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?)", (request_id, product_id, kind, json.dumps(payload, default=str), json.dumps(result), result.get("served_by_version"), time.time()))
        return result


def update_delivery(request_id: str, result: dict) -> None:
    """Replace a stored "deferred" answer with the final one, once the work has finished."""
    with _lock, _conn() as c:
        c.execute("UPDATE deliveries SET result=?, served_by=? WHERE request_id=? AND result LIKE '%\"deferred\"%'",
                  (json.dumps(result), result.get("served_by_version"), request_id))


def get_webhook_reply(webhook_id: str):
    with _lock, _conn() as c:
        r = c.execute("SELECT status, headers, body FROM webhook_replies WHERE webhook_id=?", (webhook_id,)).fetchone()
    return (r[0], json.loads(r[1]), r[2]) if r else None


def put_webhook_reply(webhook_id: str, status: int, headers: list, body: bytes) -> None:
    with _lock, _conn() as c:
        c.execute("INSERT OR IGNORE INTO webhook_replies VALUES (?,?,?,?,?)", (webhook_id, status, json.dumps(headers), body, time.time()))


def order_ids_for(product_id: str) -> list[str]:
    """Every order of a product, oldest first (a change order reuses its product's discovery answers)."""
    with _lock, _conn() as c:
        return [r[0] for r in c.execute("SELECT order_id FROM orders WHERE product_id=? ORDER BY created", (product_id,))]
