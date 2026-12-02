"""Pure logic for Telegram Stars invoices: token creation, media lookup, delivery
planning, and the SQL that records a paid purchase.

Kept free of PTB imports so it is unit-testable without a Telegram bot.
Storage lives in the SAME sqlite file the fanmemory plugin uses
(``plugin_db("fanmemory")``), so a Stars payment and a logged purchase are one
source of truth. No cross-plugin import — both plugins just name the same DB.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from typing import Any, Dict, Optional

# Tables this plugin owns inside the shared fanmemory db file.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS media (
    media_id   TEXT PRIMARY KEY,
    path       TEXT NOT NULL,
    kind       TEXT,                 -- photo | video | animation | document
    caption    TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS stars_invoice (
    token      TEXT PRIMARY KEY,
    sub_id     TEXT NOT NULL,
    media_id   TEXT NOT NULL,
    stars      INTEGER NOT NULL,
    title      TEXT,
    description TEXT,
    status     TEXT NOT NULL DEFAULT 'pending',   -- pending | paid
    charge_id  TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    paid_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_invoice_sub ON stars_invoice(sub_id, status);
"""

_KIND_BY_EXT = {
    ".jpg": "photo", ".jpeg": "photo", ".png": "photo", ".webp": "photo",
    ".mp4": "video", ".mov": "video", ".m4v": "video",
    ".gif": "animation",
}


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def kind_for(path: str, explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    return _KIND_BY_EXT.get(os.path.splitext(path)[1].lower(), "document")


def new_token() -> str:
    """Short opaque payload — Telegram caps invoice payload at 128 bytes."""
    return uuid.uuid4().hex[:24]


def register_media(conn: sqlite3.Connection, media_id: str, path: str,
                   kind: Optional[str] = None, caption: Optional[str] = None) -> Dict[str, Any]:
    conn.execute(
        "INSERT INTO media(media_id, path, kind, caption) VALUES (?,?,?,?) "
        "ON CONFLICT(media_id) DO UPDATE SET path=excluded.path, kind=excluded.kind, "
        "caption=excluded.caption",
        (media_id, path, kind_for(path, kind), caption),
    )
    conn.commit()
    return get_media(conn, media_id)


def get_media(conn: sqlite3.Connection, media_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM media WHERE media_id=?", (media_id,)).fetchone()
    return dict(row) if row else None


def create_invoice(conn: sqlite3.Connection, sub_id: str, media_id: str, stars: int,
                   title: Optional[str] = None, description: Optional[str] = None) -> Dict[str, Any]:
    if stars <= 0:
        raise ValueError("stars must be a positive integer")
    token = new_token()
    conn.execute(
        "INSERT INTO stars_invoice(token, sub_id, media_id, stars, title, description) "
        "VALUES (?,?,?,?,?,?)",
        (token, sub_id, media_id, stars, title, description),
    )
    conn.commit()
    return {"token": token, "sub_id": sub_id, "media_id": media_id, "stars": stars,
            "title": title, "description": description, "status": "pending"}


def get_invoice(conn: sqlite3.Connection, token: str) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM stars_invoice WHERE token=?", (token,)).fetchone()
    return dict(row) if row else None


def drop_invoice(conn: sqlite3.Connection, token: str) -> bool:
    """Remove a pending invoice whose send failed, so no dangling offer remains."""
    cur = conn.execute("DELETE FROM stars_invoice WHERE token=? AND status='pending'", (token,))
    conn.commit()
    return cur.rowcount > 0


def mark_paid(conn: sqlite3.Connection, token: str, charge_id: str) -> Optional[Dict[str, Any]]:
    """Idempotent: a repeated successful_payment for the same token is a no-op."""
    inv = get_invoice(conn, token)
    if not inv:
        return None
    if inv["status"] == "paid":
        return {**inv, "already_paid": True}
    conn.execute(
        "UPDATE stars_invoice SET status='paid', charge_id=?, paid_at=datetime('now') "
        "WHERE token=?",
        (charge_id, token),
    )
    conn.commit()
    return {**get_invoice(conn, token), "already_paid": False}


def record_purchase(conn: sqlite3.Connection, sub_id: str, item_id: str,
                    amount: float, kind: str = "unlock") -> Dict[str, Any]:
    """Write the money event into fanmemory's purchase table (same file)."""
    cur = conn.execute(
        "INSERT INTO purchase(sub_id, item_id, amount, kind) VALUES (?,?,?,?)",
        (sub_id, item_id, amount, kind),
    )
    conn.commit()
    return {"id": cur.lastrowid, "sub_id": sub_id, "item_id": item_id,
            "amount": amount, "kind": kind}


def paid_media(conn: sqlite3.Connection, token: str) -> Optional[Dict[str, Any]]:
    """Resolve a paid invoice to the media row to deliver."""
    inv = get_invoice(conn, token)
    if not inv or inv["status"] != "paid":
        return None
    media = get_media(conn, inv["media_id"])
    return {"invoice": inv, "media": media}
