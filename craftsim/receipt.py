"""External receipt endpoint = 外部回执端 (the thing that actually consumes a
transport label).  It has its own disk.

Key semantic: an endpoint may ACTUALLY accept a label and lose the reply.
Therefore:
  * accepted=True + reply='ok'    -> proof of physical shipment
  * accepted=True + reply='lost'  -> ACTUALLY shipped, but no reply arrived
  * accepted=False                -> label definitely not consumed
Accepted-but-lost is still an actual use; it is *our* uncertainty, not the
endpoint's.  So we must reconcile with the endpoint's own disk.
"""

from __future__ import annotations

from typing import Literal, Optional

from .store import DiskStore

Mode = Literal["ok", "lose", "tls_error", "refuse"]

# What a caller may ask for.  "lose" = endpoint really takes the label then the
# reply is dropped; "tls_error" = the call dies before the label is consumed.


class ReceiptEndpoint:
    def __init__(self, root: str, default_mode: Mode = "ok", refuse_shares: bool = False):
        self.disk = DiskStore(root)
        self.default_mode: Mode = default_mode
        self.refuse_shares = refuse_shares
        self.calls: list[dict] = []
        self.responsive: bool = True

    # ------------------------------------------------- label bookkeeping
    def _label_path(self, label_id: str) -> str:
        return f"label_{label_id}"

    def label_record(self, label_id: str) -> Optional[dict]:
        return self.disk.read(self._label_path(label_id))

    def label_consumed(self, label_id: str) -> bool:
        """Ground truth from the endpoint disk: did it actually eat the label?"""
        rec = self.label_record(label_id)
        return bool(rec and rec.get("accepted"))

    # ------------------------------------------------- receive
    def receive(self, label_id: str, box_id: str, label_share: str, mode: Optional[Mode] = None) -> dict:
        mode = mode or self.default_mode
        self.calls.append({"label_id": label_id, "box_id": box_id, "mode": mode})

        if self.refuse_shares and label_share == "shared":
            self.disk.write(self._label_path(label_id), {
                "label_id": label_id, "box_id": box_id,
                "accepted": False, "reply": "refused",
                "reason": "shared label refused by endpoint policy",
            })
            return {"accepted": False, "reply": "refused", "infra": False,
                    "reason": "shared label refused by endpoint policy"}

        if mode == "refuse":
            self.disk.write(self._label_path(label_id), {
                "label_id": label_id, "box_id": box_id,
                "accepted": False, "reply": "refused", "reason": "mode refuse",
            })
            return {"accepted": False, "reply": "refused", "infra": False,
                    "reason": "mode refuse"}

        if mode == "tls_error":
            # Nothing was consumed; the call died before the label was eaten.
            self.disk.write(self._label_path(label_id), {
                "label_id": label_id, "box_id": box_id,
                "accepted": False, "reply": "transport_error",
                "reason": "endpoint died before consuming label",
            })
            return {"accepted": False, "reply": "transport_error", "infra": True,
                    "reason": "endpoint died before consuming label"}

        # modes ok / lose: endpoint really consumes the label first.
        accepted = True
        self.disk.write(self._label_path(label_id), {
            "label_id": label_id, "box_id": box_id, "accepted": accepted,
            "reply": "lost" if mode == "lose" else "ok",
            "reason": "reply lost in transport" if mode == "lose" else "",
        })
        if mode == "lose":
            return {"accepted": True, "reply": "lost", "infra": True,
                    "reason": "label consumed; reply lost in transport"}
        return {"accepted": True, "reply": "ok", "infra": False, "reason": ""}

    # ------------------------------------------------- explicit queries / closure
    def set_responsive(self, responsive: bool) -> None:
        self.responsive = responsive

    def query(self, label_id: str) -> dict:
        """Explicit status query.  A non-responsive endpoint yields timeout,
        which per R11 proves nothing."""
        if not self.responsive:
            return {"responds": False, "reply": "timeout",
                    "consumed": None, "closed_unused": None}
        rec = self.label_record(label_id)
        if not rec:
            return {"responds": True, "reply": "unknown_label",
                    "consumed": False, "closed_unused": False}
        return {
            "responds": True,
            "reply": "status",
            "consumed": bool(rec.get("accepted")),
            "closed_unused": bool(rec.get("closed_unused", False)),
        }

    def close_unused(self, label_id: str) -> dict:
        """旧端明确关闭旧标签且没发 -> ACT evidence.  Refuses if consumed."""
        rec = self.label_record(label_id)
        if rec and rec.get("accepted"):
            return {"closed": False, "reply": "label_already_consumed"}
        self.disk.write(self._label_path(label_id), {
            "label_id": label_id,
            "box_id": (rec or {}).get("box_id"),
            "accepted": False,
            "reply": "closed_unused",
            "closed_unused": True,
            "reason": "old endpoint explicitly closed the label, never consumed",
        })
        return {"closed": True, "reply": "closed_unused"}
