"""Label pool.  Labels are single-use CONSUMABLES: once handed to the receipt
endpoint they can never be handed out again, even if the endpoint lost the
reply or our box was never delivered.  A replacement after a correction must
therefore get a *new* label unless the old label was proven never consumed
(and even then, reusing it requires the old endpoint to explicitly close it).

这就是 "任何占用旧标签是否已经用过都不能仅按超时推断": a timeout is
recorded as EVIDENCE_TIMEOUT, which is never sufficient to conclude the label
is unused.
"""

from __future__ import annotations

from typing import Dict, Optional

from .clock import IdAllocator
from .model import LABEL_SHARES, LABEL_DISTINCT


class LabelPool:
    def __init__(self, ids: IdAllocator, prefix: str = "LBL"):
        self.ids = ids
        self.prefix = prefix
        self.issued: Dict[str, dict] = {}

    def issue(self, purpose: str, box_id: Optional[str] = None,
              share: str = LABEL_SHARES) -> str:
        lid = self.ids.next(self.prefix)
        self.issued[lid] = {
            "label_id": lid, "purpose": purpose, "box_id": box_id,
            "share": share, "handed_to_endpoint": False,
            "handed_box_id": None,
        }
        return lid

    def mark_handed(self, label_id: str, box_id: str) -> None:
        rec = self.issued[label_id]
        if rec["handed_to_endpoint"] and rec["handed_box_id"] != box_id:
            raise RuntimeError(
                f"label {label_id} already handed to endpoint for {rec['handed_box_id']}"
            )
        rec["handed_to_endpoint"] = True
        rec["handed_box_id"] = box_id

    def ever_handed(self, label_id: str) -> bool:
        return bool(self.issued.get(label_id, {}).get("handed_to_endpoint"))

    def share_of(self, label_id: str) -> str:
        rec = self.issued.get(label_id)
        return rec["share"] if rec else LABEL_DISTINCT
