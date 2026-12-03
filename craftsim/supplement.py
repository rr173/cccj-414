"""Closing a replacement: the damaged bag's own receipt, not the box's.

A box receipt only proves a *parcel* was handed to transport.  The requirement
"必须等替换袋验合格且寄出回执后才能结案" means the damaged bag must be
individually replaced and that replacement must (a) weigh qualified, and
(b) itself receive a receipt proving it was dispatched.  A box-level receipt
alone is insufficient.

Supplemental labels go ON the actual old parcel AND on the damaged bag, at most
one per each.  We model the damage as "same bag id, physical piece replaced":
the supplemental label covers both the original parcel and the replacement
piece.
"""

from __future__ import annotations

from typing import Dict

from .model import SupplementalNeed


class SupplementTracker:
    def __init__(self, ids, clock, labels):
        self.ids = ids
        self.clock = clock
        self.labels = labels
        self.needs: Dict[str, SupplementalNeed] = {}

    def open_need(self, order_id: str, damaged_bag_id: str, damaged_weight_g: int,
                  origin_box_id: str, origin_shipped: bool) -> SupplementalNeed:
        need = SupplementalNeed(
            need_id=self.ids.next("sup"),
            order_id=order_id,
            damaged_bag_id=damaged_bag_id,
            damaged_weight_g=damaged_weight_g,
            origin_box_id=origin_box_id,
            origin_shipped=origin_shipped,
            state="draft",
        )
        self.needs[need.need_id] = need
        return need

    def attach_label(self, need_id: str, label_id: str, target: str) -> str:
        """target ∈ {'old_parcel','damaged_bag'}; at most one label per target."""
        need = self.needs[need_id]
        if target not in ("old_parcel", "damaged_bag"):
            raise ValueError("supplemental label target must be old_parcel or damaged_bag")
        if target == "old_parcel" and not need.origin_shipped:
            raise ValueError("old parcel did not ship; no supplemental label on it")
        slot = "old_parcel_label" if target == "old_parcel" else "damaged_bag_label"
        existing = getattr(need, slot, None)
        if existing and existing != label_id:
            raise ValueError(f"{target} already carries supplemental label {existing}")
        if target == "damaged_bag" and need.damaged_bag_label and need.damaged_bag_label != label_id:
            raise ValueError("damaged bag already carries a supplemental label")
        if target == "old_parcel":
            need.old_parcel_label = label_id
        else:
            need.damaged_bag_label = label_id
        if label_id not in need.label_ids:
            need.label_ids.append(label_id)
        return label_id

    def mark_dispatch_pending(self, need_id: str) -> None:
        self.needs[need_id].state = "dispatch_pending"

    def close(self, need_id: str) -> None:
        self.needs[need_id].state = "closed"

    def record_dispatch_label(self, need_id: str, label_id: str) -> None:
        need = self.needs[need_id]
        if label_id not in need.label_ids:
            need.label_ids.append(label_id)
