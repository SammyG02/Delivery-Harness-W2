"""Harness state in one sqlite file: orders, products, versions and delivery results."""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any

from harness.core import config
from harness.core.records import now_iso

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  order_id TEXT PRIMARY KEY, run_id TEXT, kind TEXT, product_id TEXT,
  state TEXT, stage TEXT, note TEXT, release TEXT, payload TEXT,
  created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS products (
  product_id TEXT PRIMARY KEY, client_name TEXT, run_id TEXT, repo TEXT,
  live_version TEXT, data TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS versions (
  product_id TEXT, version TEXT, port INTEGER, pid INTEGER, state TEXT,
  commit_sha TEXT, app_dir TEXT, created_at TEXT, PRIMARY KEY (product_id, version));
CREATE TABLE IF NOT EXISTS deliveries (
  dedupe_key TEXT PRIMARY KEY, product_id TEXT, request_id TEXT, result TEXT,
  version TEXT, created_at TEXT, finished_at TEXT);
"""


def db() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is None:
            _conn = sqlite3.connect(config.DATA / "harness.sqlite3", check_same_thread=False, isolation_level=None)
            _conn.row_factory = sqlite3.Row
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.executescript(SCHEMA)
        return _conn


def _row(r: sqlite3.Row | None) -> dict[str, Any] | None:
    if r is None:
        return None
    d = dict(r)
    for k in ("release", "payload", "data", "result"):
        if k in d and isinstance(d[k], str):
            d[k] = json.loads(d[k])
    return d


# ---- orders
def insert_order(order: dict[str, Any], product_id: str) -> bool:
    """Returns False when the order_id is already known (same order twice is one order)."""
    with _lock:
        try:
            db().execute(
                "INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (order.get("order_key") or order["order_id"], order.get("run_id"), order.get("kind"), product_id,
                 "queued", "queued", "",
                 None, json.dumps(order), now_iso(), now_iso()))
            return True
        except sqlite3.IntegrityError:
            return False


def get_order(order_id: str) -> dict[str, Any] | None:
    with _lock:
        return _row(db().execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone())


def find_order(order_id: str) -> dict[str, Any] | None:
    """By Sim Hours' order id alone (order_status has no run id): the newest run's order with that id. Orders are
    stored under "<run_id>/<order_id>", because Sim Hours reuses order ids across runs (16 Dec: a second
    factory-contract-check run sent "check-order-1" again)."""
    with _lock:
        row = db().execute("SELECT * FROM orders WHERE order_id=? OR substr(order_id, -length(?) - 1) = '/' || ? "
                           "ORDER BY created_at DESC LIMIT 1", (order_id, order_id, order_id)).fetchone()
    return _row(row)


def update_order(order_id: str, **fields: Any) -> None:
    if "release" in fields:
        fields["release"] = json.dumps(fields["release"])
    fields["updated_at"] = now_iso()
    cols = ", ".join(f"{k}=?" for k in fields)
    with _lock:
        db().execute(f"UPDATE orders SET {cols} WHERE order_id=?", (*fields.values(), order_id))


def orders_in_states(states: tuple[str, ...]) -> list[dict[str, Any]]:
    q = f"SELECT * FROM orders WHERE state IN ({','.join('?' * len(states))}) ORDER BY created_at"
    with _lock:
        return [_row(r) for r in db().execute(q, states).fetchall()]  # type: ignore[misc]


# ---- products
def upsert_product(product_id: str, client_name: str, run_id: str, repo: str, data: dict[str, Any]) -> None:
    with _lock:
        db().execute(
            "INSERT INTO products VALUES (?,?,?,?,?,?,?) ON CONFLICT(product_id) DO UPDATE SET data=excluded.data",
            (product_id, client_name, run_id, repo, None, json.dumps(data), now_iso()))


def get_product(product_id: str) -> dict[str, Any] | None:
    with _lock:
        return _row(db().execute("SELECT * FROM products WHERE product_id=?", (product_id,)).fetchone())


def update_product_data(product_id: str, **data: Any) -> None:
    with _lock:
        p = get_product(product_id)
        if p is None:
            return
        merged = {**(p["data"] or {}), **data}
        db().execute("UPDATE products SET data=? WHERE product_id=?", (json.dumps(merged), product_id))


def set_live(product_id: str, version: str) -> None:
    with _lock:
        db().execute("UPDATE products SET live_version=? WHERE product_id=?", (version, product_id))


def all_products() -> list[dict[str, Any]]:
    with _lock:
        return [_row(r) for r in db().execute("SELECT * FROM products").fetchall()]  # type: ignore[misc]


# ---- versions
def put_version(product_id: str, version: str, **fields: Any) -> None:
    with _lock:
        db().execute("INSERT OR IGNORE INTO versions (product_id, version, created_at) VALUES (?,?,?)",
                     (product_id, version, now_iso()))
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            db().execute(f"UPDATE versions SET {cols} WHERE product_id=? AND version=?",
                         (*fields.values(), product_id, version))


def get_version(product_id: str, version: str) -> dict[str, Any] | None:
    with _lock:
        return _row(db().execute("SELECT * FROM versions WHERE product_id=? AND version=?",
                                 (product_id, version)).fetchone())


def versions_of(product_id: str) -> list[dict[str, Any]]:
    with _lock:
        return [_row(r) for r in db().execute(  # type: ignore[misc]
            "SELECT * FROM versions WHERE product_id=? ORDER BY created_at", (product_id,)).fetchall()]


# ---- deliveries (first result wins)
def get_delivery(key: str) -> dict[str, Any] | None:
    with _lock:
        return _row(db().execute("SELECT * FROM deliveries WHERE dedupe_key=?", (key,)).fetchone())


def put_delivery(key: str, product_id: str, request_id: str, result: dict[str, Any], version: str | None) -> bool:
    """Store the first result for a key. Returns False if one was already stored."""
    with _lock:
        try:
            db().execute("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?)",
                         (key, product_id, request_id, json.dumps(result), version, now_iso(), now_iso()))
            return True
        except sqlite3.IntegrityError:
            return False
