"""Eligibility engine. Pure code: no database, no network, no model.

Every date window, tier rule and rupee figure in OpsLedger comes from here.
Money is an integer number of paise, so there are no float rounding errors.
"""
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict

Reason = Literal["changed_mind", "defective", "wrong_item"]

FEE_FREE_DAYS = 14
OLD_FEE_PCT, NEW_FEE_PCT = 15, 10
ADDENDUM_DATE = date(2026, 10, 1)
TIER_WINDOW = {"standard": 30, "plus": 45, "enterprise": 60}
UAE_WINDOW = 15
WARRANTY_DAYS = 365
REVIEW_ABOVE_PAISE = 50_000_00
REVIEW_REFUND_COUNT, REVIEW_PERIOD_DAYS = 3, 90


class OrderFacts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    order_id: str
    amount_paise: int
    placed_on: date
    status: Literal["processing", "in_transit", "delivered", "cancelled", "refunded"]
    delivered_on: date | None
    final_sale: bool
    tier: Literal["standard", "plus", "enterprise"]
    region: Literal["IN", "EU", "UAE"]
    fraud_flag: bool
    has_live_refund: bool
    recent_refund_dates: list[date]


class Finding(BaseModel):
    text: str
    cite: str


class Decision(BaseModel):
    order_id: str
    reason: Reason
    outcome: Literal["eligible", "not_eligible", "needs_review"]
    refund_paise: int = 0
    fee_paise: int = 0
    fee_pct: int = 0
    days_since_delivery: int | None = None
    cancel_shipment: bool = False
    findings: list[Finding]


def rupees(paise: int) -> str:
    return f"₹{paise / 100:,.2f}"


def evaluate(order: OrderFacts, reason: Reason, today: date) -> Decision:
    findings: list[Finding] = []

    def note(text: str, cite: str) -> None:
        findings.append(Finding(text=text, cite=cite))

    def done(outcome: str, **extra) -> Decision:
        return Decision(order_id=order.order_id, reason=reason, outcome=outcome, findings=findings, **extra)

    # 1. Hard stops.
    if order.has_live_refund or order.status == "refunded":
        note("This order already has a refund. A second one is never allowed.", "Refund Policy §4")
        return done("not_eligible")
    if order.status == "cancelled":
        note("This order is already cancelled, so there is nothing to refund here.", "Cancellation Policy §1")
        return done("not_eligible")

    # 2. Work out the amount.
    if order.status != "delivered":
        note("Not delivered yet: cancel the shipment and refund in full, no fee.", "Cancellation Policy §1")
        amounts = dict(refund_paise=order.amount_paise, cancel_shipment=True)
    else:
        days = (today - order.delivered_on).days
        fault = reason in ("defective", "wrong_item")

        if order.final_sale and not fault:
            note("Final sale items cannot be refunded after delivery.", "Final Sale Items §1")
            return done("not_eligible", days_since_delivery=days)
        if order.final_sale:
            note("Final sale, but a defective or wrong item can still be refunded.", "Final Sale Items §2")

        window, cite = TIER_WINDOW[order.tier], "Account Tier Rules §1"
        if order.region == "UAE":
            window, cite = UAE_WINDOW, "Regional Exceptions §2"
        if days > window:
            note(f"Delivered {days} days ago, outside the {window}-day return window.", cite)
            if reason == "defective" and days <= WARRANTY_DAYS:
                note("The defect can be handled as a warranty repair or replacement.", "Warranty §1")
            return done("not_eligible", days_since_delivery=days)
        note(f"Delivered {days} days ago, inside the {window}-day return window.", cite)

        pct = _fee_pct(order, days, fault, note)
        fee = (order.amount_paise * pct + 50) // 100  # round half up
        amounts = dict(refund_paise=order.amount_paise - fee, fee_paise=fee, fee_pct=pct, days_since_delivery=days)

    # 3. Risk checks apply to anything that would otherwise be paid.
    review = False
    if order.fraud_flag:
        note("The account has a fraud flag, so the Risk desk must review it.", "Fraud Escalation §1")
        review = True
    recent = [d for d in order.recent_refund_dates if today - timedelta(days=REVIEW_PERIOD_DAYS) <= d <= today]
    if len(recent) >= REVIEW_REFUND_COUNT:
        note(f"The account had {len(recent)} refunds in the last {REVIEW_PERIOD_DAYS} days.", "Fraud Escalation §2")
        review = True
    if amounts["refund_paise"] > REVIEW_ABOVE_PAISE:
        note(f"The refund is above {rupees(REVIEW_ABOVE_PAISE)}, so the Risk desk must review it.",
             "Fraud Escalation §3")
        review = True
    return done("needs_review" if review else "eligible", **amounts)


def _fee_pct(order: OrderFacts, days: int, fault: bool, note) -> int:
    if days <= FEE_FREE_DAYS:
        note(f"No restocking fee on or before day {FEE_FREE_DAYS}.", "Refund Policy §2")
        return 0
    if fault:
        note("No restocking fee for a defective or wrong item.", "Refund Policy §3")
        return 0
    if order.region == "EU":
        note("EU customers pay no restocking fee.", "Regional Exceptions §1")
        return 0
    if order.tier == "enterprise":
        note("Enterprise accounts pay no restocking fee.", "Account Tier Rules §2")
        return 0
    if order.placed_on >= ADDENDUM_DATE:
        note(f"A {NEW_FEE_PCT}% restocking fee applies: ordered on or after 1 October 2026.",
             "Refund Addendum October 2026 §1")
        return NEW_FEE_PCT
    note(f"A {OLD_FEE_PCT}% restocking fee applies: ordered before 1 October 2026.", "Refund Policy §2")
    return OLD_FEE_PCT
