"""SQLite storage. Each visitor gets a private copy of the seeded database (a "workspace"),
so reviewers cannot disturb each other's demo."""
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path

from . import seed
from .config import DATA_DIR

MAX_WORKSPACES = 300

SCHEMA = """
CREATE TABLE accounts(id TEXT PRIMARY KEY, name TEXT, tier TEXT, region TEXT, fraud_flag INTEGER);
CREATE TABLE orders(id TEXT PRIMARY KEY, account_id TEXT REFERENCES accounts(id), item TEXT, amount_paise INTEGER,
  placed_on TEXT, status TEXT, delivered_on TEXT, final_sale INTEGER, customer_notes TEXT);
CREATE TABLE shipments(order_id TEXT PRIMARY KEY REFERENCES orders(id), tracking TEXT, status TEXT);
CREATE TABLE refunds(id INTEGER PRIMARY KEY, order_id TEXT REFERENCES orders(id), amount_paise INTEGER,
  status TEXT CHECK(status IN ('processing','succeeded','failed','unknown')),
  idempotency_key TEXT NOT NULL UNIQUE, shipment_before TEXT, created_on TEXT);
-- The database itself refuses a second live refund on an order.
CREATE UNIQUE INDEX one_live_refund_per_order ON refunds(order_id) WHERE status != 'failed';
CREATE TABLE approvals(id TEXT PRIMARY KEY, order_id TEXT, reason TEXT, customer_quote TEXT, amount_paise INTEGER,
  status TEXT CHECK(status IN ('pending','executing','done','rejected','withdrawn')), decision TEXT, outcome TEXT);
CREATE TABLE escalations(id INTEGER PRIMARY KEY, order_id TEXT, kind TEXT, summary TEXT, status TEXT DEFAULT 'open');
CREATE TABLE messages(id INTEGER PRIMARY KEY, payload TEXT);
CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT);
-- Stands in for the payment provider's own records.
CREATE TABLE gateway_ledger(idempotency_key TEXT PRIMARY KEY, order_id TEXT, amount_paise INTEGER, status TEXT);
"""


def _path(workspace: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", workspace):
        raise KeyError("bad workspace id")
    return DATA_DIR / f"{workspace}.db"


def connect(workspace: str) -> sqlite3.Connection:
    path = _path(workspace)
    if not path.exists():
        raise KeyError("unknown workspace")
    return _open(path)


def _open(path: Path) -> sqlite3.Connection:
    # isolation_level=None: every statement commits at once unless we BEGIN explicitly.
    con = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def create_workspace() -> str:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _drop_oldest()
    workspace = uuid.uuid4().hex
    temp = DATA_DIR / f"{workspace}.tmp"
    con = _open(temp)
    con.executescript(SCHEMA)
    con.execute("BEGIN")
    con.executemany("INSERT INTO accounts VALUES(?,?,?,?,?)", seed.ACCOUNTS)
    for n, (oid, acc, item, rs, placed, status, delivered, final, notes) in enumerate(seed.ORDERS):
        con.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?)",
                    (oid, acc, item, rs * 100, placed, status, delivered, final, notes))
        ship = {"processing": "label_created", "in_transit": "in_transit"}.get(status, "delivered")
        con.execute("INSERT INTO shipments VALUES(?,?,?)", (oid, f"TRK{880100 + n * 37}", ship))
    for oid, rs, on in seed.PAST_REFUNDS:
        key = f"refund:{oid}:1"
        con.execute("INSERT INTO refunds(order_id,amount_paise,status,idempotency_key,created_on) VALUES(?,?,?,?,?)",
                    (oid, rs * 100, "succeeded", key, on))
        con.execute("INSERT INTO gateway_ledger VALUES(?,?,?,'succeeded')", (key, oid, rs * 100))
    con.execute("COMMIT")
    con.close()
    temp.rename(_path(workspace))
    return workspace


def _drop_oldest() -> None:
    files = sorted(DATA_DIR.glob("*.db"), key=lambda p: p.stat().st_mtime)
    for path in files[: max(0, len(files) - MAX_WORKSPACES + 1)]:
        if time.time() - path.stat().st_mtime > 3600:  # never remove one in active use
            path.unlink(missing_ok=True)


def get_setting(con, key: str, default=None):
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_setting(con, key: str, value) -> None:
    con.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)))


def escalate(con, kind: str, summary: str, order_id: str | None = None) -> str:
    """Tell a human. Repeats of the same open case return the existing one."""
    row = con.execute("SELECT id FROM escalations WHERE status='open' AND kind=? AND order_id IS ? AND summary=?",
                      (kind, order_id, summary)).fetchone()
    new_id = row["id"] if row else con.execute(
        "INSERT INTO escalations(order_id,kind,summary) VALUES(?,?,?)", (order_id, kind, summary)).lastrowid
    return f"ESC-{new_id:04d}"
