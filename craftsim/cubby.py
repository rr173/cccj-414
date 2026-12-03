"""Packing cubby (工位本机缓存) with independent disk and packing versions.

The cubby is deliberately NOT the source of truth for weights: it caches the
bag catalogue it was told about, and remembers which box layout version it
used.  A correction never edits this cache retroactively; it forces a new box
version.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional

from .clock import Clock, IdAllocator
from .model import Bag, BoxVersion, B_DRAFT, to_jsonable
from .store import DiskStore


class PackingCubby:
    def __init__(self, root: str, clock: Clock, ids: IdAllocator):
        self.disk = DiskStore(root)
        self.clock = clock
        self.ids = ids
        self.specs: Dict[int, int] = {1: 6, 2: 6, 3: 8}  # version -> max bags
        self._cache: Dict[str, Bag] = {}
        for name in self.disk.list_names():
            raw = self.disk.read(name)
            if raw.get("kind") == "cached_bag":
                b = Bag(**raw["payload"])
                self._cache[b.bag_id] = b

    def register_version(self, version: int, max_bags: int) -> None:
        self.specs[int(version)] = int(max_bags)

    def cache_bag(self, bag: Bag) -> None:
        self._cache[bag.bag_id] = bag
        self.disk.write(f"cached_{bag.bag_id}", {
            "kind": "cached_bag", "payload": to_jsonable(bag),
        })

    def cached_bags(self, order_id: str) -> List[Bag]:
        return sorted(
            (b for b in self._cache.values() if b.order_id == order_id),
            key=lambda b: b.bag_id,
        )

    def packing_layout(self, version: int, bags: Iterable[Bag]) -> dict:
        if version not in self.specs:
            raise ValueError(f"unknown packing version {version}")
        bag_list = sorted(bags, key=lambda b: b.bag_id)
        cap = self.specs[version]
        if len(bag_list) > cap:
            raise ValueError(
                f"packing version {version} holds at most {cap} bags, got {len(bag_list)}"
            )
        slots = [
            {"slot": i + 1, "bag_id": b.bag_id, "declared_g": b.declared_g}
            for i, b in enumerate(bag_list)
        ]
        total = sum(b.declared_g for b in bag_list)
        layout = {
            "packing_version": version,
            "capacity": cap,
            "slots": slots,
            "declared_total_g": total,
        }
        return layout

    def pack(self, order_id: str, version: int, bags: Iterable[Bag],
             box_id: str, replaced_box_id: Optional[str] = None,
             damaged_bag_ids: Optional[List[str]] = None,
             label_share: str = "shared") -> BoxVersion:
        layout = self.packing_layout(version, bags)
        box = BoxVersion(
            box_id=box_id, order_id=order_id, version=version,
            label_id=None, label_share=label_share,
            replaced_box_id=replaced_box_id,
            damaged_bag_ids=list(damaged_bag_ids or []),
            state=B_DRAFT,
            weight_summary={
                "declared_total_g": layout["declared_total_g"],
                "bag_count": len(layout["slots"]),
                "layout_hash": str(abs(hash(str(layout["slots"]))) % 10**9),
            },
        )
        self.disk.write(f"box_{box_id}", {
            "kind": "packed_box", "at": self.clock.tick(),
            "payload": to_jsonable(box), "layout": layout,
            "cached_bag_ids": [b.bag_id for b in self.cached_bags(order_id)],
        })
        return box

    def box_record(self, box_id: str) -> Optional[dict]:
        return self.disk.read(f"box_{box_id}")
