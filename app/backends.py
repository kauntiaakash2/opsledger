"""Simulated backends (orders, carrier, payment provider), the faults Chaos Mode adds, and the retry helper.

Faults depend only on the order ID and attempt number, so every demo and eval run behaves the same.
"""
import random
import time

from . import config
from .seed import CHAOS_503_ORDER, CHAOS_TIMEOUT_ORDER


class BackendError(Exception):
    """A failure worth retrying."""


class Unavailable(BackendError):
    """HTTP 503."""


class Timeout(BackendError):
    """No reply. The request may or may not have been processed."""


class Exhausted(Exception):
    def __init__(self, attempts: int, last: BackendError):
        super().__init__(f"{last} (after {attempts} attempts)")
        self.attempts = attempts


def with_retry(call):
    """Run call(attempt) with limited retries and exponential backoff. Returns (result, attempts)."""
    for attempt in range(1, config.BACKEND_ATTEMPTS + 1):
        try:
            return call(attempt), attempt
        except BackendError as error:
            if attempt == config.BACKEND_ATTEMPTS:
                raise Exhausted(attempt, error) from error
            delay = config.BACKOFF_SECONDS * 2 ** (attempt - 1)
            time.sleep(delay + random.uniform(0, delay / 4))


def _maybe_503(order_id: str, chaos: bool, attempt: int) -> None:
    if chaos and order_id == CHAOS_503_ORDER and attempt < 3:
        raise Unavailable("503 Service Unavailable")


def fetch_order(con, order_id: str, chaos: bool, attempt: int):
    _maybe_503(order_id, chaos, attempt)
    return con.execute(
        """SELECT o.*, a.name AS account_name, a.tier, a.region, a.fraud_flag, s.status AS shipment_status, s.tracking
           FROM orders o JOIN accounts a ON a.id=o.account_id JOIN shipments s ON s.order_id=o.id
           WHERE o.id=?""", (order_id,)).fetchone()


def set_shipment(con, order_id: str, status: str) -> None:
    con.execute("UPDATE shipments SET status=? WHERE order_id=?", (status, order_id))


def gateway_refund(con, key: str, order_id: str, amount_paise: int, chaos: bool, attempt: int) -> None:
    """Payment provider. The same key never pays twice, and a voided key never pays at all."""
    _maybe_503(order_id, chaos, attempt)
    if chaos and order_id == CHAOS_TIMEOUT_ORDER:
        raise Timeout("payment provider timed out")
    con.execute("INSERT OR IGNORE INTO gateway_ledger VALUES(?,?,?,'succeeded')", (key, order_id, amount_paise))
    row = con.execute("SELECT status FROM gateway_ledger WHERE idempotency_key=?", (key,)).fetchone()
    if row["status"] != "succeeded":
        raise BackendError("this refund key was voided")


def gateway_void(con, key: str, order_id: str) -> str:
    """Close a key after a timeout. Returns 'succeeded' if the money had already moved, else 'voided'.
    A voided key also blocks the original request if it arrives late."""
    con.execute("INSERT OR IGNORE INTO gateway_ledger VALUES(?,?,0,'voided')", (key, order_id))
    return con.execute("SELECT status FROM gateway_ledger WHERE idempotency_key=?", (key,)).fetchone()["status"]
