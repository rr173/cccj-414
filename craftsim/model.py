"""Domain model for the craft-sample packing bench (no-hardware simulation).

Vocabulary
----------
bag        一袋样品, belongs to an order, has a declared integer weight (grams)
station    称台 A / B / CUBBY; independent disk, may be offline and later replay results
box        装箱: one physical parcel version (box_version 1, 2, 3 ...)
receipt    外部回执端 (external label consumer) that may ACCEPT a label and lose the reply
case       一个订单的收敛记录
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional


# ---------------------------------------------------------------- enums
# Shipment / order states.  Prefix S_ keeps them distinct from BOX states.
S_DRAFT = "draft"                     # bags not all weighed yet
S_READY = "ready"                     # every bag qualified on live stations
S_HOLD_VERIFY = "hold_verify"         # correction accepted; old label usage unknown (待核)
S_REPLACE_PENDING = "replace_pending" # old box really shipped; replacement not closed yet
S_SUPPLEMENT_READY = "supplement_ready"  # replacement qualified, awaiting supplemental dispatch
S_REWEIGH_PENDING = "reweigh_pending"  # shipped parcel, but a corrected bag awaits re-weigh
S_AWAIT_RECEIPT = "await_receipt"     # shipped per endpoint disk, but the reply is missing
S_CLOSED = "closed"                   # settled (either first shipment done, or supplement done)
S_CANCELLED = "cancelled"

# Physical box state machine.
B_DRAFT = "draft"
B_AWAITING_WEIGH = "awaiting_weigh"
B_BUILT_WAIT_VERDICT = "built_wait_verdict"  # kept for imported/legacy boxes
B_VOID_UNSHIPPED = "void_unshipped"          # old label never used, proven by ACT
B_BLOCKED_OLD_UNKNOWN = "blocked_old_unknown"  # old label usage unknown: may NOT dispatch
B_DISPATCHING = "dispatching"        # label handed to receipt endpoint, reply outstanding
B_RECEIPT_LOST = "receipt_lost"      # label handed over, outcome unknown (reply lost)
B_SHIPPED_UNACKED = "shipped_unacked"  # endpoint disk confirms consumption; no reply
B_CONFIRMED = "confirmed"            # receipt confirms the box physically shipped

# How a label-usage question got answered.  Timeouts are recorded for ops but
# are *evidence kinds*, never proof.
EVIDENCE_NONE = "none"
EVIDENCE_ACT = "act"                 # 旧端明确回答: label never consumed
EVIDENCE_TIMEOUT = "timeout"         # NOT proof; only keeps/creates UNKNOWN
EVIDENCE_RECEIPT_OK = "receipt_ok"   # endpoint answered with a real receipt
EVIDENCE_RECEIPT_TRANSPORT = "receipt_transport_error"  # endpoint threw / crashed mid-call

ALERT_OLD_SHIPPED = "old_shipped"    # 旧包已发
ALERT_OLD_UNSHIPPED = "old_unshipped"  # 旧包未发
ALERT_OLD_VERIFY = "old_usage_unknown"  # 旧包待核

LABEL_SHARES = "shared"
LABEL_DISTINCT = "new_label"

ACT_NONE = "none"
ACT_FAILED = "failed"
ACT_OK = "ok"

# NOTE: EVIDENCE_ACT / ACT_OK / ACT_FAILED describe the OLD endpoint's explicit
# answer.  Only ACT_OK-style explicit closure may ever mean "未发".


def stable_hash(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


# ---------------------------------------------------------------- records
@dataclass(frozen=True)
class Bag:
    bag_id: str
    order_id: str
    declared_g: int
    damage_reported: bool = False
    description: str = ""


@dataclass
class WeighReading:
    reading_id: str
    bag_id: str
    station_id: str
    grams: Optional[int]
    qualified: bool
    verdict: str            # pass | out_of_range | unknown_bag (refused)
    epoch: Optional[int] = None
    declared_g: Optional[int] = None
    recorded: bool = True
    note: str = ""
    at: str = ""


@dataclass
class BoxVersion:
    box_id: str
    order_id: str
    version: int
    label_id: Optional[str]
    label_share: str = LABEL_SHARES
    role: str = "first"          # first | revision | supplement
    replaced_box_id: Optional[str] = None
    damaged_bag_ids: List[str] = field(default_factory=list)
    state: str = B_DRAFT
    batch_of: List[str] = field(default_factory=list)  # supplement: bags covered
    endpoint_probe: Optional[dict] = None
    weight_summary: Dict[str, Any] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    bag_ids: List[str] = field(default_factory=list)
    label_usage_unknown_flag: bool = True
    label_evidence: str = EVIDENCE_NONE
    actually_shipped: Optional[bool] = None
    ship_confirmed_by_receipt: bool = False
    dispatched_label_id: Optional[str] = None
    closed_at: Optional[str] = None

    @property
    def is_replacement(self) -> bool:
        return self.role == "supplement"

    @property
    def is_supplement(self) -> bool:
        return self.role == "supplement"

    def label_usage_unknown(self) -> bool:
        return self.label_usage_unknown_flag


@dataclass
class Receipt:
    receipt_id: str
    box_id: str
    label_id: str
    accepted: bool          # endpoint really consumed the label
    reply: str              # ok | lost | transport_error | refused
    reason: str = ""
    at: str = ""

    @property
    def is_valid_proof(self) -> bool:
        # "有效回执" = a reply we actually received saying accepted.
        # accepted=True with a lost reply is NOT a valid receipt; it is
        # evidence we must reconcile out-of-band, never infer from a timeout.
        return bool(self.accepted) and self.reply == "ok"


@dataclass
class Alert:
    kind: str
    old_box_id: Optional[str]
    old_state: str            # 已发 | 未发 | 待核
    label_usage_unknown: bool
    evidence: str
    message: str
    at: str
    detail: str = ""
    reason: str = ""


@dataclass
class Correction:
    correction_id: str
    order_id: str
    bag_id: str
    kind: str                 # weight | replace
    old_grams: int
    new_grams: Optional[int]
    reported_damaged: bool
    accepted: bool
    reason: str = ""
    requires_replacement: bool = False


@dataclass
class SupplementalNeed:
    need_id: str
    order_id: str
    damaged_bag_id: str
    damaged_weight_g: int
    origin_box_id: str
    origin_shipped: bool
    label_ids: List[str] = field(default_factory=list)
    box_id: Optional[str] = None
    state: str = S_DRAFT         # draft -> ... -> closed
    old_parcel_label: Optional[str] = None
    damaged_bag_label: Optional[str] = None
    batch_need_ids: List[str] = field(default_factory=list)
    replacement_qualified: bool = False
    replacement_reading_id: Optional[str] = None
    replacement_receipt: Optional[str] = None
    requires_replacement: bool = True
    correction_id: Optional[str] = None


@dataclass
class LedgerEntry:
    seq: int
    at: str
    event: str
    details: Dict[str, Any] = field(default_factory=dict)
    hash: str = ""


@dataclass
class Reconciliation:
    at: str
    ok: bool
    findings: List[str] = field(default_factory=list)
    advisories: List[str] = field(default_factory=list)
    per_order: Dict[str, Any] = field(default_factory=dict)


def to_jsonable(obj: Any) -> Any:
    """recursively turn dataclasses / tuples into json-safe values."""
    if hasattr(obj, "__dataclass_fields__"):
        return {k: to_jsonable(v) for k, v in asdict(obj).items()}
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    return obj





@dataclass
class DispatchResult:
    ok: bool
    box_id: str
    label_id: str
    accepted: Optional[bool]
    reply: str
    actual_shipped: Optional[bool]
    proof: bool
    reason: str = ""
    at: str = ""


@dataclass
class OrderRecord:
    order_id: str
    low_g: int
    high_g: int
    bags: Dict[str, Bag] = field(default_factory=dict)
    effective_g: Dict[str, int] = field(default_factory=dict)
    box_ids: List[str] = field(default_factory=list)
    current_box_id: Optional[str] = None
    first_shipment_box_id: Optional[str] = None
    state: str = S_DRAFT
    hold_reason: str = ""
    supplement_need_ids: List[str] = field(default_factory=list)
    correction_ids: List[str] = field(default_factory=list)
    resolving_old_box_id: Optional[str] = None
    correction_at: Dict[str, str] = field(default_factory=dict)
    corrected_g: Dict[str, int] = field(default_factory=dict)
    damaged_bag_ids: List[str] = field(default_factory=list)
    replacement_for: Dict[str, str] = field(default_factory=dict)
    replacement_since: Dict[str, str] = field(default_factory=dict)
    reweigh_after: Dict[str, str] = field(default_factory=dict)
    revision_required_from: Optional[str] = None
    resolved_correction_ids: List[str] = field(default_factory=list)
    pending_correction_ids: List[str] = field(default_factory=list)
    hold_detail: str = ""
    alerts: List[str] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)
