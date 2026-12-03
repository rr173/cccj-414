"""展务库 · 到库后的借展周转管理 (loan / exhibition circulation desk).

This module owns everything that happens *after* a first-shipment box has
physically reached the exhibition warehouse:

  1. 到库登记 register_arrival
       A confirmed actually-shipped FIRST box is admitted whole; every bag in
       that box is assigned a globally-unique 样品编号 plus a 品类.  A bag can
       be admitted at most once; a box becomes loanable only after the whole
       registration commits.

  2. 预约 submit_loan / cancel_loan
       A borrower asks for several 展位 for [start, return).  Each booth lists
       the acceptable 品类.  One booth uses ONE physical piece for the whole
       interval; one piece may never cover overlapping occupations.

  3. 排期 (recomputed after every schedule-affecting operation)
       Reservations are judged strictly in registration order.  A reservation
       is put on the schedule only when every reservation already scheduled
       earlier remains simultaneously satisfiable AND every booth of this
       reservation is satisfiable.  Anything that cannot be placed goes to the
       waitlist.  Not-yet-collected reservations may be re-optimised (换样).

  4. 领样 pickup
       Only on the start day, whole-order handover.  The keeper submits the
       actual sample id per booth; every sample must be physically in the
       warehouse and match the booth; previously scheduled other reservations
       must still be satisfiable afterwards.  The 交接回执 is immutable and
       keeps the actual samples, the reservation and the outbound day; later
       re-planning can never change it.

  5. 归还 return_samples
       Piece-by-piece against the original receipt; only pieces of that
       reservation that are still unreturned may be returned.  A returned
       piece can be lent again the very same day.

  6. 营业日 advance_day
       The business day is advanced one-way by the keeper.  Reservations whose
       start day has passed without collection become 失约.  Pieces still not
       physically back on their return day are immediately removed from the
       planning-available pool (逾期) until they actually come back; they keep
       showing on the original receipt.

Durability / concurrency
------------------------
All state lives in ONE authoritative document on the desk's own DiskStore
(atomic tmp+fsync+rename per write).  Every mutating operation serialises on a
process lock, validates everything first, and writes exactly once per commit —
a refusal never leaves a partial handover.  Write operations are idempotent via
a caller-supplied 请求号: same id + same payload returns the stored result;
same id + different payload is rejected.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field, asdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .clock import Clock
from .model import B_CONFIRMED, B_SHIPPED_UNACKED, stable_hash, to_jsonable
from .store import DiskStore

STATE_DOC = "loan_state"
# A date safely past any realistic horizon, used as the "available forever"
# end of a piece's free window.
FAR = "9999-12-31"


# ---------------------------------------------------------------- statuses
# Reservation lifecycle.
L_WAITLIST = "waitlist"            # 候补: registration accepted, not scheduled
L_SCHEDULED = "scheduled"          # 已排上: a concrete sample per booth is planned
L_PICKED_UP = "picked_up"          # 已领样 (partly or fully out)
L_CANCELLED = "cancelled"          # 未领预约被取消
L_NOSHOW = "no_show"               # 跨过开始日仍未领 -> 失约
L_RETURNED = "returned"            # every handed piece physically returned

# Sample location.
S_IN = "in_warehouse"              # 在库
S_OUT = "on_loan"                  # 已借出 (尚未全部归还)


class LoanConflict(Exception):
    """An operation violates a circulation rule.  Nothing is written."""


# ---------------------------------------------------------------- records
@dataclass
class Booth:
    booth_id: str
    categories: List[str]


@dataclass
class Sample:
    sample_id: str
    category: str
    box_id: str
    bag_id: str
    location: str = S_IN
    loan_id_when_out: Optional[str] = None
    # Return day promised by the active loan carrying this piece.  While set,
    # planning treats the piece as free from that day onward; if the day
    # arrives without a physical return the desk marks it overdue and removes
    # it from the planning pool.
    promised_return: Optional[str] = None
    overdue: bool = False
    admitted_at: str = ""


@dataclass
class Loan:
    loan_id: str
    seq: int
    borrower: str
    start_day: str
    return_day: str
    booths: List[Booth]
    status: str = L_WAITLIST
    # booth_id -> sample_id for the current plan (scheduled) / actual handover
    assignment: Dict[str, str] = field(default_factory=dict)
    receipt_id: Optional[str] = None
    registered_at: str = ""


@dataclass
class HandoverReceipt:
    receipt_id: str
    loan_id: str
    borrower: str
    outbound_day: str
    start_day: str
    return_day: str
    # booth_id -> actual sample id handed over.  Immutable once written.
    handed: Dict[str, str] = field(default_factory=dict)
    returned: Dict[str, bool] = field(default_factory=dict)

    @property
    def all_returned(self) -> bool:
        return bool(self.handed) and all(self.returned.values())

    def unreturned_samples(self) -> List[str]:
        return [sid for sid in self.handed.values()
                if not self.returned.get(sid)]


@dataclass
class ReturnRecord:
    return_id: str
    receipt_id: str
    loan_id: str
    sample_ids: List[str]
    day: str
    at: str = ""


# ================================================================= desk
class LoanDesk:
    def __init__(self, root: str, clock: Clock):
        self.disk = DiskStore(f"{root}/loan_desk")
        self.clock = clock
        self._lock = threading.RLock()
        self.today: str = self._iso(date.today())
        self.samples: Dict[str, Sample] = {}
        self.loans: Dict[str, Loan] = {}
        self.receipts: Dict[str, HandoverReceipt] = {}
        self.returns: List[ReturnRecord] = []
        self.admitted_bags: Dict[str, str] = {}     # f"{box}|{bag}" -> sample
        self.boxes_admitted: Dict[str, str] = {}    # box_id -> arrival record id
        self.requests: Dict[str, dict] = {}         # request_no -> stored result
        self.events: List[dict] = []
        self._counters: Dict[str, int] = {}
        self._boot()

    # ============================================================ boot / durability
    def _boot(self) -> None:
        raw = self.disk.read(STATE_DOC, default=None)
        if not raw:
            self._persist()
            return
        self.today = raw["today"]
        self.samples = {k: Sample(**v) for k, v in raw["samples"].items()}
        self.loans = {}
        for k, v in raw["loans"].items():
            v = dict(v)
            v["booths"] = [Booth(**b) for b in v["booths"]]
            self.loans[k] = Loan(**v)
        self.receipts = {k: HandoverReceipt(**v) for k, v in raw["receipts"].items()}
        self.returns = [ReturnRecord(**r) for r in raw["returns"]]
        self.admitted_bags = dict(raw["admitted_bags"])
        self.boxes_admitted = dict(raw["boxes_admitted"])
        self.requests = dict(raw["requests"])
        self.events = list(raw["events"])
        self._counters = dict(raw.get("counters", {}))

    def _persist(self) -> None:
        payload = {
            "today": self.today,
            "samples": {k: asdict(v) for k, v in self.samples.items()},
            "loans": {k: to_jsonable(v) for k, v in self.loans.items()},
            "receipts": {k: asdict(v) for k, v in self.receipts.items()},
            "returns": [asdict(r) for r in self.returns],
            "admitted_bags": dict(self.admitted_bags),
            "boxes_admitted": dict(self.boxes_admitted),
            "requests": self.requests,
            "events": self.events,
            "counters": dict(self._counters),
        }
        self.disk.write(STATE_DOC, payload)

    def _next_id(self, prefix: str) -> str:
        n = self._counters.get(prefix, 0) + 1
        self._counters[prefix] = n
        return f"{prefix}-{n:04d}"

    def _log(self, event: str, details: dict) -> dict:
        rec = {"seq": len(self.events) + 1, "at": self.clock.tick(),
               "event": event, "details": details}
        self.events.append(rec)
        return rec

    @staticmethod
    def _iso(d: date) -> str:
        return d.isoformat()

    # ============================================================ idempotent write wrapper
    def _guarded(self, request_no: str, payload: Any, fn):
        """Serialise every write, enforce request-id idempotency, commit once."""
        if not request_no or not isinstance(request_no, str):
            raise LoanConflict("write operations require a non-empty request_no")
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False)
        fingerprint = stable_hash(body)
        with self._lock:
            prior = self.requests.get(request_no)
            if prior is not None:
                if prior["fingerprint"] != fingerprint:
                    raise LoanConflict(
                        f"request_no {request_no} was already used with different "
                        "content; changing an idempotent request is refused"
                    )
                return dict(prior["result"])
            result = fn()
            # Record the request and commit business change + idempotency
            # record in ONE atomic write: a crash can never expose a committed
            # change without its request record (or vice versa).
            self.requests[request_no] = {
                "fingerprint": fingerprint,
                "result": to_jsonable(result),
                "at": self.clock.peek(),
            }
            self._persist()
            return to_jsonable(result)

    # ============================================================ 1. arrival registration
    def register_arrival(self, request_no: str, box, assignments: List[dict]) -> dict:
        """Register one whole first-shipment box into the warehouse.

        `box` is the craftsim BoxVersion that physically arrived.  Each
        assignment is {"bag_id", "sample_id", "category"}; every bag of the
        box must be covered exactly once, sample ids are globally unique.
        """
        payload = {"box_id": box.box_id, "assignments": assignments}

        def _do():
            if box.state not in (B_CONFIRMED, B_SHIPPED_UNACKED):
                raise LoanConflict(
                    f"box {box.box_id} is {box.state}; only a confirmed actually "
                    "shipped first box may be registered on arrival"
                )
            if box.role not in ("first", "revision"):
                raise LoanConflict(
                    f"box {box.box_id} role={box.role}; only the actual first "
                    "shipment box can be admitted to the exhibition warehouse"
                )
            if box.box_id in self.boxes_admitted:
                raise LoanConflict(f"box {box.box_id} is already registered on arrival")
            bag_ids = list(box.bag_ids)
            if not bag_ids:
                raise LoanConflict(f"box {box.box_id} carries no bags")
            seen_bags = set()
            seen_samples = set()
            norm = []
            for a in assignments:
                bid = a.get("bag_id")
                sid = str(a.get("sample_id", "")).strip()
                cat = str(a.get("category", "")).strip()
                if bid not in bag_ids:
                    raise LoanConflict(f"bag {bid} is not part of box {box.box_id}")
                if bid in seen_bags:
                    raise LoanConflict(f"bag {bid} listed more than once")
                if not sid:
                    raise LoanConflict("every bag needs a sample_id")
                if not cat:
                    raise LoanConflict(f"sample {sid} needs a category")
                if sid in seen_samples or sid in self.samples:
                    raise LoanConflict(f"sample_id {sid} is not unique across the warehouse")
                key = f"{box.box_id}|{bid}"
                if key in self.admitted_bags:
                    raise LoanConflict(f"bag {bid} of box {box.box_id} already admitted once")
                seen_bags.add(bid)
                seen_samples.add(sid)
                norm.append((bid, sid, cat))
            missing = sorted(set(bag_ids) - seen_bags)
            if missing:
                raise LoanConflict(
                    "whole-box registration required; bags missing: " + ", ".join(missing)
                )
            at = self.clock.tick()
            admitted = []
            for bid, sid, cat in norm:
                s = Sample(sample_id=sid, category=cat, box_id=box.box_id,
                           bag_id=bid, location=S_IN, admitted_at=at)
                self.samples[sid] = s
                self.admitted_bags[f"{box.box_id}|{bid}"] = sid
                admitted.append({"bag_id": bid, "sample_id": sid, "category": cat})
            arrival_id = self._next_id("ARR")
            self.boxes_admitted[box.box_id] = arrival_id
            self._log("arrival_registered", {
                "arrival_id": arrival_id, "box_id": box.box_id,
                "samples": admitted,
            })
            return {"arrival_id": arrival_id, "box_id": box.box_id,
                    "registered": len(admitted), "samples": admitted,
                    "loanable": True}

        return self._guarded(request_no, payload, _do)

    # ============================================================ 2. reservations
    def submit_loan(self, request_no: str, borrower: str, start_day: str,
                    return_day: str, booths: List[dict]) -> dict:
        payload = {"borrower": borrower, "start_day": start_day,
                   "return_day": return_day, "booths": booths}

        def _do():
            sd, rd = self._validate_window(start_day, return_day)
            if not booths:
                raise LoanConflict("a reservation needs at least one booth")
            booth_recs: List[Booth] = []
            seen = set()
            for b in booths:
                bid = b.get("booth_id")
                cats = b.get("categories") or []
                if not bid or bid in seen:
                    raise LoanConflict("each booth needs a unique booth_id")
                if not cats or not all(isinstance(c, str) and c.strip() for c in cats):
                    raise LoanConflict(f"booth {bid} must list at least one acceptable category")
                seen.add(bid)
                booth_recs.append(Booth(booth_id=bid, categories=list(cats)))
            loan_id = self._next_id("LOAN")
            loan = Loan(
                loan_id=loan_id, seq=len([l for l in self.loans.values()]) + 1,
                borrower=borrower, start_day=sd, return_day=rd,
                booths=booth_recs, status=L_WAITLIST,
                registered_at=self.clock.tick(),
            )
            self.loans[loan_id] = loan
            self._log("loan_submitted", {
                "loan_id": loan_id, "borrower": borrower,
                "start_day": sd, "return_day": rd,
                "booths": [asdict(b) for b in booth_recs],
            })
            self._recompute()
            return self._loan_view(loan)

        return self._guarded(request_no, payload, _do)

    def cancel_loan(self, request_no: str, loan_id: str) -> dict:
        payload = {"loan_id": loan_id}

        def _do():
            loan = self._loan(loan_id)
            if loan.status in (L_PICKED_UP, L_RETURNED):
                raise LoanConflict(
                    f"loan {loan_id} is {loan.status}; only reservations not yet "
                    "collected can be cancelled"
                )
            if loan.status in (L_CANCELLED, L_NOSHOW):
                raise LoanConflict(f"loan {loan_id} is already {loan.status}")
            loan.status = L_CANCELLED
            loan.assignment = {}
            self._log("loan_cancelled", {"loan_id": loan_id})
            self._recompute()
            return self._loan_view(loan)

        return self._guarded(request_no, payload, _do)

    # ============================================================ 4. pickup (whole-order handover)
    def pickup(self, request_no: str, loan_id: str,
               handover: List[dict]) -> dict:
        """handover: [{"booth_id", "sample_id"}] — one entry per booth."""
        payload = {"loan_id": loan_id, "handover": handover}

        def _do():
            loan = self._loan(loan_id)
            if loan.status != L_SCHEDULED:
                raise LoanConflict(
                    f"loan {loan_id} is {loan.status}; only scheduled reservations "
                    "can collect, and only on their start day"
                )
            if self.today != loan.start_day:
                raise LoanConflict(
                    f"collection for loan {loan_id} is only on its start day "
                    f"{loan.start_day}; today is {self.today}"
                )
            booth_ids = [b.booth_id for b in loan.booths]
            handed: Dict[str, str] = {}
            seen_samples = set()
            for h in handover:
                bid = h.get("booth_id")
                sid = h.get("sample_id")
                if bid not in booth_ids:
                    raise LoanConflict(f"booth {bid} does not belong to loan {loan_id}")
                if bid in handed:
                    raise LoanConflict(f"booth {bid} handed more than once")
                sample = self.samples.get(sid)
                if sample is None:
                    raise LoanConflict(f"sample {sid} is unknown to the warehouse")
                if sample.location != S_IN:
                    raise LoanConflict(f"sample {sid} is not physically in the warehouse")
                booth = next(b for b in loan.booths if b.booth_id == bid)
                if sample.category not in booth.categories:
                    raise LoanConflict(
                        f"sample {sid} category {sample.category} does not match "
                        f"booth {bid} acceptable categories {booth.categories}"
                    )
                if sid in seen_samples:
                    raise LoanConflict(f"sample {sid} handed to two booths")
                seen_samples.add(sid)
                handed[bid] = sid
            missing = sorted(set(booth_ids) - set(handed))
            if missing:
                raise LoanConflict(
                    "whole-order handover required; booths missing: " + ", ".join(missing)
                )
            # All checks (including the impact on other reservations) run
            # BEFORE any mutation, so a refusal can never leave a partial
            # handover behind.  Treat the handed pieces as a hard occupation
            # and prove every other already-scheduled reservation survives.
            if not self._others_still_satisfiable(loan, handed):
                raise LoanConflict(
                    "handover refused: it would make another already-scheduled "
                    "reservation unsatisfiable"
                )
            receipt_id = self._next_id("RCP")
            receipt = HandoverReceipt(
                receipt_id=receipt_id, loan_id=loan_id, borrower=loan.borrower,
                outbound_day=self.today, start_day=loan.start_day,
                return_day=loan.return_day, handed=dict(handed),
                returned={sid: False for sid in handed.values()},
            )
            self.receipts[receipt_id] = receipt
            loan.status = L_PICKED_UP
            loan.assignment = dict(handed)
            loan.receipt_id = receipt_id
            for sid in handed.values():
                s = self.samples[sid]
                s.location = S_OUT
                s.loan_id_when_out = loan_id
                s.promised_return = loan.return_day
                s.overdue = False
            self._log("samples_handed_over", {
                "receipt_id": receipt_id, "loan_id": loan_id,
                "outbound_day": self.today, "handed": dict(handed),
            })
            self._recompute()
            return {"receipt_id": receipt_id, "loan_id": loan_id,
                    "outbound_day": receipt.outbound_day,
                    "return_day": receipt.return_day,
                    "handed": dict(handed)}

        return self._guarded(request_no, payload, _do)

    def _others_still_satisfiable(self, exclude_loan: Loan,
                                  handed: Dict[str, str]) -> bool:
        """Re-run the ordered scheduling judgement with this handover treated
        as a hard occupation.  Every reservation that was scheduled before the
        handover must remain placeable.  `handed` maps booth -> sample for the
        reservation being collected; its pieces occupy [start, return)."""
        hard = self._hard_intervals()
        for sid in handed.values():
            hard.setdefault(sid, []).append(
                (exclude_loan.start_day, exclude_loan.return_day)
            )
        ordered = sorted(
            (l for l in self.loans.values() if l.status in (L_WAITLIST, L_SCHEDULED)),
            key=lambda l: l.seq,
        )
        for loan in ordered:
            if loan.loan_id == exclude_loan.loan_id:
                continue
            was_scheduled = loan.status == L_SCHEDULED
            assignment = self._match_booths(loan, hard)
            if assignment is None:
                if was_scheduled:
                    return False
                continue
            for booth_id, sid in assignment.items():
                hard.setdefault(sid, []).append((loan.start_day, loan.return_day))
        return True

    # ============================================================ 5. piece-by-piece return
    def return_samples(self, request_no: str, loan_id: str,
                       sample_ids: List[str]) -> dict:
        payload = {"loan_id": loan_id, "sample_ids": sorted(sample_ids)}

        def _do():
            loan = self._loan(loan_id)
            if loan.status not in (L_PICKED_UP,):
                raise LoanConflict(
                    f"loan {loan_id} is {loan.status}; nothing out to return"
                )
            receipt = self.receipts.get(loan.receipt_id or "")
            if receipt is None:
                raise LoanConflict(f"loan {loan_id} has no handover receipt")
            ids = list(sample_ids)
            if not ids:
                raise LoanConflict("return needs at least one sample id")
            for sid in ids:
                if sid not in receipt.handed.values():
                    raise LoanConflict(
                        f"sample {sid} is not on receipt {receipt.receipt_id} of loan {loan_id}"
                    )
                if receipt.returned.get(sid):
                    raise LoanConflict(f"sample {sid} of loan {loan_id} already returned")
            day = self.today
            for sid in ids:
                receipt.returned[sid] = True
                s = self.samples[sid]
                s.location = S_IN
                s.loan_id_when_out = None
                s.promised_return = None
                s.overdue = False
            return_id = self._next_id("RET")
            rec = ReturnRecord(return_id=return_id, receipt_id=receipt.receipt_id,
                               loan_id=loan_id, sample_ids=list(ids), day=day,
                               at=self.clock.tick())
            self.returns.append(rec)
            fully_back = receipt.all_returned
            if fully_back:
                loan.status = L_RETURNED
            self._log("samples_returned", {
                "return_id": return_id, "receipt_id": receipt.receipt_id,
                "loan_id": loan_id, "sample_ids": list(ids), "day": day,
                "loan_status": loan.status,
            })
            self._recompute()
            return {"return_id": return_id, "loan_id": loan_id,
                    "receipt_id": receipt.receipt_id, "day": day,
                    "returned": list(ids),
                    "still_unreturned": receipt.unreturned_samples(),
                    "loan_status": loan.status}

        return self._guarded(request_no, payload, _do)

    # ============================================================ 6. business day
    def advance_day(self, request_no: str, steps: int = 1) -> dict:
        payload = {"steps": int(steps)}

        def _do():
            if not isinstance(steps, int) or isinstance(steps, bool) or steps <= 0:
                raise LoanConflict("steps must be a positive integer")
            d = date.fromisoformat(self.today)
            new_no_show = []
            overdue_now = []
            for _ in range(steps):
                d = d + timedelta(days=1)
                self.today = self._iso(d)
                # 失约: scheduled reservation whose start day has passed.
                for loan in self.loans.values():
                    if loan.status == L_SCHEDULED and loan.start_day < self.today:
                        loan.status = L_NOSHOW
                        loan.assignment = {}
                        new_no_show.append(loan.loan_id)
                        self._log("loan_no_show", {
                            "loan_id": loan.loan_id, "start_day": loan.start_day,
                            "day": self.today,
                        })
                # 逾期: pieces promised back by today but not physically here.
                for s in self.samples.values():
                    if (s.location == S_OUT and not s.overdue
                            and s.promised_return is not None
                            and s.promised_return <= self.today):
                        s.overdue = True
                        overdue_now.append(s.sample_id)
                        self._log("sample_overdue", {
                            "sample_id": s.sample_id,
                            "promised_return": s.promised_return,
                            "day": self.today,
                        })
            self._recompute()
            return {"today": self.today, "new_no_show": new_no_show,
                    "overdue_now": overdue_now}

        return self._guarded(request_no, payload, _do)

    # ============================================================ scheduling core
    def _validate_window(self, start_day: str, return_day: str) -> Tuple[str, str]:
        try:
            sd = date.fromisoformat(start_day)
            rd = date.fromisoformat(return_day)
        except (TypeError, ValueError):
            raise LoanConflict("days must be ISO YYYY-MM-DD")
        if rd <= sd:
            raise LoanConflict("return_day must be after start_day")
        if start_day < self.today:
            raise LoanConflict(
                f"start_day {start_day} is in the past; today is {self.today}"
            )
        return start_day, return_day

    @staticmethod
    def _overlaps(a_start: str, a_end: str, b_start: str, b_end: str) -> bool:
        # Half-open intervals [start, end); touching at a boundary is allowed.
        return a_start < b_end and b_start < a_end

    def _hard_intervals(self) -> Dict[str, List[Tuple[str, str]]]:
        """Occupations planning can never move: handed-out pieces (with their
        promised/actual return horizon) and flagged-overdue pieces."""
        hard: Dict[str, List[Tuple[str, str]]] = {}
        for s in self.samples.values():
            if s.location != S_OUT:
                continue
            if s.overdue:
                # Removed from planning availability until physically returned.
                hard.setdefault(s.sample_id, []).append((self.today, FAR))
            else:
                # Out now, but expected back on the promised return day: the
                # piece may be planned from that day onward.
                hard.setdefault(s.sample_id, []).append(
                    (self.today, s.promised_return or FAR)
                )
        return hard

    def _match_booths(self, loan: Loan,
                      hard: Dict[str, List[Tuple[str, str]]]
                      ) -> Optional[Dict[str, str]]:
        """Find a sample for every booth of `loan` simultaneously.

        A sample is usable when its category matches the booth and none of its
        hard occupations overlaps [start_day, return_day).  Booth-to-sample
        matching is a bipartite assignment; Kuhn's algorithm guarantees a
        whole-order solution whenever one exists.
        """
        adj: Dict[str, List[str]] = {}
        for booth in loan.booths:
            choices = []
            for sid, s in self.samples.items():
                if s.category not in booth.categories:
                    continue
                blocked = False
                for h_start, h_end in hard.get(sid, []):
                    if self._overlaps(loan.start_day, loan.return_day, h_start, h_end):
                        blocked = True
                        break
                if not blocked:
                    choices.append(sid)
            adj[booth.booth_id] = sorted(choices)

        match_sample: Dict[str, str] = {}

        def augment(booth_id: str, seen: set) -> bool:
            for sid in adj[booth_id]:
                if sid in seen:
                    continue
                seen.add(sid)
                if sid not in match_sample or augment(match_sample[sid], seen):
                    match_sample[sid] = booth_id
                    return True
            return False

        assignment: Dict[str, str] = {}
        for booth in loan.booths:
            if not augment(booth.booth_id, set()):
                return None
        for sid, booth_id in match_sample.items():
            assignment[booth_id] = sid
        return assignment

    def _recompute(self) -> None:
        """Re-judge every open reservation strictly in registration order.

        A reservation is scheduled only when all earlier reservations in THIS
        pass remain satisfiable at the same time and every one of its own
        booths can be filled.  Picked-up / cancelled / no-show reservations are
        out of the open set; their pieces live in the hard occupations.
        """
        hard = self._hard_intervals()
        ordered = sorted(
            (l for l in self.loans.values()
             if l.status in (L_WAITLIST, L_SCHEDULED)),
            key=lambda l: l.seq,
        )
        for loan in ordered:
            assignment = self._match_booths(loan, hard)
            if assignment is None:
                loan.status = L_WAITLIST
                loan.assignment = {}
                self._log("loan_waitlisted", {
                    "loan_id": loan.loan_id,
                    "start_day": loan.start_day, "return_day": loan.return_day,
                })
                continue
            changed = loan.assignment != assignment
            loan.status = L_SCHEDULED
            loan.assignment = assignment
            for booth_id, sid in assignment.items():
                hard.setdefault(sid, []).append((loan.start_day, loan.return_day))
            self._log("loan_scheduled", {
                "loan_id": loan.loan_id, "assignment": dict(assignment),
                "changed": changed,
            })

    # ============================================================ queries
    def _loan(self, loan_id: str) -> Loan:
        if loan_id not in self.loans:
            raise LoanConflict(f"unknown loan {loan_id}")
        return self.loans[loan_id]

    def _loan_view(self, loan: Loan) -> dict:
        return {
            "loan_id": loan.loan_id, "seq": loan.seq, "borrower": loan.borrower,
            "start_day": loan.start_day, "return_day": loan.return_day,
            "booths": [asdict(b) for b in loan.booths],
            "status": loan.status,
            "scheduled": loan.status == L_SCHEDULED,
            "assignment": dict(loan.assignment),
            "receipt_id": loan.receipt_id,
            "registered_at": loan.registered_at,
        }

    def list_loans(self, status: Optional[str] = None) -> List[dict]:
        out = [self._loan_view(l) for l in
               sorted(self.loans.values(), key=lambda l: l.seq)]
        if status:
            out = [v for v in out if v["status"] == status]
        return out

    def loan_status(self, loan_id: str) -> dict:
        """库管查询: 该单是已排上还是候补 (含完整排期视图)."""
        return self._loan_view(self._loan(loan_id))

    def list_receipts(self, include_returned: bool = True) -> List[dict]:
        out = []
        for r in self.receipts.values():
            if not include_returned and r.all_returned:
                continue
            out.append({
                "receipt_id": r.receipt_id, "loan_id": r.loan_id,
                "borrower": r.borrower, "outbound_day": r.outbound_day,
                "return_day": r.return_day, "handed": dict(r.handed),
                "returned": dict(r.returned),
                "unreturned_samples": r.unreturned_samples(),
                "complete": r.all_returned,
            })
        return sorted(out, key=lambda r: (r["outbound_day"], r["receipt_id"]))

    def unreturned_samples(self) -> List[dict]:
        """Every piece still physically out, with its receipt and overdue flag."""
        out = []
        for s in self.samples.values():
            if s.location != S_OUT:
                continue
            receipt_id = None
            for r in self.receipts.values():
                if s.sample_id in r.handed.values() and not r.returned.get(s.sample_id):
                    receipt_id = r.receipt_id
                    break
            out.append({
                "sample_id": s.sample_id, "category": s.category,
                "loan_id": s.loan_id_when_out, "receipt_id": receipt_id,
                "outbound_day": next(
                    (r.outbound_day for r in self.receipts.values()
                     if r.receipt_id == receipt_id), None),
                "promised_return": s.promised_return,
                "overdue": s.overdue,
            })
        return sorted(out, key=lambda x: (x["sample_id"]))

    def list_samples(self) -> List[dict]:
        return [asdict(s) for s in sorted(self.samples.values(),
                                          key=lambda s: s.sample_id)]

    def audit(self) -> dict:
        """Pure read-side invariant check over the durable desk state."""
        findings: List[str] = []
        # sample ids unique by construction; verify bag admission uniqueness.
        seen_bag: Dict[str, str] = {}
        for s in self.samples.values():
            key = f"{s.box_id}|{s.bag_id}"
            if key in seen_bag and seen_bag[key] != s.sample_id:
                findings.append(f"bag {key} admitted under two samples")
            seen_bag[key] = s.sample_id
        # receipts: handed pieces must really belong to the loan and be out/returned consistently.
        for r in self.receipts.values():
            loan = self.loans.get(r.loan_id)
            if loan is None:
                findings.append(f"receipt {r.receipt_id} references unknown loan {r.loan_id}")
                continue
            booth_cats = {b.booth_id: set(b.categories) for b in loan.booths}
            for booth_id, sid in r.handed.items():
                s = self.samples.get(sid)
                if s is None:
                    findings.append(f"receipt {r.receipt_id} hands unknown sample {sid}")
                    continue
                if s.category not in booth_cats.get(booth_id, set()):
                    findings.append(
                        f"receipt {r.receipt_id}: sample {sid} category mismatch at booth {booth_id}"
                    )
            if r.all_returned and loan.status != L_RETURNED:
                findings.append(
                    f"receipt {r.receipt_id} fully returned but loan {r.loan_id} "
                    f"is {loan.status}"
                )
        # location consistency.
        for s in self.samples.values():
            if s.location == S_OUT:
                on_receipt = any(
                    s.sample_id in r.handed.values() and not r.returned.get(s.sample_id)
                    for r in self.receipts.values()
                )
                if not on_receipt:
                    findings.append(f"sample {s.sample_id} marked on loan but on no open receipt")
        # scheduled reservations must carry a full, category-valid assignment.
        for loan in self.loans.values():
            if loan.status != L_SCHEDULED:
                continue
            if set(loan.assignment) != {b.booth_id for b in loan.booths}:
                findings.append(f"loan {loan.loan_id} scheduled without a full assignment")
        return {"today": self.today,
                "samples": len(self.samples), "loans": len(self.loans),
                "receipts": len(self.receipts), "returns": len(self.returns),
                "findings": findings, "ok": not findings}
