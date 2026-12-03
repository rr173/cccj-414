"""The order case: weighing, correction, label/receipt rule order, convergence.

Rules implemented (numbered like the spec):

R1  每个订单全部袋验重合格才能发.
R2  称台 A/B independent, weight must be integer in [low_g, high_g].
R3  称台可以离线写结果; those results only count after replay.
R4  工位本机缓存 + packing version.
R5  提交寄出 has an external receipt endpoint that can accept a label and lose
    the reply.
R6  质检员在提交时可更正一袋的重量或要求替换该袋.
R7  若原包未实际发 -> 新版(第一版)合格后才能第一次发.
R8  若原包已发 -> 保留实际发出版本, 记录补寄需求; 补寄须替换袋验合格 AND
    寄出回执后才能结案.
R9  更正被接受后立即向值班员标明旧包 已发/未发/待核.
R10 同一订单不得既首次发新版又收到旧包实际发出的有效回执; 无关订单不受阻.
R11 任何占用旧标签是否已用过都不能仅按超时推断.
R12 若旧端明确关闭旧标签且没发, 新版可以用自己的新标签.
R13 补寄盖在实际原包和损坏袋上, 每个原包/损坏袋最多一张补寄标签.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from .clock import Clock, IdAllocator
from .cubby import PackingCubby
from .ledger import Ledger, Reconciler
from .labels import LabelPool
from .model import (
    ALERT_OLD_SHIPPED, ALERT_OLD_UNSHIPPED, ALERT_OLD_VERIFY,
    B_AWAITING_WEIGH, B_BLOCKED_OLD_UNKNOWN, B_CONFIRMED, B_DISPATCHING,
    B_DRAFT, B_RECEIPT_LOST, B_SHIPPED_UNACKED, B_VOID_UNSHIPPED,
    Bag, BoxVersion, Correction, DispatchResult, OrderRecord, Receipt,
    S_CANCELLED, S_CLOSED, S_DRAFT, S_HOLD_VERIFY, S_READY,
    S_REPLACE_PENDING, S_REWEIGH_PENDING, S_SUPPLEMENT_READY,
    EVIDENCE_ACT, EVIDENCE_NONE, EVIDENCE_RECEIPT_OK, EVIDENCE_RECEIPT_TRANSPORT,
    EVIDENCE_TIMEOUT, LABEL_DISTINCT, LABEL_SHARES, SupplementalNeed, to_jsonable,
)
from .receipt import ReceiptEndpoint
from .state import Snapshot
from .stations import WeighTwin
from .supplement import SupplementTracker
from .loan import LoanDesk, LoanConflict


class Conflict(Exception):
    """A requested operation would violate an ordering rule.  Nothing is written."""


class Sandbox:
    def __init__(self, root: str, *, low_g: int = 95, high_g: int = 105,
                 endpoint_default_mode: str = "ok", tick_seconds: int = 1):
        self.clock = Clock(step_seconds=tick_seconds)
        self.ids = IdAllocator()
        self.orders: Dict[str, OrderRecord] = {}
        self.boxes: Dict[str, BoxVersion] = {}
        self.corrections: Dict[str, Correction] = {}
        self.receipts: Dict[str, List[Receipt]] = {}
        self.needs: Dict[str, SupplementalNeed] = {}
        self.alerts: List[dict] = []
        self.dispatches: Dict[str, List[DispatchResult]] = {}
        self.readings_out: List[dict] = []

        from .stations import WeighStation
        self.twin = WeighTwin(
            WeighStation("A", f"{root}/station_A", self.clock, self.ids, low_g, high_g),
            WeighStation("B", f"{root}/station_B", self.clock, self.ids, low_g, high_g),
        )
        self.cubby = PackingCubby(f"{root}/cubby", self.clock, self.ids)
        self.labels = LabelPool(self.ids, "LBL")
        self.width_labels = LabelPool(self.ids, "WLB")
        self.endpoint = ReceiptEndpoint(f"{root}/receipt_endpoint",
                                        default_mode=endpoint_default_mode)
        self.old_endpoint = ReceiptEndpoint(f"{root}/old_endpoint", default_mode="ok")
        self.ledger = Ledger(self.clock)
        self.reconciler = Reconciler(self.clock)
        # Physical layout specs every workbench starts with:
        #   v1: 单层 6 袋 | v2: 双层 6 袋 | v3: 大箱 8 袋
        self.cubby.register_version(1, 6)
        self.cubby.register_version(2, 6)
        self.cubby.register_version(3, 8)
        self.supplements = SupplementTracker(self.ids, self.clock, self.labels)
        # 展务库: 到库后的借展周转 (独立磁盘, 自带并发锁与请求号幂等).
        self.loan_desk = LoanDesk(root, self.clock)
        self._target_labels: Dict[Tuple[str, str], str] = {}
        # Labels already held by the OLD (legacy) carrier endpoint, e.g. when an
        # imported parcel is taken over mid-flight.
        self._legacy_labels: set = set()
        self.next_endpoint_box_id = 9000

    # ============================================================ setup
    def create_order(self, order_id: str, bags: List[Tuple[str, int]],
                     low_g: int = 95, high_g: int = 105) -> OrderRecord:
        if order_id in self.orders:
            raise Conflict(f"order {order_id} already exists")
        rec = OrderRecord(order_id=order_id, low_g=low_g, high_g=high_g)
        for bag_id, grams in bags:
            bag = Bag(bag_id=bag_id, order_id=order_id, declared_g=int(grams))
            rec.bags[bag_id] = bag
            rec.effective_g[bag_id] = int(grams)
            self.twin.remember_bag_all(bag)
            self.cubby.cache_bag(bag)
        self.orders[order_id] = rec
        self.ledger.append("order_created", {
            "order_id": order_id,
            "bags": [{"bag_id": b.bag_id, "declared_g": b.declared_g} for b in rec.bags.values()],
            "interval_g": [low_g, high_g],
        })
        return rec

    def set_packing_version(self, version: int, max_bags: int) -> None:
        self.cubby.register_version(version, max_bags)

    # ============================================================ weighing
    def weigh(self, order_id: str, bag_id: str, station_id: str, grams: int) -> dict:
        order = self._order(order_id)
        if bag_id not in order.bags:
            raise Conflict(f"bag {bag_id} is not in order {order_id}")
        st = self.twin.station(station_id)
        seq = len(st.readings()) + 1
        at = self.clock.tick()
        reading = st.weigh(bag_id, grams, seq=seq, at=at)
        self.readings_out.append(to_jsonable(reading))
        self.ledger.append("weigh", {
            "order_id": order_id, "bag_id": bag_id, "station": station_id,
            "reading_id": reading.reading_id, "grams": reading.grams,
            "qualified": reading.qualified, "recorded": reading.recorded,
            "verdict": reading.verdict,
        })
        self._recompute_order_state(order)
        return to_jsonable(reading)

    def confirm_weigh(self, order_id: str, bag_id: str, station_id: str,
                      grams: int) -> dict:
        """Re-weigh and, if it disagrees with any prior reading, append a new
        reading (which becomes the authoritative one).  A confirmation can
        never silently reuse a stale qualifying reading from *another* bag."""
        return self.weigh(order_id, bag_id, station_id, grams)

    def station_offline(self, station_id: str) -> None:
        self.twin.station(station_id).go_offline()
        self.ledger.append("station_offline", {"station": station_id})

    def station_online(self, station_id: str) -> None:
        self.twin.station(station_id).go_online()
        self.ledger.append("station_online", {"station": station_id})

    def replay_station(self, order_id: str, station_id: str) -> List[dict]:
        order = self._order(order_id)
        surfaced = self.twin.replay(station_id)
        for r in surfaced:
            self.readings_out.append(to_jsonable(r))
            self.ledger.append("reading_replayed", {
                "order_id": order_id, "station": station_id,
                "reading_id": r.reading_id, "bag_id": r.bag_id,
                "grams": r.grams, "qualified": r.qualified,
            })
        self._recompute_order_state(order)
        return [to_jsonable(r) for r in surfaced]

    def effective_weight_ok(self, order: OrderRecord, bag_id: str) -> Optional[bool]:
        # A replacement piece is a DIFFERENT physical bag: only readings taken
        # after the correction count.  Prior qualifying readings are stale.
        since = None
        marks = []
        if self.order_requires_replacement_of(order, bag_id):
            marks.append(order.replacement_since.get(bag_id)
                         or order.correction_at.get(bag_id))
        if bag_id in order.reweigh_after:
            marks.append(order.reweigh_after[bag_id])
        marks = [m for m in marks if m]
        if marks:
            since = max(marks)
        readings = self.twin.surfaced_for(bag_id, since=since)
        if not readings:
            return None
        newest = readings[0]
        return bool(newest.qualified)

    def _recompute_order_state(self, order: OrderRecord) -> None:
        def all_ok() -> bool:
            for bid in order.bags:
                if self.effective_weight_ok(order, bid) is not True:
                    return False
            return True

        if order.state in (S_CLOSED, S_CANCELLED, S_REPLACE_PENDING,
                           S_SUPPLEMENT_READY, S_HOLD_VERIFY):
            # Post-shipment states are owned by the shipping flow; a new weigh
            # must never demote them back to "ready".
            return
        if order.state == S_REWEIGH_PENDING:
            if all_ok():
                order.state = self._derive_business_state(order)
                self.ledger.append("order_state", {
                    "order_id": order.order_id, "state": order.state,
                    "first_shipment_box_id": order.first_shipment_box_id,
                })
            return
        if all_ok():
            if order.state != S_READY:
                order.state = S_READY
                self.ledger.append("order_ready", {"order_id": order.order_id})
        else:
            order.state = S_DRAFT

    # ============================================================ packing & dispatch
    def build_box(self, order_id: str, packing_version: int = 1,
                  label_share: str = LABEL_SHARES,
                  role: str = "first",
                  replaced_box_id: Optional[str] = None,
                  damaged_bag_ids: Optional[List[str]] = None) -> BoxVersion:
        order = self._order(order_id)
        self._recompute_order_state(order)
        blocked = (S_CLOSED, S_CANCELLED, S_HOLD_VERIFY)
        if role != "supplement":
            blocked = blocked + (S_REPLACE_PENDING, S_SUPPLEMENT_READY,
                                 S_REPLACE_PENDING)
        if order.state in blocked:
            raise Conflict(f"order {order_id} is {order.state}; cannot build a {role} box")
        if role == "revision":
            old = self.boxes.get(order.current_box_id)
            if old is not None and old.label_usage_unknown():
                raise Conflict(
                    f"old box {old.box_id} label usage is unknown; a revision may not "
                    "be first-shipped until the old label is proven unused (R11)"
                )
            if old is not None and old.actually_shipped:
                raise Conflict(
                    f"old box {old.box_id} really shipped; record a supplement instead"
                )
        if role == "first" and order.first_shipment_box_id:
            raise Conflict("first shipment already exists for this order")
        if role == "supplement":
            if not order.first_shipment_box_id:
                raise Conflict("supplemental box requires an already-shipped first box")
        box_id = self.ids.next("BOX")
        bags = [order.bags[b] for b in order.bags]
        box = self.cubby.pack(order_id, packing_version, bags, box_id,
                              replaced_box_id=replaced_box_id,
                              damaged_bag_ids=damaged_bag_ids,
                              label_share=label_share)
        box.version = len(order.box_ids) + 1
        box.packing_version = int(packing_version)
        box.bag_ids = [b.bag_id for b in bags]
        # Every box gets its own label AT BUILD time.  A reused/occupied old
        # label is never inherited.
        box.label_id = self._label_for(box, share=label_share)
        box.role = role
        box.state = B_AWAITING_WEIGH
        box.label_usage_unknown_flag = False
        box.label_evidence = EVIDENCE_NONE
        self.boxes[box_id] = box
        order.box_ids.append(box_id)
        order.current_box_id = box_id
        if role == "supplement":
            order.resolving_old_box_id = replaced_box_id
        self.ledger.append("box_built", {
            "order_id": order_id, "box_id": box_id, "role": role,
            "packing_version": packing_version, "label_share": label_share,
            "replaced_box_id": replaced_box_id,
            "damaged_bag_ids": damaged_bag_ids or [],
        })
        return box

    # ============================================================ helpers
    def _order(self, order_id: str) -> OrderRecord:
        if order_id not in self.orders:
            raise Conflict(f"unknown order {order_id}")
        return self.orders[order_id]

    def _box(self, box_id: str) -> BoxVersion:
        if box_id not in self.boxes:
            raise Conflict(f"unknown box {box_id}")
        return self.boxes[box_id]

    def _endpoint_for_label(self, label_id: str) -> Optional[ReceiptEndpoint]:
        """Find the endpoint that actually holds a label record."""
        if self.endpoint.label_record(label_id) is not None:
            return self.endpoint
        if self.old_endpoint.label_record(label_id) is not None:
            return self.old_endpoint
        if label_id in self._legacy_labels:
            return self.old_endpoint
        return None

    def adopt_legacy_label(self, label_id: str, box_id: str) -> None:
        """Mark a label as already handed to the old carrier endpoint."""
        box = self.boxes.get(box_id)
        if box is not None:
            box.label_id = label_id
            box.dispatched_label_id = label_id
            box.label_usage_unknown_flag = True
            box.label_evidence = EVIDENCE_NONE
            if box.state in (B_AWAITING_WEIGH, B_DRAFT):
                box.state = B_BLOCKED_OLD_UNKNOWN
        self._legacy_labels.add(label_id)
        self.labels.issued.setdefault(label_id, {
            "label_id": label_id, "purpose": "legacy", "box_id": box_id,
            "share": LABEL_SHARES, "handed_to_endpoint": True, "handed_box_id": box_id,
        })
        self.labels.issued[label_id]["handed_to_endpoint"] = True
        self.labels.issued[label_id]["handed_box_id"] = box_id

    def _label_on_target(self, target: str, key: str) -> Optional[str]:
        return self._target_labels.get((target, key))

    def _label_for(self, box: BoxVersion, share: Optional[str] = None) -> str:
        share = share or box.label_share
        pool = self.labels if share == LABEL_SHARES else self.width_labels
        label = pool.issue(purpose=f"box:{box.box_id}", box_id=box.box_id, share=share)
        box.label_id = label
        box.label_share = share
        return label

    def _new_label(self, purpose: str) -> str:
        return self.labels.issue(purpose=purpose)

    def _label_record(self, label_id: str) -> dict:
        rec = self.labels.issued.get(label_id)
        if rec:
            return rec
        return self.width_labels.issued.get(label_id, {})

    def _all_qualified(self, order: OrderRecord) -> bool:
        return all(self.effective_weight_ok(order, bid) is True for bid in order.bags)

    # ============================================================ old-box assessment
    def assess_old_box(self, box: BoxVersion) -> dict:
        """已发 / 未发 / 待核 — determined only from hard evidence.

        Local fact "never handed to endpoint" counts as 未发.
        A valid receipt or endpoint disk consumed=True counts as 已发.
        Explicit endpoint closure (closed_unused) counts as 未发.
        Timeout / lost reply / no probe counts as 待核 (unknown).
        """
        status = ALERT_OLD_VERIFY
        evidence = EVIDENCE_NONE
        unknown = True
        if not box.dispatched_label_id:
            # Built but never submitted: the label has never left the bench.
            return {"status": ALERT_OLD_UNSHIPPED, "evidence": EVIDENCE_ACT,
                    "unknown": False, "detail": "label never handed to any endpoint"}
        label = box.dispatched_label_id or box.label_id
        recs = [r for r in self.receipts.get(box.box_id, []) if r.is_valid_proof]
        if recs and (recs[0].label_id == label):
            return {"status": ALERT_OLD_SHIPPED, "evidence": EVIDENCE_RECEIPT_OK,
                    "unknown": False, "detail": f"valid receipt {recs[0].receipt_id}"}
        if box.state == B_CONFIRMED:
            return {"status": ALERT_OLD_SHIPPED, "evidence": EVIDENCE_RECEIPT_OK,
                    "unknown": False, "detail": "box confirmed"}
        # NOTE: the endpoint's own disk is NOT consulted here.  Reading it is a
        # deliberate out-of-band reconcile (sync_receipt_status), not an
        # observation the workbench may assume it can make.
        if box.label_evidence == EVIDENCE_ACT and box.actually_shipped is False:
            return {"status": ALERT_OLD_UNSHIPPED, "evidence": EVIDENCE_ACT,
                    "unknown": False, "detail": "endpoint explicitly closed label as unused"}
        if box.label_evidence == EVIDENCE_RECEIPT_TRANSPORT and box.actually_shipped is False:
            return {"status": ALERT_OLD_UNSHIPPED,
                    "evidence": EVIDENCE_RECEIPT_TRANSPORT, "unknown": False,
                    "detail": "dispatch call failed before the label was consumed"}
        if box.label_evidence == EVIDENCE_RECEIPT_TRANSPORT and box.actually_shipped is True:
            return {"status": ALERT_OLD_SHIPPED,
                    "evidence": EVIDENCE_RECEIPT_TRANSPORT, "unknown": False,
                    "detail": "endpoint confirmed consumption out-of-band; no reply yet"}
        if box.state == B_SHIPPED_UNACKED:
            return {"status": ALERT_OLD_SHIPPED,
                    "evidence": EVIDENCE_RECEIPT_TRANSPORT, "unknown": False,
                    "detail": "endpoint confirmed consumption out-of-band; no reply yet"}
        if box.label_evidence == EVIDENCE_TIMEOUT:
            return {"status": ALERT_OLD_VERIFY, "evidence": EVIDENCE_TIMEOUT,
                    "unknown": True, "detail": "only a timeout is known; timeout proves nothing"}
        return {"status": status, "evidence": evidence, "unknown": unknown,
                "detail": "label may or may not have been consumed"}

    def probe_label(self, box_id: str, label_id: Optional[str] = None) -> dict:
        """Ask the endpoint that holds the label.  Records evidence; never
        upgrades a timeout into proof (R11)."""
        box = self._box(box_id)
        label = label_id or box.dispatched_label_id or box.label_id
        if label is None:
            raise Conflict(f"box {box_id} has no label")
        target = self._endpoint_for_label(label)
        if target is None:
            raise Conflict(f"label {label} is not held by any receipt endpoint")
        result = target.query(label)
        at = self.clock.tick()
        box.label_usage_unknown_flag = True
        if not result.get("responds"):
            box.label_evidence = EVIDENCE_TIMEOUT
            box.state = B_BLOCKED_OLD_UNKNOWN if box.state in (B_AWAITING_WEIGH, B_DISPATCHING) else box.state
            self.ledger.append("label_probe_timeout", {
                "order_id": box.order_id, "box_id": box.box_id, "label_id": label,
                "at": at, "proves_unused": False,
            })
            return {"label_id": label, "outcome": "timeout", "proves_unused": False,
                    "status": ALERT_OLD_VERIFY, "at": at}
        if result.get("consumed") is True:
            box.label_evidence = EVIDENCE_RECEIPT_TRANSPORT
            box.label_usage_unknown_flag = False
            box.actually_shipped = True
            if box.state in (B_AWAITING_WEIGH, B_DISPATCHING, B_BLOCKED_OLD_UNKNOWN):
                box.state = B_RECEIPT_LOST
            self._record_receipt(box, label, accepted=True, reply="status_consumed",
                                 reason="endpoint disk confirms label consumed")
            self.ledger.append("label_probe_consumed", {
                "order_id": box.order_id, "box_id": box.box_id, "label_id": label,
                "at": at, "proves_unused": False,
            })
            self._refresh_after_probe(box)
            return {"label_id": label, "outcome": "consumed", "proves_unused": False,
                    "status": ALERT_OLD_SHIPPED, "at": at}
        if result.get("consumed") is False and (result.get("closed_unused") or result.get("reply") == "unknown_label"):
            box.label_evidence = EVIDENCE_ACT
            box.label_usage_unknown_flag = False
            box.actually_shipped = False
            box.state = B_VOID_UNSHIPPED
            self._release_pending_for_unshipped(self._order(box.order_id), box)
            self.ledger.append("label_probe_unused", {
                "order_id": box.order_id, "box_id": box.box_id, "label_id": label,
                "at": at, "proves_unused": True,
                "endpoint_reply": result.get("reply"),
            })
            self._refresh_after_probe(box)
            return {"label_id": label, "outcome": "unused", "proves_unused": True,
                    "status": ALERT_OLD_UNSHIPPED, "at": at}
        # consumed=False but not explicitly closed: still unknown.
        box.label_evidence = EVIDENCE_NONE
        box.label_usage_unknown_flag = True
        self.ledger.append("label_probe_inconclusive", {
            "order_id": box.order_id, "box_id": box.box_id, "label_id": label,
            "at": at, "proves_unused": False,
        })
        return {"label_id": label, "outcome": "inconclusive", "proves_unused": False,
                "status": ALERT_OLD_VERIFY, "at": at}

    def close_old_label(self, box_id: str) -> dict:
        """旧端明确关闭旧标签且没发 (R12).  Only valid if not consumed."""
        box = self._box(box_id)
        label = box.dispatched_label_id or box.label_id
        if label is None:
            raise Conflict(f"box {box_id} has no label")
        target = self._endpoint_for_label(label) or self.endpoint
        result = target.close_unused(label)
        at = self.clock.tick()
        self.ledger.append("old_label_closed", {
            "order_id": box.order_id, "box_id": box.box_id,
            "label_id": label, "closed": result["closed"],
            "reply": result["reply"], "at": at,
        })
        if result["closed"]:
            box.label_usage_unknown_flag = False
            box.label_evidence = EVIDENCE_ACT
            box.actually_shipped = False
            box.state = B_VOID_UNSHIPPED
            self._release_pending_for_unshipped(self._order(box.order_id), box)
            self._refresh_after_probe(
                box, reason="旧端明确关闭旧标签且未使用（旧包未发）")
        return {"label_id": label, "closed": result["closed"], "reply": result["reply"],
                "at": at}

    def _refresh_after_probe(self, box: BoxVersion, reason: str = "probe") -> None:
        order = self._order(box.order_id)
        self._emit_old_box_alert(order, box, reason=reason)
        order.state = self._derive_business_state(order)

    def _record_receipt(self, box: BoxVersion, label_id: str, *, accepted: Optional[bool],
                        reply: str, reason: str = "", receipt_id: Optional[str] = None) -> Receipt:
        rid = receipt_id or self.ids.next("rcpt")
        rec = Receipt(receipt_id=rid, box_id=box.box_id, label_id=label_id,
                      accepted=bool(accepted), reply=reply, reason=reason,
                      at=self.clock.tick())
        self.receipts.setdefault(box.box_id, []).append(rec)
        return rec

    # ============================================================ dispatch
    def submit_dispatch(self, order_id: str, box_id: str,
                        mode: Optional[str] = None,
                        label_id: Optional[str] = None) -> DispatchResult:
        """提交寄出: hand the box's label to the external receipt endpoint.

        Ordering gates (all checked before any endpoint call):
          * every bag qualified (R1)
          * box version is the allowed one (R7/R8)
          * old label usage resolved when this is not the first shipment (R11/R12)
        """
        order = self._order(order_id)
        box = self._box(box_id)
        if box.order_id != order_id:
            raise Conflict(f"box {box_id} does not belong to order {order_id}")
        if box.state in (B_CONFIRMED, B_RECEIPT_LOST, B_SHIPPED_UNACKED):
            raise Conflict(f"box {box_id} is already {box.state}")
        if box.state == B_DISPATCHING:
            raise Conflict(f"box {box_id} has an in-flight dispatch; reconcile it first")
        if box.state == B_VOID_UNSHIPPED:
            raise Conflict(
                f"box {box_id} is void (never dispatched / superseded); "
                "build a new version and first-ship that one"
            )
        if not self._all_qualified(order):
            raise Conflict("not all bags have surfaced qualifying weights; dispatch refused")
        # A supplement exists to fix a specific physical defect: dispatching it
        # while the parcel's complement is still unqualified would ship junk.
        if box.role == "supplement":
            for bid in order.bags:
                if bid in order.damaged_bag_ids:
                    continue
                if self.effective_weight_ok(order, bid) is not True:
                    raise Conflict(
                        f"bag {bid} is not qualified; supplemental parcel must contain "
                        "only qualified bags")

        # If no first shipment exists yet, ANY already-submitted handover
        # (even one with an unknown outcome) is the "old box".
        first_box = (self.boxes.get(order.first_shipment_box_id)
                     if order.first_shipment_box_id else None)
        if first_box is None:
            submitted = [self.boxes[b] for b in order.box_ids
                         if self.boxes[b].dispatched_label_id]
            if submitted:
                first_box = submitted[0]

        # Rule R8/R11: a supplement may only start once the old parcel is
        # proven shipped; and dispatch only after the damaged bag's own
        # replacement qualified.  Rule R7: a revision may only ship as the FIRST
        # shipment when the old box is proven unshipped.
        if box.role == "supplement":
            if first_box is None:
                raise Conflict("supplemental dispatch without a shipped original")
            origin = self.boxes.get(box.replaced_box_id) if box.replaced_box_id else first_box
            if origin is None:
                raise Conflict("supplement has no identifiable original parcel")
            if origin.label_usage_unknown() or not origin.actually_shipped:
                raise Conflict("original parcel is not proven shipped; supplement refused")
            # Any *other* box in this order whose handover is still unknown
            # also blocks us: its label may yet turn out to have shipped, which
            # would make this parcel a duplicate.
            for other in order.box_ids:
                ob = self.boxes[other]
                if ob.box_id != box.box_id and ob.label_usage_unknown() and ob.dispatched_label_id:
                    raise Conflict(
                        f"box {ob.box_id} handover outcome unknown; supplement blocked"
                    )
            need = self._need_for_box(box)
            if need is None or not need.replacement_qualified:
                raise Conflict("replacement bag has not qualified; supplement dispatch refused")
        elif box.role == "revision":
            if first_box is not None and first_box.actually_shipped:
                raise Conflict(
                    "old box is shipped; a revision may not be first-shipped "
                    "(record a supplement instead)"
                )
            if first_box is not None and first_box.label_usage_unknown():
                raise Conflict("old box label usage unknown; first shipment pending verification (R11)")
        else:  # first
            if first_box is not None:
                raise Conflict("a first-version box already exists for this order")

        # Duplicate-defence: if any valid receipt already proves this order
        # shipped, a NEW first shipment would violate R10.
        if box.role != "supplement" and self._order_has_valid_shipment_proof(order):
            raise Conflict("order already has a valid shipment receipt; duplicate first dispatch refused")

        label = label_id or box.label_id
        if label is None:
            # New boxes never inherit the old box's label (occupied labels are
            # single-use; R12 requires the new version to carry its own label).
            share = box.label_share
            label = self._label_for(box, share=share)
        rec_meta = self._label_record(label)
        if not rec_meta:
            raise Conflict(f"label {label} not issued by this workbench")
        if rec_meta.get("handed_to_endpoint"):
            raise Conflict(f"label {label} already handed to the endpoint; labels are single-use")
        for other in self.boxes.values():
            if other.box_id != box_id and other.label_id == label and other.actually_shipped is not False:
                raise Conflict(f"label {label} is attached to box {other.box_id}; cannot reuse")

        # Never reuse a label of a box whose usage is unknown.
        if self._label_unknown_elsewhere(order, label, box):
            raise Conflict(f"label {label} usage is unknown; cannot reuse (R11)")

        endpoint = (self.old_endpoint if label in self._legacy_labels
                    else self.endpoint)
        box.state = B_DISPATCHING
        box.dispatched_label_id = label
        rec_meta and self._mark_handed(label, box_id)
        at = self.clock.tick()
        result = endpoint.receive(label, box_id, rec_meta.get("share", LABEL_SHARES), mode=mode)
        rec = self._record_receipt(box, label, accepted=result.get("accepted", False),
                                   reply=result.get("reply", ""),
                                   reason=result.get("reason", ""))
        dr = DispatchResult(
            ok=bool(result.get("accepted")) and result.get("reply") == "ok",
            box_id=box_id, label_id=label,
            accepted=result.get("accepted"), reply=result.get("reply"),
            actual_shipped=result.get("accepted"),
            proof=bool(result.get("accepted")) and result.get("reply") == "ok",
            reason=result.get("reason", ""), at=at,
        )
        self.dispatches.setdefault(box_id, []).append(dr)

        if result.get("reply") == "ok":
            box.state = B_CONFIRMED
            box.actually_shipped = True
            box.ship_confirmed_by_receipt = True
            box.label_usage_unknown_flag = False
            box.label_evidence = EVIDENCE_RECEIPT_OK
            if box.role == "first" or (box.role == "revision" and order.first_shipment_box_id is None):
                order.first_shipment_box_id = box_id
            self._settle_after_confirmed(box, order, dr)
        elif result.get("reply") == "lost":
            # Handed over, reply lost: outcome UNKNOWN.  Never record
            # accepted=True locally — only the endpoint disk knows.  No proof,
            # no inferred first shipment; block all further dispatches.
            box.state = B_RECEIPT_LOST
            box.actually_shipped = None
            box.label_usage_unknown_flag = True
            box.label_evidence = EVIDENCE_NONE
            self.receipts[box.box_id][-1].accepted = None
            order.hold_reason = (
                f"box {box_id} handover outcome unknown (reply lost); "
                "probe or close the endpoint label before any dispatch"
            )
            order.state = S_HOLD_VERIFY
        elif result.get("reply") == "transport_error":
            box.state = B_VOID_UNSHIPPED
            box.actually_shipped = False
            box.label_usage_unknown_flag = False
            box.label_evidence = EVIDENCE_RECEIPT_TRANSPORT
        else:  # refused
            box.state = B_VOID_UNSHIPPED
            box.actually_shipped = False
            box.label_usage_unknown_flag = False
        self.ledger.append("dispatch_attempt", {
            "order_id": order_id, "box_id": box_id, "label_id": label,
            "role": box.role, "mode": mode,
            "accepted": result.get("accepted"), "reply": result.get("reply"),
            "actual_shipped": box.actually_shipped, "proof": dr.proof, "at": at,
        })
        if box.role == "supplement" and result.get("reply") == "ok":
            for need in self._needs_for_box(box):
                need.replacement_receipt = rec.receipt_id
        return dr

    def _mark_handed(self, label_id: str, box_id: str) -> None:
        for pool in (self.labels, self.width_labels):
            if label_id in pool.issued:
                pool.mark_handed(label_id, box_id)
                return

    def _label_unknown_elsewhere(self, order: OrderRecord, label: str,
                                 box: BoxVersion) -> bool:
        for bid in order.box_ids:
            other = self.boxes[bid]
            if other.box_id == box.box_id:
                continue
            if other.label_id == label and other.label_usage_unknown():
                return True
        return False

    def _order_has_valid_shipment_proof(self, order: OrderRecord) -> bool:
        for box_id in order.box_ids:
            for r in self.receipts.get(box_id, []):
                if r.is_valid_proof and r.accepted:
                    return True
        return False

    # ============================================================ corrections
    def accept_correction(self, order_id: str, bag_id: str, *,
                          kind: str, new_grams: Optional[int] = None,
                          damaged: bool = False,
                          at_dispatch: bool = True) -> dict:
        """质检员更正.  Accepted immediately; ALWAYS emits the R9 alert.

        kind='weight'   -> corrected effective weight; reweigh required.
        kind='replace'  -> bag is damaged; a replacement piece is required.

        The correction never mutates the already-built box.  It decides which
        *branch* the order converges into:
          old box 未发 -> revision (version+1) may be first-shipped
          old box 已发 -> keep shipped version; open supplemental need
          old box 待核 -> HOLD; no dispatch until evidence resolves
        """
        order = self._order(order_id)
        if bag_id not in order.bags:
            raise Conflict(f"bag {bag_id} is not in order {order_id}")
        if kind not in ("weight", "replace"):
            raise Conflict("kind must be weight or replace")
        if kind == "weight" and new_grams is None:
            raise Conflict("weight correction requires new_grams")

        old_box = self.boxes.get(order.current_box_id) if order.current_box_id else None
        old_status = self.assess_old_box(old_box) if old_box else {
            "status": ALERT_OLD_UNSHIPPED, "evidence": EVIDENCE_NONE,
            "unknown": False, "detail": "no box submitted yet",
        }
        if bag_id in order.damaged_bag_ids and kind == "replace":
            raise Conflict(f"bag {bag_id} is already marked damaged in this case")

        bag = order.bags[bag_id]
        old_g = int(order.effective_g.get(bag_id, bag.declared_g))
        corr_id = self.ids.next("COR")
        corr = Correction(
            correction_id=corr_id, order_id=order_id, bag_id=bag_id, kind=kind,
            old_grams=old_g,
            new_grams=int(new_grams) if new_grams is not None else None,
            reported_damaged=bool(damaged or kind == "replace"),
            accepted=True,
            requires_replacement=(kind == "replace"),
        )
        self.corrections[corr_id] = corr
        order.correction_ids.append(corr_id)
        order.correction_at[bag_id] = self.clock.tick()

        if kind == "weight":
            order.effective_g[bag_id] = int(new_grams)
            order.corrected_g[bag_id] = int(new_grams)
            # The corrected weight must be demonstrated by a NEW weighing of
            # this bag after the correction; a stale in-range reading cannot
            # qualify it.
            order.reweigh_after[bag_id] = self.clock.peek()
        else:
            order.damaged_bag_ids = sorted(set(order.damaged_bag_ids + [bag_id]))
            order.replacement_for[bag_id] = old_box.box_id if old_box else ""
            order.bags[bag_id] = Bag(
                bag_id=bag.bag_id, order_id=bag.order_id,
                declared_g=bag.declared_g, damage_reported=True,
                description=(bag.description or "") + " [damaged]",
            )
            # The replacement piece must be freshly weighed after this point.
            order.replacement_since[bag_id] = self.clock.peek()

        self.ledger.append("correction_accepted", {
            "order_id": order_id, "correction_id": corr_id, "bag_id": bag_id,
            "kind": kind, "old_grams": old_g, "new_grams": corr.new_grams,
            "requires_replacement": corr.requires_replacement,
            "old_box_id": old_box.box_id if old_box else None,
            "old_box_status": old_status["status"],
            "evidence": old_status["evidence"],
            "at_dispatch": at_dispatch,
            "at": self.clock.tick(),
        })

        # R9: immediate alert describing the OLD box to the duty officer.
        self._emit_old_box_alert(order, old_box, reason="correction accepted")

        # A correction on a box that was never submitted voids that layout:
        # its packing version may no longer represent the corrected order.
        if old_box is not None and old_status["status"] == ALERT_OLD_UNSHIPPED \
                and old_box.state in (B_AWAITING_WEIGH, B_DRAFT):
            old_box.state = B_VOID_UNSHIPPED
            old_box.label_usage_unknown_flag = False
            old_box.actually_shipped = False
        # Branch by old box state.
        if old_box is None:
            order.state = S_READY if self._all_qualified(order) else S_DRAFT
        elif old_status["status"] == ALERT_OLD_VERIFY:
            order.state = S_HOLD_VERIFY
            order.pending_correction_ids.append(corr_id)
            order.hold_reason = (
                f"correction {corr_id}: old box {old_box.box_id} label usage unknown; "
                "dispatch blocked until endpoint evidence resolves it"
            )
            order.hold_detail = old_status["detail"]
        elif old_status["status"] == ALERT_OLD_UNSHIPPED:
            old_box.state = B_VOID_UNSHIPPED
            old_box.label_usage_unknown_flag = False
            old_box.actually_shipped = False
            self._prepare_revision(order, old_box, corr)
        else:  # shipped
            old_box.actually_shipped = True
            old_box.label_usage_unknown_flag = False
            if old_box.state not in (B_CONFIRMED, B_RECEIPT_LOST):
                old_box.state = B_RECEIPT_LOST
            order.first_shipment_box_id = old_box.box_id
            # Only a correction that actually requires a new physical bag
            # opens a supplemental need; an in-range weight fix leaves the
            # already-shipped version intact.
            if corr.requires_replacement:
                self._open_supplement_if_needed(order, old_box, bag_id, corr)
            else:
                order.resolved_correction_ids.append(corr.correction_id)
                self.ledger.append("correction_resolved", {
                    "order_id": order.order_id, "correction_id": corr.correction_id,
                    "bag_id": bag_id, "kind": corr.kind,
                    "old_box_id": old_box.box_id,
                    "branch": "old_shipped_no_replacement",
                })
        order.state = self._derive_business_state(order)
        self.ledger.append("order_state", {
            "order_id": order_id, "state": order.state,
            "current_box_id": order.current_box_id,
            "first_shipment_box_id": order.first_shipment_box_id,
            "hold_reason": order.hold_reason,
        })
        return {
            "correction": to_jsonable(corr),
            "old_box_status": old_status,
            "order_state": order.state,
            "alert": order.alerts[-1] if order.alerts else None,
        }

    def _prepare_revision(self, order: OrderRecord, old_box: BoxVersion,
                          corr: Correction) -> None:
        """Old parcel proven unshipped: a revision (version+1) may make the
        FIRST shipment.  It must use its OWN NEW label (R12), never the presumed
        fresh old label.  Its carton is 2 (superseding the void one)."""
        if order.current_box_id != old_box.box_id:
            return
        order.corrected_g.setdefault(corr.bag_id, corr.new_grams or order.bags[corr.bag_id].declared_g)
        order.state = S_READY if self._all_qualified(order) else S_DRAFT

    def _open_supplement_if_needed(self, order: OrderRecord, old_box: BoxVersion,
                                   bag_id: str, corr: Correction) -> None:
        if corr.correction_id in order.resolved_correction_ids and any(
                n.correction_id == corr.correction_id for n in
                (self.needs[x] for x in order.supplement_need_ids)):
            return
        need = self.supplements.open_need(
            order_id=order.order_id,
            damaged_bag_id=bag_id,
            damaged_weight_g=int(order.effective_g.get(bag_id, order.bags[bag_id].declared_g)),
            origin_box_id=old_box.box_id,
            origin_shipped=True,
        )
        need.requires_replacement = corr.requires_replacement
        need.correction_id = corr.correction_id
        need.replacement_qualified = False
        self.needs[need.need_id] = need
        order.supplement_need_ids.append(need.need_id)
        # Supplemental labels go on the ACTUAL old parcel and on the damaged bag,
        # AT MOST ONE EACH (R13).  Several damaged bags on one parcel therefore
        # share that parcel's single supplemental label.
        old_parcel_label = self._label_on_target("old_parcel", old_box.box_id)
        if old_parcel_label is None:
            old_parcel_label = self.labels.issue(
                purpose=f"supplement:old_parcel:{old_box.box_id}",
                box_id=old_box.box_id, share=LABEL_SHARES)
            self._target_labels[("old_parcel", old_box.box_id)] = old_parcel_label
        bag_label = self._target_labels.get(("damaged_bag", bag_id))
        if bag_label is None:
            bag_label = self.labels.issue(
                purpose=f"supplement:damaged_bag:{bag_id}", share=LABEL_SHARES)
            self._target_labels[("damaged_bag", bag_id)] = bag_label
        self.supplements.attach_label(need.need_id, old_parcel_label, "old_parcel")
        self.supplements.attach_label(need.need_id, bag_label, "damaged_bag")
        self.ledger.append("supplement_opened", {
            "order_id": order.order_id, "need_id": need.need_id,
            "damaged_bag_id": bag_id, "origin_box_id": old_box.box_id,
            "old_parcel_label": old_parcel_label, "damaged_bag_label": bag_label,
            "requires_replacement": corr.requires_replacement,
        })

    def _emit_old_box_alert(self, order: OrderRecord, old_box: Optional[BoxVersion],
                            reason: str = "") -> dict:
        if old_box is None:
            status = {"status": ALERT_OLD_UNSHIPPED, "evidence": EVIDENCE_NONE,
                      "unknown": False, "detail": "no box submitted"}
            box_id = None
        else:
            status = self.assess_old_box(old_box)
            box_id = old_box.box_id
        label_map = {ALERT_OLD_SHIPPED: "已发",
                     ALERT_OLD_UNSHIPPED: "未发",
                     ALERT_OLD_VERIFY: "待核"}
        alert = {
            "kind": status["status"],
            "old_box_id": box_id,
            "old_state": label_map[status["status"]],
            "label_usage_unknown": bool(status["unknown"]),
            "evidence": status["evidence"],
            "detail": status["detail"],
            "reason": reason,
            "message": (
                f"旧包 {box_id or '(none)'}：{label_map[status['status']]} "
                f"(证据={status['evidence']}; {status['detail']})"
            ),
            "at": self.clock.tick(),
        }
        prior = order.alerts[-1] if order.alerts else None
        if prior and prior.get("old_box_id") == alert["old_box_id"] \
                and prior.get("kind") == alert["kind"] \
                and prior.get("evidence") == alert["evidence"]:
            return prior
        if prior and prior.get("old_box_id") == alert["old_box_id"] \
                and prior.get("kind") != alert["kind"]:
            # The verdict on the old parcel CHANGED (e.g. 待核 -> 已发/未发).
            # A duty officer must be told at once.
            alert["supersedes"] = prior.get("kind")
            self.ledger.append("duty_alert_changed", {
                "order_id": order.order_id,
                "old_box_id": alert["old_box_id"],
                "from": prior.get("old_state"), "to": alert["old_state"],
                "evidence": alert["evidence"],
            })
        self.alerts.append(alert)
        order.alerts.append(dict(alert))
        self.ledger.append("duty_alert", {
            "order_id": order.order_id, **alert,
        })
        return alert

    # ============================================================ state derivation
    def _derive_business_state(self, order: OrderRecord, receipt_lost: bool = False) -> str:
        if order.state == S_CANCELLED:
            return S_CANCELLED
        # A correction accepted while the old parcel's fate was unknown keeps
        # the case on hold until explicit endpoint evidence resolves it.
        if order.pending_correction_ids:
            return S_HOLD_VERIFY
        open_needs = [self.needs[n] for n in order.supplement_need_ids]
        open_needs = [n for n in open_needs if n.state != "closed"]
        if open_needs:
            if all(n.replacement_qualified for n in open_needs):
                return S_SUPPLEMENT_READY
            return S_REPLACE_PENDING
        if order.first_shipment_box_id:
            box = self.boxes[order.first_shipment_box_id]
            if box.state in (B_CONFIRMED, B_SHIPPED_UNACKED):
                # Physical shipment is established (transport ack or endpoint
                # status).  A missing ack is tracked separately; it does not
                # keep a fully-resolved case open.  A bag that a correction
                # changed still has to prove its new weight before closing.
                if not self._all_qualified(order):
                    return S_REWEIGH_PENDING
                return S_CLOSED
            if box.state == B_RECEIPT_LOST:
                # Handover outcome unknown: hold until evidence, never closed.
                return S_HOLD_VERIFY
        if not self._all_qualified(order):
            return S_DRAFT
        if self._has_unresolved_old_box(order):
            return S_HOLD_VERIFY
        return S_READY

    def _has_unresolved_old_box(self, order: OrderRecord) -> bool:
        for bid in order.box_ids:
            box = self.boxes[bid]
            if box.state == B_BLOCKED_OLD_UNKNOWN or (
                    box.label_usage_unknown() and box.dispatched_label_id):
                return True
        return False

    def _settle_after_confirmed(self, box: BoxVersion, order: OrderRecord,
                                dr: DispatchResult) -> None:
        if box.role == "supplement":
            rec_id = self.receipts[box.box_id][-1].receipt_id
            for need in self._needs_for_box(box):
                need.replacement_receipt = rec_id
                need.state = "closed"
                self.supplements.close(need.need_id)
                self.ledger.append("supplement_closed", {
                    "order_id": order.order_id, "need_id": need.need_id,
                    "box_id": box.box_id,
                    "replacement_qualified": need.replacement_qualified,
                    "replacement_receipt": rec_id,
                })
        if box.role == "first" or (box.role == "revision" and order.first_shipment_box_id is None):
            order.first_shipment_box_id = box.box_id
            self.ledger.append("first_shipment", {
                "order_id": order.order_id, "box_id": box.box_id,
                "label_id": box.label_id, "version": box.version,
                "proof": True,
            })
        order.state = self._derive_business_state(order)
        if (order.state != S_CLOSED and not order.supplement_need_ids
                and order.first_shipment_box_id):
            # Shipped and paid for: a clean close with no pending replacement.
            order.state = S_CLOSED
            self.ledger.append("order_closed", {
                "order_id": order.order_id,
                "first_shipment_box_id": order.first_shipment_box_id,
                "supplements": [],
            })
        if order.state == S_CLOSED:
            self.ledger.append("order_closed", {
                "order_id": order.order_id,
                "first_shipment_box_id": order.first_shipment_box_id,
                "supplements": order.supplement_need_ids,
            })

    def _needs_for_box(self, box: BoxVersion) -> List[SupplementalNeed]:
        return [self.needs[n] for n in self._order(box.order_id).supplement_need_ids
                if self.needs[n].box_id == box.box_id]

    def _need_for_box(self, box: BoxVersion) -> Optional[SupplementalNeed]:
        needs = self._needs_for_box(box)
        return needs[0] if needs else None

    # ============================================================ replacement convergence
    def build_supplement_box(self, order_id: str, need_id: str,
                             packing_version: int = 1,
                             label_share: str = LABEL_DISTINCT,
                             batch_need_ids: Optional[List[str]] = None) -> BoxVersion:
        """Build the supplemental box.  It legitimately reuses no old label;
        it gets a NEW label issued to this box."""
        order = self._order(order_id)
        need = self.needs[need_id]
        if need.order_id != order_id:
            raise Conflict("supplement need belongs to another order")
        old_box = self.boxes[need.origin_box_id]
        status = self.assess_old_box(old_box)
        if status["unknown"]:
            raise Conflict("old box label usage unknown; cannot open a supplement yet (R11)")
        if not old_box.actually_shipped:
            raise Conflict("old box was never shipped; build a revision instead of a supplement")

        covered = [need_id] + list(batch_need_ids or [])
        covered = sorted(set(covered))
        for nid in covered:
            n = self.needs[nid]
            if n.origin_box_id != old_box.box_id:
                raise Conflict("batched supplement needs must share one original parcel")
            if not n.replacement_qualified:
                raise Conflict(f"replacement bag of need {nid} has not qualified")
            if n.box_id:
                raise Conflict(f"supplement need {nid} already has box {n.box_id}")

        box = self.build_box(
            order_id, packing_version=packing_version,
            label_share=LABEL_DISTINCT, role="supplement",
            replaced_box_id=old_box.box_id,
            damaged_bag_ids=sorted(set(order.damaged_bag_ids)),
        )
        box.label_share = LABEL_DISTINCT
        box.batch_of = [self.needs[n].damaged_bag_id for n in covered]
        for nid in covered:
            self.needs[nid].box_id = box.box_id
            self.needs[nid].state = "built"
            self.needs[nid].batch_need_ids = covered
        self.ledger.append("supplement_box_built", {
            "order_id": order_id, "need_ids": covered, "box_id": box.box_id,
            "new_label": box.label_id, "origin_box_id": old_box.box_id,
            "batched_bags": box.batch_of,
        })
        order.state = self._derive_business_state(order)
        return box

    def confirm_replacement_bag(self, order_id: str, need_id: str,
                                station_id: str, grams: int) -> dict:
        """The replacement piece must produce a NEW surfaced, qualifying
        reading (dated after the correction).  Old readings never count."""
        order = self._order(order_id)
        need = self.needs[need_id]
        bag_id = need.damaged_bag_id
        since = order.replacement_since.get(bag_id)
        st = self.twin.station(station_id)
        seq = len(st.readings()) + 1
        at = self.clock.tick()
        before = {r.reading_id for r in st.readings(bag_id)}
        reading = st.weigh(bag_id, grams, seq=seq, at=at)
        self.readings_out.append(to_jsonable(reading))
        fresh = reading.reading_id not in before
        if not (fresh and reading.recorded and reading.qualified):
            self.ledger.append("replacement_weigh_rejected", {
                "order_id": order_id, "need_id": need_id, "bag_id": bag_id,
                "reading_id": reading.reading_id, "qualified": reading.qualified,
                "recorded": reading.recorded, "at": at,
            })
            return {"qualified": False, "reading": to_jsonable(reading)}
        need.replacement_qualified = True
        need.replacement_reading_id = reading.reading_id
        self.ledger.append("replacement_qualified", {
            "order_id": order_id, "need_id": need_id, "bag_id": bag_id,
            "reading_id": reading.reading_id, "grams": grams, "at": at,
        })
        order.state = self._derive_business_state(order)
        return {"qualified": True, "reading": to_jsonable(reading)}

    # ============================================================ snapshots / rebuild
    def snapshot(self) -> Snapshot:
        snap = Snapshot()
        snap.orders = {k: self._clone(o) for k, o in self.orders.items()}
        snap.boxes = {k: self._clone(b) for k, b in self.boxes.items()}
        snap.readings = list(self.readings_out)
        snap.receipts = {k: list(v) for k, v in self.receipts.items()}
        snap.endpoint_labels = {l: self.endpoint.label_record(l)
                                for l in self.endpoint.disk.list_names()
                                if l.startswith("label_")}
        snap.endpoint_labels.update({l: self.old_endpoint.label_record(l)
                                     for l in self.old_endpoint.disk.list_names()
                                     if l.startswith("label_")})
        snap.labels = {k: dict(v) for k, v in self.labels.issued.items()}
        snap.labels.update({k: dict(v) for k, v in self.width_labels.issued.items()})
        snap.corrections = {k: self._clone(v) for k, v in self.corrections.items()}
        snap.needs = {k: self._clone(v) for k, v in self.needs.items()}
        snap.alerts = [dict(a) for a in self.alerts]
        snap.dispatches = {k: list(v) for k, v in self.dispatches.items()}
        snap.ledger_entries = [to_jsonable(e) for e in self.ledger.entries]
        return snap

    @staticmethod
    def _clone(obj):
        import copy
        return copy.deepcopy(obj)

    def reconcile(self) -> Reconciliation:
        return self.reconciler.reconcile(self)

    def report(self) -> dict:
        rec = self.reconcile()
        loan = self.loan_desk.audit()
        return {
            "ok": rec.ok and loan["ok"],
            "findings": rec.findings,
            "advisories": rec.advisories,
            "per_order": rec.per_order,
            "ledger_entries": len(self.ledger.entries),
            "ledger_chain_problems": self.ledger.verify_chain(),
            "loan": loan,
        }

    # ============================================================ reconciliation actions
    def sync_receipt_status(self, box_id: str, *,
                            endpoint_reply: Optional[str] = None) -> dict:
        """Out-of-band reconcile of an unknown handover.

        This is the ONLY way an unknown becomes shipped: an explicit answer
        from the endpoint (its disk / a fresh query).  Timeouts and elapsed
        time never do.  If the endpoint confirms consumption, we record a
        status receipt (reply='status', accepted=True) — NOT a transport
        acknowledgement — so the order stays in await_receipt, never claims a
        valid receipt, and can still open supplements.
        """
        box = self._box(box_id)
        order = self._order(box.order_id)
        label = box.dispatched_label_id or box.label_id
        if label is None:
            raise Conflict(f"box {box_id} has no label")
        target = self._endpoint_for_label(label)

        if endpoint_reply is not None:
            # Injected caller answer (ops manual lookup).  Still must be ACT.
            if endpoint_reply not in ("consumed", "unused", "timeout"):
                raise Conflict("endpoint_reply must be consumed|unused|timeout")
            if endpoint_reply == "timeout":
                box.label_evidence = EVIDENCE_TIMEOUT
                box.label_usage_unknown_flag = True
                self.ledger.append("receipt_sync_timeout", {
                    "order_id": box.order_id, "box_id": box_id, "label_id": label,
                    "proves_unused": False,
                })
                order.state = S_HOLD_VERIFY
                return {"outcome": "timeout", "proves_unused": False,
                        "status": ALERT_OLD_VERIFY, "order_state": order.state}
            status = {"consumed": True} if endpoint_reply == "consumed" else {"consumed": False}
            closed_unused = endpoint_reply == "unused"
            result = {"responds": True, "consumed": status["consumed"],
                      "closed_unused": closed_unused, "reply": "manual"}
        else:
            if target is None:
                raise Conflict(f"label {label} is not held by any receipt endpoint")
            result = target.query(label)

        if not result.get("responds"):
            box.label_evidence = EVIDENCE_TIMEOUT
            box.label_usage_unknown_flag = True
            self._emit_old_box_alert(order, box, reason="sync timeout")
            order.state = S_HOLD_VERIFY
            self.ledger.append("receipt_sync_timeout", {
                "order_id": box.order_id, "box_id": box_id, "label_id": label,
                "at": self.clock.tick(), "proves_unused": False,
            })
            return {"outcome": "timeout", "proves_unused": False,
                    "status": ALERT_OLD_VERIFY, "order_state": order.state}

        if result.get("consumed") is True:
            box.actually_shipped = True
            box.label_usage_unknown_flag = False
            box.label_evidence = EVIDENCE_RECEIPT_TRANSPORT
            box.state = B_SHIPPED_UNACKED
            box.endpoint_probe = {"consumed": True, "closed_unused": False,
                                  "at": self.clock.peek()}
            self._record_receipt(box, label, accepted=True, reply="status",
                                 reason="endpoint confirms consumption; no transport ack")
            if box.role in ("first", "revision") and order.first_shipment_box_id is None:
                order.first_shipment_box_id = box.box_id
                self.ledger.append("first_shipment_observed", {
                    "order_id": order.order_id, "box_id": box.box_id,
                    "label_id": label, "proof": False,
                    "note": "physical shipment per endpoint; no receipt reply",
                })
            # The old parcel is now proven shipped: settle corrections that
            # were parked while usage was 待核.
            if box.role == "supplement":
                rec = self.receipts[box.box_id][-1]
                for need in self._needs_for_box(box):
                    if need.replacement_qualified and need.state != "closed":
                        need.replacement_receipt = rec.receipt_id
                        self.supplements.close(need.need_id)
                        self.ledger.append("supplement_closed", {
                            "order_id": order.order_id, "need_id": need.need_id,
                            "box_id": box.box_id,
                            "replacement_qualified": True,
                            "replacement_receipt": rec.receipt_id,
                            "receipt_kind": "endpoint_status",
                        })
            self._emit_old_box_alert(
                order, box, reason="回执端确认标签已被实际收下（旧包已发）")
            self._resolve_pending_corrections(order, box)
            order.state = self._derive_business_state(order)
            if order.state == S_CLOSED:
                self.ledger.append("order_closed", {
                    "order_id": order.order_id,
                    "first_shipment_box_id": order.first_shipment_box_id,
                    "supplements": order.supplement_need_ids,
                    "ship_ack_outstanding": True,
                })
            self.ledger.append("receipt_sync_consumed", {
                "order_id": box.order_id, "box_id": box_id, "label_id": label,
                "at": self.clock.tick(), "proves_unused": False,
            })
            return {"outcome": "consumed", "proves_unused": False,
                    "status": ALERT_OLD_SHIPPED, "order_state": order.state}

        if result.get("consumed") is False and result.get("closed_unused"):
            box.actually_shipped = False
            box.label_usage_unknown_flag = False
            box.label_evidence = EVIDENCE_ACT
            box.state = B_VOID_UNSHIPPED
            box.endpoint_probe = {"consumed": False, "closed_unused": True,
                                  "at": self.clock.peek()}
            self._release_pending_for_unshipped(order, box)
            self.ledger.append("receipt_sync_unused", {
                "order_id": box.order_id, "box_id": box_id, "label_id": label,
                "at": self.clock.tick(), "proves_unused": True,
            })
            self._emit_old_box_alert(order, box, reason="endpoint closed label unused")
            order.state = self._derive_business_state(order)
            return {"outcome": "unused", "proves_unused": True,
                    "status": ALERT_OLD_UNSHIPPED, "order_state": order.state}

        # Legacy unresolved label with no explicit closure: still unknown.
        box.label_evidence = EVIDENCE_TIMEOUT if result.get("reply") == "timeout" else EVIDENCE_NONE
        box.label_usage_unknown_flag = True
        order.state = S_HOLD_VERIFY
        self.ledger.append("receipt_sync_inconclusive", {
            "order_id": box.order_id, "box_id": box_id, "label_id": label,
            "at": self.clock.tick(), "proves_unused": False,
        })
        return {"outcome": "inconclusive", "proves_unused": False,
                "status": ALERT_OLD_VERIFY, "order_state": order.state}

    # ============================================================ ordering helpers
    def order_requires_replacement_of(self, order: OrderRecord, bag_id: str) -> bool:
        return bag_id in order.damaged_bag_ids

    def _revision_of(self, order: OrderRecord) -> Optional[BoxVersion]:
        for bid in reversed(order.box_ids):
            b = self.boxes[bid]
            if b.role == "revision":
                return b
        return None

    def _release_pending_for_unshipped(self, order: OrderRecord,
                                      old_box: BoxVersion) -> None:
        """The old parcel is proven never sent: parked corrections now drive a
        revision (first shipment), so no supplemental need is opened."""
        if not order.pending_correction_ids:
            return
        for cid in list(order.pending_correction_ids):
            order.resolved_correction_ids.append(cid)
            self.ledger.append("correction_resolved", {
                "order_id": order.order_id, "correction_id": cid,
                "old_box_id": old_box.box_id, "branch": "old_unshipped_revision",
            })
        order.pending_correction_ids = []
        order.hold_reason = ""

    def _resolve_pending_corrections(self, order: OrderRecord, old_box: BoxVersion) -> None:
        """After evidence proves the old parcel shipped, replay the corrections
        that were accepted during the hold: keep the actually shipped version
        and open the supplemental need(s) it requires (R8)."""
        if not order.pending_correction_ids:
            return
        already = set(order.resolved_correction_ids)
        for cid in list(order.pending_correction_ids):
            if cid in already:
                continue
            corr = self.corrections[cid]
            order.resolved_correction_ids.append(cid)
            self.ledger.append("correction_resolved", {
                "order_id": order.order_id, "correction_id": cid,
                "bag_id": corr.bag_id, "kind": corr.kind,
                "old_box_id": old_box.box_id,
                "branch": "old_shipped",
            })
            if corr.requires_replacement:
                self._open_supplement_if_needed(order, old_box, corr.bag_id, corr)
        order.pending_correction_ids = []
        order.hold_reason = ""
        self.ledger.append("hold_released", {
            "order_id": order.order_id, "old_box_id": old_box.box_id,
            "resolved": list(order.resolved_correction_ids),
        })

    # ============================================================ recovery
    @classmethod
    def from_snapshot(cls, root: str, raw: dict, **kwargs) -> "Sandbox":
        """Rebuild the workbench over the SAME four disks.

        The station disks, cubby disk and endpoint disks are untouched by a
        restart; only in-memory bookkeeping is restored here.  IDs are
        re-seeded from the snapshot so nothing can collide.
        """
        snap_raw = raw
        low_g = min(int(o["low_g"]) for o in raw["orders"].values()) if raw["orders"] else 95
        high_g = max(int(o["high_g"]) for o in raw["orders"].values()) if raw["orders"] else 105
        sb = cls(root, low_g=low_g, high_g=high_g,
                 tick_seconds=kwargs.get("tick_seconds", 1))
        snap = Snapshot.from_dict(raw)
        sb.orders = snap.orders
        sb.boxes = snap.boxes
        sb.readings_out = snap.readings
        sb.receipts = snap.receipts
        sb.corrections = snap.corrections
        sb.needs = snap.needs
        sb.alerts = [
            a if isinstance(a, dict) else {k: getattr(a, k) for k in a.__dataclass_fields__}
            for a in snap.alerts
        ]
        sb.dispatches = snap.dispatches
        sb.labels.issued = {k: dict(v) for k, v in snap.labels.items()
                            if str(k).startswith("LBL")}
        sb.width_labels.issued = {k: dict(v) for k, v in snap.labels.items()
                                  if str(k).startswith("WLB")}
        # The station instances were re-created with a fresh clock; their
        # on-disk readings are intact but in-memory IDs restarted.  Re-seed
        # the station epoch counter from disk so new readings sort correctly.
        for st in sb.twin.stations.values():
            st._rebase_epochs()
        # restore per-target supplemental label map from needs
        for need in sb.needs.values():
            if need.old_parcel_label:
                sb._target_labels[("old_parcel", need.origin_box_id)] = need.old_parcel_label
            if need.damaged_bag_label:
                sb._target_labels[("damaged_bag", need.damaged_bag_id)] = need.damaged_bag_label
        sb._reseed_ids(raw)
        sb._restore_clock(raw)
        # Re-derive order states from durable facts; a crash could have left an
        # intermediate in-memory state behind.
        for order in sb.orders.values():
            order.state = sb._derive_business_state(order)
        return sb

    def _restore_clock(self, raw: dict) -> None:
        """Resume the logical clock after the newest durable timestamp."""
        from datetime import datetime
        latest = None

        def scan(value):
            nonlocal latest
            if isinstance(value, str) and value.endswith("Z") and "T" in value:
                try:
                    ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    return
                if latest is None or ts > latest:
                    latest = ts
            elif isinstance(value, dict):
                for v in value.values():
                    scan(v)
            elif isinstance(value, list):
                for v in value:
                    scan(v)

        scan(raw)
        if latest is not None:
            self.clock._now = latest

    def _reseed_ids(self, raw: dict) -> None:
        import re
        maxes: Dict[str, int] = {}

        def scan(value):
            if isinstance(value, str):
                m = re.match(r"^([A-Za-z_]+)-(\d{4})$", value)
                if m:
                    prefix, n = m.group(1), int(m.group(2))
                    maxes[prefix] = max(maxes.get(prefix, 0), n)
            elif isinstance(value, dict):
                for v in value.values():
                    scan(v)
            elif isinstance(value, list):
                for v in value:
                    scan(v)

        scan(raw)
        # The allocator prefixes used by this workbench:
        for prefix in ("rd", "BOX", "LBL", "WLB", "COR", "rcpt", "sup"):
            self.ids._counters[prefix] = maxes.get(prefix, 0)

    # ============================================================ late transport ack
    def receive_late_receipt(self, box_id: str) -> dict:
        """The carrier finally delivers the receipt that was lost in transit.

        This is the *valid receipt* branch of R10: once it exists, a new
        version may never be first-shipped for this order.
        """
        box = self._box(box_id)
        order = self._order(box.order_id)
        label = box.dispatched_label_id or box.label_id
        if label is None:
            raise Conflict(f"box {box_id} has no label")
        target = self._endpoint_for_label(label)
        if target is None:
            raise Conflict(f"label {label} is not held by any endpoint")
        rec = target.label_record(label) or {}
        if not rec.get("accepted"):
            raise Conflict(f"endpoint never consumed label {label}; no receipt possible")
        if any(r.is_valid_proof for r in self.receipts.get(box.box_id, [])):
            return {"delivered": False, "reason": "valid receipt already on file"}
        receipt = self._record_receipt(
            box, label, accepted=True, reply="ok",
            reason="late-redelivered transport receipt")
        box.actually_shipped = True
        box.ship_confirmed_by_receipt = True
        box.label_usage_unknown_flag = False
        box.label_evidence = EVIDENCE_RECEIPT_OK
        box.state = B_CONFIRMED
        if box.role in ("first", "revision") and order.first_shipment_box_id is None:
            order.first_shipment_box_id = box.box_id
        self._emit_old_box_alert(order, box, reason="迟到的有效运输回执")
        self._resolve_pending_corrections(order, box)
        order.state = self._derive_business_state(order)
        if order.state == S_CLOSED:
            self.ledger.append("order_closed", {
                "order_id": order.order_id,
                "first_shipment_box_id": order.first_shipment_box_id,
                "supplements": order.supplement_need_ids,
            })
        self.ledger.append("late_receipt", {
            "order_id": order.order_id, "box_id": box.box_id,
            "label_id": label, "receipt_id": receipt.receipt_id,
            "order_state": order.state,
        })
        return {"delivered": True, "receipt_id": receipt.receipt_id,
                "order_state": order.state}

    # ============================================================ 借展周转 (loan circulation)
    def _loan_box(self, box_id: str) -> BoxVersion:
        box = self._box(box_id)
        return box

    def register_arrival(self, box_id: str, assignments: List[dict],
                         request_no: str) -> dict:
        """到库登记: 凭一只已确认实际寄出的首发箱整箱入库.

        为该箱每个袋指定样品编号与品类; 每袋只能入库一次, 样品编号全库唯一,
        整箱登记成功后该箱样品才可用于借展.
        """
        box = self._loan_box(box_id)
        try:
            result = self.loan_desk.register_arrival(request_no, box, assignments)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("loan_arrival", {
            "box_id": box_id, "request_no": request_no,
            "arrival_id": result["arrival_id"], "samples": result["samples"],
        })
        return result

    def submit_loan(self, borrower: str, start_day: str, return_day: str,
                    booths: List[dict], request_no: str) -> dict:
        """借展人提交预约 (开始日/归还日/若干展位及各展位可接受品类).

        登记后立即按登记先后重排: 此前已排上的预约仍同时满足且本单全部展位
        可满足时才排上, 否则进入候补.
        """
        try:
            result = self.loan_desk.submit_loan(
                request_no, borrower, start_day, return_day, booths)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("loan_submitted", {
            "request_no": request_no, **{k: result[k] for k in
            ("loan_id", "borrower", "start_day", "return_day", "status")},
        })
        return result

    def cancel_loan(self, loan_id: str, request_no: str) -> dict:
        """取消未领预约 (已领样/已失约/已取消的单子拒绝)."""
        try:
            result = self.loan_desk.cancel_loan(request_no, loan_id)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("loan_cancelled",
                          {"request_no": request_no, "loan_id": loan_id})
        return result

    def pickup_loan(self, loan_id: str, handover: List[dict],
                    request_no: str) -> dict:
        """开始日整单领样: 库管提交每个展位实际交出的样品编号.

        只接受整单交接; 样品必须实际在库且匹配展位; 交出后此前已排上的
        其他预约仍须可满足, 否则整单拒绝且不留任何部分交接. 交接回执不可
        被后续重排改动.
        """
        try:
            result = self.loan_desk.pickup(request_no, loan_id, handover)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("loan_pickup", {
            "request_no": request_no, "loan_id": loan_id,
            "receipt_id": result["receipt_id"],
            "outbound_day": result["outbound_day"], "handed": result["handed"],
        })
        return result

    def return_loan_samples(self, loan_id: str, sample_ids: List[str],
                            request_no: str,
                            compensations: Optional[Dict[str, int]] = None) -> dict:
        """按原回执分件归还; 只有该笔借展尚未归还的样品能办理, 归还当天可再借.

        担保账户内的借展可传 ``compensations={sample_id: 最终赔付分}``
        (完好件填 0, 不得超过该件登记上限); 系统按规定优先级从各笔出资实际扣款
        并保证其余在外样品仍有足额担保.
        """
        try:
            result = self.loan_desk.return_samples(
                request_no, loan_id, sample_ids, compensations)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("loan_return", {
            "request_no": request_no, "loan_id": loan_id,
            "return_id": result["return_id"], "returned": result["returned"],
            "loan_status": result["loan_status"],
            "compensations": result.get("compensations"),
            "deductions": result.get("deductions"),
        })
        return result

    def settle_guaranteed_return(self, loan_id: str, items: List[dict],
                                 request_no: str) -> dict:
        """担保单归还: items=[{"sample_id", "compensation"(分)}] 一次办结实物归还与扣款."""
        try:
            result = self.loan_desk.settle_guaranteed_return(request_no, loan_id, items)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("loan_guaranteed_return", {
            "request_no": request_no, "loan_id": loan_id,
            "return_id": result["return_id"],
            "compensations": result.get("compensations"),
            "deductions": result.get("deductions"),
        })
        return result

    # ---- 借展押金担保账户 (deposit guarantee accounts) --------------------
    def open_guarantee_account(self, loan_ids: List[str], caps: Dict[str, int],
                               request_no: str) -> dict:
        """开户: 把一组未跨过开始日的已排上/候补预约纳入同一担保账户,
        同时登记账户可担保样品编号与各件正整数赔付上限(分). 组与上限固定."""
        try:
            result = self.loan_desk.open_guarantee_account(request_no, loan_ids, caps)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("loan_guarantee_account_opened", {
            "request_no": request_no, "account_id": result["account_id"],
            "loan_ids": result["loan_ids"], "caps_cents": result["caps_cents"],
        })
        return result

    def register_contribution(self, account_id: str, contrib_id: str, sponsor: str,
                              amount_cents: int, loan_ids: List[str],
                              request_no: str) -> dict:
        """逐笔登记出资: 账户内唯一出资编号、出资方、正整数金额(分)与固定担保范围."""
        try:
            result = self.loan_desk.register_contribution(
                request_no, account_id, contrib_id, sponsor, amount_cents, loan_ids)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("loan_contribution_registered", {
            "request_no": request_no, "account_id": account_id,
            "contrib_id": contrib_id, "sponsor": sponsor,
            "amount_cents": amount_cents, "guarantees": loan_ids,
        })
        return result

    def refund_contribution(self, account_id: str, contrib_id: str,
                             amount_cents: int, request_no: str) -> dict:
        """提前向原出资方退回某笔出资的多余款项; 退款后仍须足额覆盖在外样品,
        否则整笔拒绝."""
        try:
            result = self.loan_desk.refund_contribution(
                request_no, account_id, contrib_id, amount_cents)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("loan_contribution_refunded", {
            "request_no": request_no, "account_id": account_id,
            "contrib_id": contrib_id, "amount_cents": amount_cents,
            "refund_id": result["refund_id"], "payee": result["payee"],
        })
        return result

    def list_guarantee_accounts(self) -> List[dict]:
        return self.loan_desk.list_guarantee_accounts()

    def guarantee_account(self, account_id: str) -> dict:
        return self.loan_desk.guarantee_account(account_id)

    def contribution_status(self, account_id: str, contrib_id: str) -> dict:
        """查某笔出资剩多少钱、单独最多能退多少, 以及退款/扣款明细."""
        return self.loan_desk.contribution_status(account_id, contrib_id)

    def list_contribution_refunds(self, account_id: Optional[str] = None) -> List[dict]:
        """查已退金额及收款方."""
        return self.loan_desk.list_refunds(account_id)

    def receipt_guarantee_query(self, receipt_id: str) -> dict:
        """凭交接回执查在外担保与已扣赔付的来源."""
        return self.loan_desk.receipt_guarantee_query(receipt_id)

    # ---- 财务入口同义名 (deposit 叫法; 与上面的担保账户 API 完全同语义) ----
    def open_deposit_account(self, loan_ids: List[str], caps: Dict[str, int],
                             request_no: str) -> dict:
        return self.open_guarantee_account(loan_ids, caps, request_no)

    def register_deposit_contribution(self, account_id: str, contrib_id: str,
                                       sponsor: str, amount_cents: int,
                                       loan_ids: List[str], request_no: str) -> dict:
        return self.register_contribution(account_id, contrib_id, sponsor,
                                          amount_cents, loan_ids, request_no)

    def refund_deposit(self, account_id: str, contrib_id: str,
                        amount_cents: int, request_no: str) -> dict:
        return self.refund_contribution(account_id, contrib_id, amount_cents,
                                         request_no)

    def deposit_account(self, account_id: str) -> dict:
        return self.guarantee_account(account_id)

    def deposit_status(self, account_id: str, contrib_id: str) -> dict:
        return self.contribution_status(account_id, contrib_id)

    def list_deposit_refunds(self, account_id: Optional[str] = None) -> List[dict]:
        return self.list_contribution_refunds(account_id)

    def receipt_deposit_query(self, receipt_id: str) -> dict:
        return self.receipt_guarantee_query(receipt_id)

    def advance_business_day(self, request_no: str, steps: int = 1) -> dict:
        """营业日单向推进; 跨过开始日未领的预约失约, 到期未还样品移出规划可用量."""
        try:
            result = self.loan_desk.advance_day(request_no, steps)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("loan_day_advanced", {"request_no": request_no, **result})
        return result

    # ---- read side -------------------------------------------------------
    def list_loans(self, status: Optional[str] = None) -> List[dict]:
        return self.loan_desk.list_loans(status)

    def loan_status(self, loan_id: str) -> dict:
        """库管查询各单是已排上还是候补."""
        return self.loan_desk.loan_status(loan_id)

    def list_handover_receipts(self, include_returned: bool = True) -> List[dict]:
        return self.loan_desk.list_receipts(include_returned)

    def unreturned_samples(self) -> List[dict]:
        return self.loan_desk.unreturned_samples()

    def list_warehouse_samples(self) -> List[dict]:
        return self.loan_desk.list_samples()

    def loan_audit(self) -> dict:
        return self.loan_desk.audit()

    # ============================================================ 事故隔离与放行 (accident)
    def register_accident(self, initial_painted_tooling: str,
                          operations: List[dict], request_no: str, *,
                          registered_by: str,
                          orderings: Optional[List[dict]] = None,
                          day: Optional[str] = None) -> dict:
        """登记一宗事故并封存: 一件起初带颜料的工装 + 同一天封存前实际发生的
        操作(最多12条) + 已知先后关系. 列表顺序不算证据; 封存后操作清单固定,
        只能后补先后关系."""
        try:
            result = self.loan_desk.register_accident(
                request_no, registered_by=registered_by,
                initial_painted_tooling=initial_painted_tooling,
                operations=operations, orderings=orderings, day=day)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("accident_registered", {
            "request_no": request_no, "accident_id": result["accident_id"],
            "initial_painted_tooling": initial_painted_tooling,
            "sealed_verdicts": result["sealed_verdicts"],
        })
        return result

    def add_accident_orderings(self, accident_id: str, orderings: List[dict],
                               request_no: str) -> dict:
        """后补先后关系. 与原证据无法同时成立(成环/无完整顺序)时整次拒绝."""
        try:
            result = self.loan_desk.add_orderings(request_no, accident_id, orderings)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("accident_orderings_added", {
            "request_no": request_no, "accident_id": accident_id,
            "orderings": orderings, "current_verdicts": result["current_verdicts"],
        })
        return result

    def field_clean_sample(self, accident_id: str, sample_ids: List[str],
                           actor: str, request_no: str) -> dict:
        """质检员按事故登记一次现场验净 (样品须实际在库), 解除该事故对本样品的
        隔离, 同时保留封存时的判定与证据."""
        try:
            result = self.loan_desk.field_clean_sample(
                request_no, accident_id, sample_ids, actor)
        except LoanConflict as exc:
            raise Conflict(str(exc)) from exc
        self.ledger.append("accident_field_clean", {
            "request_no": request_no, "accident_id": accident_id,
            "sample_ids": result["field_clean_receipt"]["sample_ids"],
            "receipt_id": result["field_clean_receipt"]["receipt_id"],
            "still_isolated": result["still_isolated"],
        })
        return result

    # ---- accident read side ---------------------------------------------
    def accident_status(self, accident_id: str) -> dict:
        """质检员查询: 每件样品的确定串色 / 可能串色 / 确定洁净与两条见证顺序."""
        return self.loan_desk.accident_status(accident_id)

    def list_accidents(self) -> List[dict]:
        return self.loan_desk.list_accidents()

    def isolation_report(self) -> List[dict]:
        """质检员查询: 案中每件样品当前是否须隔离, 以及是哪宗事故在要求隔离."""
        return self.loan_desk.isolation_report()

    def sample_loanability(self, sample_id: str) -> dict:
        """库管查询: 这件样品现在能否实际领出."""
        return self.loan_desk.check_loanability(sample_id)

    def list_isolated_out_samples(self) -> List[dict]:
        """对仍需隔离却已借出的样品, 列出当前持有人与实际交接回执."""
        return self.loan_desk.isolated_out_samples()

    def list_detained_samples(self) -> List[dict]:
        """库管查询: 因事故隔离而从借展排期移除、当前仍在库的样品."""
        return self.loan_desk.detained_samples()

