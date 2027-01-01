"""Deterministic fraud and revenue-assurance controls for Mobile Money style events.

Each control is a plain rule that an analyst can read and challenge: no model is involved,
so the same input always produces the same alerts. The thresholds are illustrative defaults
for synthetic data, not values taken from any operator.
"""
from __future__ import annotations

import random
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional


@dataclass(frozen=True)
class Transaction:
    txn_id: str
    sender: str
    receiver: str
    amount: int  # minor units are not used for XOF
    timestamp: datetime
    status: str = "success"


@dataclass(frozen=True)
class Limits:
    duplicate_window_s: int = 60
    velocity_window_s: int = 600
    velocity_max: int = 5
    single_amount_max: int = 1_000_000
    # "Just under the limit" means within this share of single_amount_max.
    structuring_band: float = 0.10
    structuring_count: int = 3
    structuring_window_s: int = 3600


def _alert(control: str, severity: str, account: str, txns: Iterable[str], reason: str) -> Dict:
    return {
        "control": control,
        "severity": severity,
        "account": account,
        "transactions": list(txns),
        "reason": reason,
    }


def duplicates(txns: List[Transaction], limits: Limits) -> List[Dict]:
    """Reused transaction ids, and the same payment submitted twice within a short window."""
    alerts: List[Dict] = []
    seen_ids: Dict[str, Transaction] = {}
    last_payment: Dict[tuple, Transaction] = {}
    for t in txns:
        if t.txn_id in seen_ids:
            alerts.append(_alert("duplicate_id", "high", t.sender, [t.txn_id],
                                 "transaction id received more than once"))
            continue
        seen_ids[t.txn_id] = t
        key = (t.sender, t.receiver, t.amount)
        previous = last_payment.get(key)
        if previous and (t.timestamp - previous.timestamp).total_seconds() <= limits.duplicate_window_s:
            alerts.append(_alert("duplicate_payment", "medium", t.sender,
                                 [previous.txn_id, t.txn_id],
                                 "same sender, receiver and amount within "
                                 f"{limits.duplicate_window_s} seconds"))
        last_payment[key] = t
    return alerts


def _bursts(items: List[Transaction], window_s: int, minimum: int) -> List[List[Transaction]]:
    """Non-overlapping groups of at least `minimum` events inside a sliding window."""
    groups: List[List[Transaction]] = []
    start = 0
    while start < len(items):
        end = start
        while (end + 1 < len(items)
               and (items[end + 1].timestamp - items[start].timestamp).total_seconds() <= window_s):
            end += 1
        if end - start + 1 >= minimum:
            groups.append(items[start:end + 1])
            start = end + 1
        else:
            start += 1
    return groups


def account_controls(txns: List[Transaction], limits: Limits) -> List[Dict]:
    """Controls that need an account's history: velocity, large amounts, structuring."""
    by_sender: Dict[str, List[Transaction]] = defaultdict(list)
    for t in txns:
        by_sender[t.sender].append(t)

    alerts: List[Dict] = []
    floor = limits.single_amount_max * (1 - limits.structuring_band)
    for sender, items in by_sender.items():
        for group in _bursts(items, limits.velocity_window_s, limits.velocity_max + 1):
            alerts.append(_alert("velocity", "medium", sender, [t.txn_id for t in group],
                                 f"{len(group)} transactions within "
                                 f"{limits.velocity_window_s // 60} minutes"))
        for t in items:
            if t.amount > limits.single_amount_max:
                alerts.append(_alert("amount_limit", "high", sender, [t.txn_id],
                                     f"amount above {limits.single_amount_max}"))
        near = [t for t in items if floor <= t.amount <= limits.single_amount_max]
        for group in _bursts(near, limits.structuring_window_s, limits.structuring_count):
            alerts.append(_alert("structuring", "high", sender, [t.txn_id for t in group],
                                 f"{len(group)} amounts just under the single-transaction limit"))
    return alerts


def reconcile(ledger: List[Transaction], partner: List[Transaction]) -> List[Dict]:
    """Compare the platform ledger with a partner's records, matched on transaction id."""
    ours = {t.txn_id: t for t in ledger}
    theirs = {t.txn_id: t for t in partner}
    alerts: List[Dict] = []
    for txn_id in sorted(ours.keys() | theirs.keys()):
        a, b = ours.get(txn_id), theirs.get(txn_id)
        if a is None:
            assert b is not None  # the id came from one of the two sides
            alerts.append(_alert("missing_in_ledger", "high", b.sender, [txn_id],
                                 "partner reports a transaction the ledger does not have"))
        elif b is None:
            if a.status == "success":
                alerts.append(_alert("missing_at_partner", "high", a.sender, [txn_id],
                                     "successful in the ledger, unknown to the partner"))
        elif a.amount != b.amount:
            alerts.append(_alert("amount_mismatch", "high", a.sender, [txn_id],
                                 f"ledger {a.amount}, partner {b.amount}"))
        elif a.status != b.status:
            alerts.append(_alert("status_mismatch", "medium", a.sender, [txn_id],
                                 f"ledger {a.status}, partner {b.status}"))
    return alerts


def analyze(ledger: List[Transaction], partner: Optional[List[Transaction]] = None,
            limits: Limits = Limits()) -> Dict:
    ordered = sorted(ledger, key=lambda t: (t.timestamp, t.txn_id))
    alerts = duplicates(ordered, limits) + account_controls(ordered, limits)
    if partner is not None:
        alerts += reconcile(ordered, partner)
    by_control: Dict[str, int] = defaultdict(int)
    for a in alerts:
        by_control[a["control"]] += 1
    return {
        "transactions_checked": len(ordered),
        "alert_count": len(alerts),
        "by_control": dict(by_control),
        "alerts": alerts,
        "limits": asdict(limits),
    }


def analyze_with_history(batch: List[Transaction], history: List[Transaction],
                         partner: Optional[List[Transaction]] = None,
                         limits: Limits = Limits()) -> Dict:
    """Run the account controls over earlier transactions too, and report only the
    alerts that involve the new batch. Reconciliation covers the batch alone."""
    new_ids = {t.txn_id for t in batch}
    result = analyze(history + batch, None, limits)
    alerts = [a for a in result["alerts"] if new_ids.intersection(a["transactions"])]
    if partner is not None:
        alerts += reconcile(batch, partner)
    by_control: Dict[str, int] = defaultdict(int)
    for a in alerts:
        by_control[a["control"]] += 1
    return {**result, "transactions_checked": len(batch), "history_used": len(history),
            "alert_count": len(alerts), "by_control": dict(by_control), "alerts": alerts}


def synthetic_day(seed: int = 7) -> Dict[str, List[Transaction]]:
    """A small invented day of traffic with one known case for each control."""
    rng = random.Random(seed)
    start = datetime(2027, 1, 4, 8, 0, tzinfo=timezone.utc)

    def txn(i: str, sender: str, receiver: str, amount: int, minute: float) -> Transaction:
        return Transaction(i, sender, receiver, amount, start + timedelta(minutes=minute))

    ledger = [txn(f"N{i:03d}", f"ACC-{i:03d}", f"MER-{rng.randint(1, 9)}",
                  rng.randrange(500, 50_000, 500), i * 7) for i in range(40)]
    ledger += [
        txn("D001", "ACC-900", "MER-1", 15_000, 30),
        txn("D002", "ACC-900", "MER-1", 15_000, 30.5),
        *[txn(f"V{i:03d}", "ACC-901", f"ACC-{500 + i}", 2_000, 60 + i) for i in range(8)],
        txn("A001", "ACC-902", "ACC-600", 2_500_000, 90),
        *[txn(f"S{i:03d}", "ACC-903", "ACC-601", 950_000, 120 + i * 12) for i in range(3)],
    ]
    partner = [t for t in ledger if t.txn_id != "N005"]
    partner = [Transaction(t.txn_id, t.sender, t.receiver, t.amount + 100, t.timestamp)
               if t.txn_id == "N010" else t for t in partner]
    partner.append(txn("P001", "ACC-904", "MER-2", 7_500, 200))
    return {"ledger": ledger, "partner": partner}
