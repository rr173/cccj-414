"""In-memory view of what the workbench knows, plus a durable snapshot store.

Everything in `Snapshot` is a pure function of the four disks (A, B, cubby,
receipt endpoint) and the append-only ledger.  Rebuilding a brand-new
`Sandbox` from a snapshot must reach the same convergence decisions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List

from .model import (
    Alert, Bag, BoxVersion, Correction, DispatchResult, OrderRecord,
    Receipt, SupplementalNeed, to_jsonable,
)


@dataclass
class Snapshot:
    orders: Dict[str, OrderRecord] = field(default_factory=dict)
    boxes: Dict[str, BoxVersion] = field(default_factory=dict)
    readings: List[dict] = field(default_factory=list)
    receipts: Dict[str, List[Receipt]] = field(default_factory=dict)
    endpoint_labels: Dict[str, dict] = field(default_factory=dict)
    labels: Dict[str, dict] = field(default_factory=dict)
    corrections: Dict[str, Correction] = field(default_factory=dict)
    needs: Dict[str, SupplementalNeed] = field(default_factory=dict)
    alerts: List[Alert] = field(default_factory=list)
    dispatches: Dict[str, List[DispatchResult]] = field(default_factory=dict)
    ledger_entries: List[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return to_jsonable(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "Snapshot":
        snap = cls()
        for oid, o in raw["orders"].items():
            o = dict(o)
            o["bags"] = {k: Bag(**v) for k, v in o["bags"].items()}
            snap.orders[oid] = OrderRecord(**o)
        for bid, b in raw["boxes"].items():
            snap.boxes[bid] = BoxVersion(**b)
        snap.readings = list(raw["readings"])
        for bid, rs in raw["receipts"].items():
            snap.receipts[bid] = [Receipt(**r) for r in rs]
        snap.endpoint_labels = dict(raw.get("endpoint_labels", {}))
        snap.labels = dict(raw.get("labels", {}))
        for cid, c in raw["corrections"].items():
            snap.corrections[cid] = Correction(**c)
        for nid, n in raw["needs"].items():
            snap.needs[nid] = SupplementalNeed(**n)
        for a in raw.get("alerts", []):
            snap.alerts.append(Alert(**a))
        for bid, ds in raw.get("dispatches", {}).items():
            snap.dispatches[bid] = [DispatchResult(**d) for d in ds]
        snap.ledger_entries = list(raw.get("ledger_entries", []))
        return snap
