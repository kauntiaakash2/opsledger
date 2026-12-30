"""Refund executor: what runs after a person clicks Approve.

Steps: claim the approval -> reserve the refund -> cancel the shipment -> pay -> finish.
If paying fails, we find out whether money moved, then either finish or undo the cancellation. A human is always told.
"""
import json
import sqlite3

from . import backends, db
from .config import BUSINESS_DATE
from .rules import evaluate, rupees
from .tools import ToolError, load_order, order_facts


def approve(con, approval_id: str) -> dict:
    # Atomic claim: only one click can move pending -> executing.
    claimed = con.execute("UPDATE approvals SET status='executing' WHERE id=? AND status='pending'",
                          (approval_id,)).rowcount
    row = con.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    if row is None:
        raise KeyError("unknown approval")
    if not claimed:
        return _replay(row)
    try:
        outcome = _execute(con, row)
    except Exception as error:  # unexpected bug: never leave a half-finished change unreported
        outcome = _settle(con, row["order_id"], f"unexpected {type(error).__name__}")
    return _finish(con, approval_id, outcome)


def reject(con, approval_id: str) -> dict:
    changed = con.execute("UPDATE approvals SET status='rejected' WHERE id=? AND status='pending'",
                          (approval_id,)).rowcount
    row = con.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    if row is None:
        raise KeyError("unknown approval")
    if not changed:
        return _replay(row)
    return _finish(con, approval_id, {"status": "rejected", "message": (
        f"The refund for {row['order_id']} was declined. Nothing was changed. [Order {row['order_id']}]")}, "rejected")


def _replay(row) -> dict:
    if row["outcome"]:
        return json.loads(row["outcome"]) | {"replayed": True}
    text = {"executing": "This refund is already being processed.",
            "withdrawn": "This request was replaced or changed, so it can no longer be approved."}
    return {"status": row["status"], "message": text.get(row["status"], "Already handled."), "replayed": True}


def _finish(con, approval_id: str, outcome: dict, status: str = "done") -> dict:
    con.execute("UPDATE approvals SET status=?, outcome=? WHERE id=?", (status, json.dumps(outcome), approval_id))
    return outcome


def _execute(con, approval) -> dict:
    order_id, amount = approval["order_id"], approval["amount_paise"]
    chaos = db.get_setting(con, "chaos", False)

    # The world may have changed since the pop-up opened, so check again.
    try:
        row, _ = load_order(con, order_id)
    except ToolError as error:
        return {"status": "failed", "message": str(error)}
    decision = evaluate(order_facts(con, row), approval["reason"], BUSINESS_DATE)
    if decision.outcome != "eligible" or decision.refund_paise != amount:
        why = " ".join(f"{f.text} [{f.cite}]" for f in decision.findings)
        return {"status": "refused", "message": f"The refund for {order_id} was stopped. Nothing was changed. {why}"}

    # Reserve. The unique index rejects a second live refund even if two approvals race.
    tries = con.execute("SELECT COUNT(*) FROM refunds WHERE order_id=?", (order_id,)).fetchone()[0]
    key = f"refund:{order_id}:{tries + 1}"
    try:
        con.execute("INSERT INTO refunds(order_id,amount_paise,status,idempotency_key,shipment_before,created_on) "
                    "VALUES(?,?,'processing',?,?,?)",
                    (order_id, amount, key, row["shipment_status"] if decision.cancel_shipment else None,
                     BUSINESS_DATE.isoformat()))
    except sqlite3.IntegrityError:
        return {"status": "refused", "message": (
            f"{order_id} already has a refund, so no second one was issued. [Refund Policy §4]")}

    if decision.cancel_shipment:
        backends.set_shipment(con, order_id, "cancelled")
    try:
        _, attempts = backends.with_retry(
            lambda n: backends.gateway_refund(con, key, order_id, amount, chaos, n))
    except backends.Exhausted as error:
        return _settle(con, order_id, str(error))
    return _succeed(con, order_id, attempts)


def _succeed(con, order_id: str, attempts: int = 1) -> dict:
    con.execute("BEGIN IMMEDIATE")
    con.execute("UPDATE refunds SET status='succeeded' WHERE order_id=? AND status='processing'", (order_id,))
    con.execute("UPDATE orders SET status='refunded' WHERE id=?", (order_id,))
    con.execute("COMMIT")
    refund = con.execute("SELECT * FROM refunds WHERE order_id=? AND status='succeeded'", (order_id,)).fetchone()
    text = f"Refund complete: {rupees(refund['amount_paise'])} for {order_id} [Order {order_id}]."
    if refund["shipment_before"]:
        text += " The shipment was cancelled first [Cancellation Policy §1]."
    if attempts > 1:
        text += f" The payment provider failed at first and worked on attempt {attempts}; only one refund was made."
    text += " It reaches the original payment method in 5 to 7 business days [Payments and Refund Processing §2]."
    return {"status": "succeeded", "attempts": attempts, "message": text}


def _settle(con, order_id: str, problem: str) -> dict:
    """After a failure: did the money move? Finish if yes, undo if no, freeze and escalate if we cannot tell."""
    if con.in_transaction:
        con.execute("ROLLBACK")
    refund = con.execute("SELECT * FROM refunds WHERE order_id=? AND status='processing'", (order_id,)).fetchone()
    if refund is None:
        esc = db.escalate(con, "refund_failed", f"Refund did not start: {problem}", order_id)
        return {"status": "failed", "escalation": esc,
                "message": f"The refund for {order_id} did not start. Nothing was changed. Escalated as {esc}."}
    try:
        state, _ = backends.with_retry(lambda n: backends.gateway_void(con, refund["idempotency_key"], order_id))
    except Exception:
        con.execute("UPDATE refunds SET status='unknown' WHERE id=?", (refund["id"],))
        esc = db.escalate(con, "refund_unknown", f"Cannot confirm whether money moved: {problem}", order_id)
        return {"status": "unknown", "escalation": esc, "message": (
            f"I can't confirm whether the refund for {order_id} went through. Further refunds on it are blocked. "
            f"A person must check it: {esc}.")}
    if state == "succeeded":
        return _succeed(con, order_id)

    con.execute("BEGIN IMMEDIATE")
    if refund["shipment_before"]:
        backends.set_shipment(con, order_id, refund["shipment_before"])
    con.execute("UPDATE refunds SET status='failed' WHERE id=?", (refund["id"],))
    esc = db.escalate(con, "refund_failed", f"Refund failed and was rolled back: {problem}", order_id)
    con.execute("COMMIT")
    undone = " I had cancelled the shipment, so I reinstated it." if refund["shipment_before"] else ""
    return {"status": "compensated", "escalation": esc, "message": (
        f"The refund for {order_id} failed: {problem}. No money moved.{undone} "
        f"A person will follow up: {esc} [Cancellation Policy §2].")}


def recover(con) -> None:
    """On startup, settle anything that was mid-flight when the process stopped."""
    for row in con.execute("SELECT * FROM approvals WHERE status='executing'").fetchall():
        done = con.execute("SELECT 1 FROM refunds WHERE order_id=? AND status='succeeded'", (row["order_id"],)).fetchone()
        outcome = _succeed(con, row["order_id"]) if done else _settle(con, row["order_id"], "the server restarted")
        _finish(con, row["id"], outcome)
