"""Per-order ledger: append-only, hash-chained, with periodic reconciliation.

Reconciliation is the "对账" case: for every order it recomputes, from
durable state only, invariants that would indicate a lost or contradictory
shipment.  It never *repairs*; it reports.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, List

from .clock import Clock
from .model import (
    LedgerEntry, Reconciliation, SupplementalNeed,
    B_CONFIRMED, B_RECEIPT_LOST, B_SHIPPED_UNACKED,
    S_CLOSED, stable_hash,
)


class Ledger:
    def __init__(self, clock: Clock):
        self.clock = clock
        self.entries: List[LedgerEntry] = []

    def append(self, event: str, details: Dict[str, Any]) -> LedgerEntry:
        prev = self.entries[-1].hash if self.entries else "genesis"
        seq = len(self.entries) + 1
        at = self.clock.tick()
        # Deep-copy: callers routinely pass live lists/dicts (bag ids, need ids)
        # that mutate later.  The chain must be immutable at append time.
        stored = copy.deepcopy(details)
        payload = {"seq": seq, "at": at, "event": event,
                   "details": stored, "prev": prev}
        h = stable_hash(payload)
        entry = LedgerEntry(seq=seq, at=at, event=event, details=stored, hash=h)
        self.entries.append(entry)
        return entry

    def verify_chain(self) -> List[str]:
        problems = []
        prev = "genesis"
        for e in self.entries:
            payload = {"seq": e.seq, "at": e.at, "event": e.event,
                       "details": e.details, "prev": prev}
            if stable_hash(payload) != e.hash:
                problems.append(f"ledger entry {e.seq} hash mismatch")
            prev = e.hash
        return problems

    def events_for(self, key: str) -> List[LedgerEntry]:
        return [e for e in self.entries if key in json.dumps(e.details, ensure_ascii=False)]


class Reconciler:
    """Pure read-side checker: durable state -> findings."""

    def __init__(self, clock: Clock):
        self.clock = clock

    def reconcile(self, sandbox) -> Reconciliation:
        findings: List[str] = []
        advisories: List[str] = []
        per_order: Dict[str, Any] = {}

        ledger_problems = sandbox.ledger.verify_chain()
        findings.extend(ledger_problems)

        # Cross-order check: a label handed out twice would be a real breach.
        handed: Dict[str, List[str]] = {}
        for lid, meta in list(sandbox.labels.issued.items()) + list(sandbox.width_labels.issued.items()):
            if meta.get("handed_to_endpoint"):
                handed.setdefault(lid, []).append(meta.get("handed_box_id") or "?")
        for lid, boxes_using in handed.items():
            if len(set(boxes_using)) > 1:
                findings.append(f"label {lid} handed to multiple boxes: {boxes_using}")

        for oid, order in sandbox.orders.items():
            local: List[str] = []
            advisory: List[str] = []
            boxes = [sandbox.boxes[b] for b in order.box_ids]

            # (1) at most one box of this order may be CONFIRMED as the first
            #     shipment.  A replacement may not be both first-shipped and
            #     try to use a shared label.
            first_boxes = [b for b in boxes if b.state == B_CONFIRMED and not b.is_replacement]
            if len(first_boxes) > 1:
                local.append(
                    "multiple first boxes confirmed: " +
                    ", ".join(b.box_id for b in first_boxes)
                )
            unknown_first = [b for b in boxes
                             if not b.is_replacement and b.state == B_RECEIPT_LOST]
            if first_boxes and unknown_first:
                findings.append(
                    f"{oid}: first box confirmed ({first_boxes[0].box_id}) while "
                    f"another handover is unknown ({unknown_first[0].box_id}) "
                    "— duplicate-shipment risk"
                )

            # (2) A CONFIRMED box must have an endpoint record with accepted=True.
            for b in boxes:
                if b.state == B_CONFIRMED:
                    recs = sandbox.receipts.get(b.box_id, [])
                    if not any(r.accepted for r in recs):
                        local.append(f"box {b.box_id} confirmed without accepted receipt")
                if b.state == B_RECEIPT_LOST:
                    local.append(
                        f"box {b.box_id} handover outcome unknown — resolve via endpoint"
                    )
                if b.state == B_SHIPPED_UNACKED:
                    advisory.append(
                        f"box {b.box_id} shipped per endpoint status but the transport "
                        "receipt reply was never received"
                    )

            # (3) Replacement ordering: a replacement may only ship after the
            #     origin's label usage is known, and only if origin shipped;
            #     otherwise a first-version box must ship instead.
            for b in boxes:
                if not b.is_replacement:
                    continue
                origin = sandbox.boxes.get(b.replaced_box_id)
                if origin is None:
                    continue
                if origin.label_usage_unknown():
                    local.append(
                        f"replacement {b.box_id} exists while origin {origin.box_id}"
                        " label usage is still unknown"
                    )
                if b.state in (B_CONFIRMED, B_RECEIPT_LOST) and not origin.actually_shipped:
                    local.append(
                        f"replacement {b.box_id} dispatched but origin {origin.box_id}"
                        " never shipped — first shipment must use a first-version box"
                    )

            # (4) Each supplemental need: closed only with a qualified
            #     replacement bag AND a receipt for the parcel carrying it.
            for need_id in order.supplement_need_ids:
                need: SupplementalNeed = sandbox.needs[need_id]
                if len(set(need.label_ids)) != len(need.label_ids):
                    local.append(f"supplement {need_id} reuses a label id")
                if need.state == "closed":
                    if not need.replacement_receipt:
                        local.append(
                            f"supplement {need_id} closed without replacement bag receipt"
                        )
                    if not need.replacement_qualified:
                        local.append(
                            f"supplement {need_id} closed but replacement bag not qualified"
                        )
            if order.supplement_need_ids and order.state == S_CLOSED and not order.first_shipment_box_id:
                local.append("order closed without any first shipment")
            if order.state == S_CLOSED:
                for need_id in order.supplement_need_ids:
                    if sandbox.needs[need_id].state != "closed":
                        local.append(
                            f"order {oid} closed but supplement {need_id} still open"
                        )

            # (5) Closure requires every bag qualified (effective weights).
            if order.state == S_CLOSED:
                bad = [bid for bid in order.bags
                       if sandbox.effective_weight_ok(order, bid) is not True]
                if bad:
                    local.append("closed order has unqualified bags: " + ", ".join(bad))

            # (6) Supplemental label placement (R13): at most one label on the
            #     actual original parcel, at most one on each damaged bag.
            per_parcel: Dict[str, set] = {}
            per_bag: Dict[str, set] = {}
            for need_id in order.supplement_need_ids:
                need = sandbox.needs[need_id]
                if need.old_parcel_label:
                    per_parcel.setdefault(need.origin_box_id, set()).add(need.old_parcel_label)
                if need.damaged_bag_label:
                    per_bag.setdefault(need.damaged_bag_id, set()).add(need.damaged_bag_label)
            for parcel, labels in per_parcel.items():
                if len(labels) > 1:
                    local.append(f"old parcel {parcel} carries multiple supplemental labels: {sorted(labels)}")
            for bag, labels in per_bag.items():
                if len(labels) > 1:
                    local.append(f"damaged bag {bag} carries multiple supplemental labels: {sorted(labels)}")
            # The same supplemental label may cover exactly ONE target.
            label_targets: Dict[str, set] = {}
            for need_id in order.supplement_need_ids:
                need = sandbox.needs[need_id]
                if need.old_parcel_label:
                    label_targets.setdefault(need.old_parcel_label, set()).add(
                        ("old_parcel", need.origin_box_id))
                if need.damaged_bag_label:
                    label_targets.setdefault(need.damaged_bag_label, set()).add(
                        ("damaged_bag", need.damaged_bag_id))
                for lid in need.label_ids:
                    label_targets.setdefault(lid, set())
            for lid, targets in label_targets.items():
                if len(targets) > 1:
                    local.append(
                        f"supplemental label {lid} covers multiple targets: {sorted(targets)}")
            # A supplemental label must never be reused as a box label.
            for b in boxes:
                if b.label_id and any(b.label_id in sandbox.needs[n].label_ids
                                      for n in order.supplement_need_ids):
                    local.append(f"box {b.box_id} reuses a supplemental label {b.label_id}")

            local.extend(self._label_collisions(sandbox, oid))

            if local:
                findings.extend(f"{oid}: {f}" for f in local)
            if advisory:
                advisories.extend(f"{oid}: {f}" for f in advisory)
            per_order[oid] = {
                "state": order.state,
                "box_states": {b.box_id: b.state for b in boxes},
                "current_box": order.current_box_id,
                "first_shipment": order.first_shipment_box_id,
                "findings": local,
            }

        return Reconciliation(
            at=self.clock.tick(), ok=not findings,
            findings=findings, advisories=advisories, per_order=per_order,
        )

    def _label_collisions(self, sandbox, oid: str) -> List[str]:
        out = []
        usage: Dict[str, List[str]] = {}
        for need_id in sandbox.orders[oid].supplement_need_ids:
            need = sandbox.needs[need_id]
            for lid in need.label_ids:
                usage.setdefault(lid, []).append(need_id)
        for lid, users in usage.items():
            if len(set(users)) > 1:
                out.append(f"supplemental label {lid} attached to multiple needs")
        return out
