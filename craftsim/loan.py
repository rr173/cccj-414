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

  7. 借展押金担保账户 (guarantee / deposit accounts)
       Before collection, finance may group a fixed set of not-yet-started
       scheduled/waitlist reservations into ONE guarantee account and register
       the sample ids the account may back together with a positive integer
       per-piece compensation cap (all money is integer 分).  A loan joins at
       most one account; the membership and caps are fixed at opening.
       Finance then registers contributions one by one: a unique id inside the
       account, the sponsor (original payee), a positive integer amount and a
       fixed scope (one or more member loans this contribution may back).
       At a guaranteed pickup every handed sample must carry a registered cap
       and the current remaining balances of the account's contributions must
       be able to cover, under each contribution's scope, the caps of the new
       pieces together with every still-out account piece (a scope-aware flow
       feasibility check; residual cover may be rearranged between eligible
       contributions).  A contribution may be refunded early only when the
       refund leaves that same coverage feasible; the whole refund is refused
       otherwise.  On a guaranteed return the keeper supplies each recovered
       piece's final compensation (0 for intact, never above its cap); the
       piece's cap occupation is released and the compensation is actually
       deducted from the scoped contributions in a deterministic priority
       order (sample id lexicographic, then contribution registration order),
       each step taking the largest deduction that still pays the whole batch
       and keeps the remaining out pieces fully backed.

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
import os
import threading
from collections import deque
from dataclasses import dataclass, field, asdict

try:  # POSIX only; the simulation target is Linux.  Fall back to the
    # in-process RLock on platforms without fcntl.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None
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


# Money is always integer cents (分); the simulation never uses fractional money.
def _positive_cents(value: Any, what: str) -> int:
    """Validate a positive integer amount in cents (booleans are not ints)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise LoanConflict(f"{what} must be a positive integer number of cents")
    if value <= 0:
        raise LoanConflict(f"{what} must be a positive integer number of cents")
    return value


def _nonnegative_cents(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise LoanConflict(f"{what} must be a non-negative integer number of cents")
    if value < 0:
        raise LoanConflict(f"{what} must be a non-negative integer number of cents")
    return value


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
    # Guarantee account this reservation joined before collection (at most one).
    account_id: Optional[str] = None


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
    # Guarantee backing for this receipt (None for loans outside an account).
    account_id: Optional[str] = None
    # Snapshot of the per-sample compensation caps (cents) applied at handover.
    caps: Dict[str, int] = field(default_factory=dict)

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
    # sid -> final compensation actually assessed (cents); 0 = intact piece.
    compensations: Dict[str, int] = field(default_factory=dict)


# ============================================================ guarantee accounts
@dataclass
class DepositContribution:
    """One sponsor contribution inside a guarantee account.

    `guarantees` is the fixed scope: member loan ids this money may back.
    Money life-cycle in integer cents:
        remaining = amount - refunded - deducted
    where `refunded` is cash returned to the sponsor and `deducted` is
    compensation actually paid out on guaranteed returns.
    """
    contrib_id: str
    seq: int                      # registration order within the account (1-based)
    sponsor: str                  # 出资方 / original refund payee
    amount: int                   # registered amount (cents, positive)
    guarantees: List[str]         # fixed scope: account member loan ids
    refunded: int = 0
    deducted: int = 0

    @property
    def remaining(self) -> int:
        return self.amount - self.refunded - self.deducted


@dataclass
class RefundRecord:
    refund_id: str
    account_id: str
    contrib_id: str
    sponsor: str
    payee: str
    amount: int
    day: str
    at: str = ""


@dataclass
class DeductionLine:
    """One priority-ordered deduction from a contribution for one returned piece."""
    account_id: str
    return_id: str
    receipt_id: str
    loan_id: str
    sample_id: str
    contrib_id: str
    contrib_seq: int
    amount: int                   # cents actually deducted on this line
    priority: int                 # 1-based global order inside one return batch


@dataclass
class GuaranteeAccount:
    account_id: str
    loan_ids: List[str]                       # fixed member set, opening order
    caps: Dict[str, int]                      # sample_id -> positive cap (cents)
    opened_at: str = ""
    contributions: Dict[str, DepositContribution] = field(default_factory=dict)
    contrib_order: List[str] = field(default_factory=list)
    refunds: List[RefundRecord] = field(default_factory=list)
    deductions: List[DeductionLine] = field(default_factory=list)


# ================================================================= desk
class _Dinic:
    """Small integer-capacity max-flow (Dinic), stdlib only.

    Edges are mutable records ``[to, residual_cap, rev_index, initial_cap]``
    so a caller can read how much flow a particular added edge carries.
    """

    def __init__(self, n: int):
        self.g: List[List[list]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int) -> list:
        fwd = [v, cap, len(self.g[v]), cap]
        rev = [u, 0, len(self.g[u]), 0]
        self.g[u].append(fwd)
        self.g[v].append(rev)
        return fwd

    @staticmethod
    def flow_of(edge: list) -> int:
        return edge[3] - edge[1]

    def max_flow(self, s: int, t: int) -> int:
        n = len(self.g)
        total = 0
        inf = 10**30
        while True:
            level = [-1] * n
            level[s] = 0
            queue = deque([s])
            while queue:
                u = queue.popleft()
                for e in self.g[u]:
                    v, cap = e[0], e[1]
                    if cap > 0 and level[v] < 0:
                        level[v] = level[u] + 1
                        queue.append(v)
            if level[t] < 0:
                return total
            it = [0] * n

            def dfs(u: int, pushed: int) -> int:
                if u == t:
                    return pushed
                while it[u] < len(self.g[u]):
                    e = self.g[u][it[u]]
                    v, cap, rev = e[0], e[1], e[2]
                    if cap > 0 and level[v] == level[u] + 1:
                        sent = dfs(v, min(pushed, cap))
                        if sent:
                            e[1] -= sent
                            self.g[v][rev][1] += sent
                            return sent
                    it[u] += 1
                return 0

            while True:
                sent = dfs(s, inf)
                if not sent:
                    break
                total += sent


def _joint_feasible(*, cids: List[str], balances: Dict[str, int],
                   comp_demands: List[Tuple[Any, int]],
                   comp_edges: List[Tuple[int, Any]],
                   obligations: List[Tuple[str, int]],
                   scope: Any,
                   net_holder: Optional[dict] = None) -> bool:
    """Scope-aware feasibility of one combined money problem.

    Two kinds of fixed demands share the contribution balances:

      * compensation demands ``comp_demands``: ``(key, cents)`` that THIS return
        must pay in full, routed only over ``comp_edges`` ``(contrib_index, key)``
        (the still-unfixed priority slots);
      * coverage obligations ``obligations``: ``(loan_id, cap_cents)`` for the
        pieces still out after this return, routed over every contribution whose
        fixed scope contains the loan (``scope(loan_id) -> set[contrib_index]``).

    Source -> contribution capacities are the residual balances.  Feasible iff
    an integral flow saturates every demand.  When ``net_holder`` is given it
    receives the built ``_Dinic`` and the node layout so callers can read edge
    flows (used to anchor the greedy maximum search).
    """
    n_c = len(cids)
    demand_keys = [k for k, _ in comp_demands]
    key_index = {k: i for i, k in enumerate(demand_keys)}
    n_k = len(comp_demands)
    n_o = len(obligations)
    s = 0
    c0 = 1
    k0 = c0 + n_c
    o0 = k0 + n_k
    t = o0 + n_o
    net = _Dinic(t + 1)
    for j, cid in enumerate(cids):
        net.add_edge(s, c0 + j, max(0, int(balances.get(cid, 0))))
    for i, (_, q) in enumerate(comp_demands):
        if q > 0:
            net.add_edge(k0 + i, t, q)
    for oi, (_, cap) in enumerate(obligations):
        if cap > 0:
            net.add_edge(o0 + oi, t, cap)
    comp_handles: Dict[Tuple[int, Any], list] = {}
    for j, key in comp_edges:
        if key not in key_index:
            continue
        q = dict(comp_demands)[key]
        if q <= 0:
            continue
        h = net.add_edge(c0 + j, k0 + key_index[key], q)
        comp_handles[(j, key)] = h
    obl_handles: Dict[Tuple[int, int], list] = {}
    for oi, (loan_id, cap) in enumerate(obligations):
        if cap <= 0:
            continue
        for j in scope(loan_id):
            obl_handles[(j, oi)] = net.add_edge(c0 + j, o0 + oi, cap)
    required = sum(q for _, q in comp_demands) + sum(cap for _, cap in obligations)
    flow = net.max_flow(s, t)
    if net_holder is not None:
        net_holder.update({"net": net, "layout": (s, c0, k0, o0, t),
                           "comp_handles": comp_handles, "obl_handles": obl_handles})
    return flow == required


def plan_return_deductions(contrib_rows: List[dict],
                           items: List[dict],
                           other_obligations: List[Tuple[str, int]]
                           ) -> Optional[dict]:
    """Compute the deterministic priority deduction plan for one return batch.

    `contrib_rows`: ``[{"cid", "seq", "scopes": set(loan_id), "R": remaining}]``
    (already ordered however; sorted here by registration seq).
    `items`: the batch pieces sorted by sample id, each
    ``{"sid", "loan", "p": final_compensation}`` with ``0 <= p <= cap``.
    `other_obligations`: ``[(loan_id, cap)]`` for account pieces still out
    AFTER this batch is released.

    Priority slots are ``(sample id lexicographic, contribution registration
    order among contributors scoped to that item's loan)``.  At every slot the
    deduction is the largest integer that leaves a feasible completion of all
    batch compensation plus full coverage of the other out pieces.  The result
    is the lexicographically maximal feasible deduction vector (verified by
    exhaustive brute-force comparison over thousands of small random instances).

    Returns ``{"slots": [{"t", "cid", "sid", "amount"}], "balances": {cid: R'}}``
    or ``None`` when no settlement can satisfy the safety constraints.
    """
    cids = [r["cid"] for r in sorted(contrib_rows, key=lambda r: r["seq"])]
    j_of = {cid: j for j, cid in enumerate(cids)}
    row_by_cid = {r["cid"]: r for r in contrib_rows}

    def scope(loan_id: str) -> set:
        return {j_of[r["cid"]] for r in contrib_rows if loan_id in r["scopes"]}

    slots: List[dict] = []
    for k, item in enumerate(items):
        elig = sorted((r for r in contrib_rows if item["loan"] in r["scopes"]),
                      key=lambda r: r["seq"])
        for r in elig:
            slots.append({"t": len(slots), "k": k, "sid": item["sid"],
                          "cid": r["cid"], "j": j_of[r["cid"]]})

    balances = {cid: int(row_by_cid[cid]["R"]) for cid in cids}
    unpaid = [int(it["p"]) for it in items]
    chosen: List[int] = []

    def completion_ok(t: int, fixed_x: Optional[int]) -> bool:
        """Feasibility of the residual problem after slot t gets `fixed_x`.

        `fixed_x is None` means the current slot stays free (anchor network).
        """
        b2 = dict(balances)
        q2 = list(unpaid)
        if fixed_x is not None:
            sl = slots[t]
            b2[sl["cid"]] -= fixed_x
            q2[sl["k"]] -= fixed_x
        demands = [(k, q2[k]) for k in range(len(items)) if q2[k] > 0]
        if fixed_x is None:
            edges = [(sl["j"], sl["k"]) for sl in slots[t:]]
        else:
            edges = [(sl["j"], sl["k"]) for sl in slots[t + 1:]]
        return _joint_feasible(cids=cids, balances=b2, comp_demands=demands,
                               comp_edges=edges, obligations=other_obligations,
                               scope=scope)

    for t, sl in enumerate(slots):
        k, cid = sl["k"], sl["cid"]
        upper = min(unpaid[k], balances[cid])
        if upper <= 0:
            best = 0
        elif completion_ok(t, upper):
            best = upper
        else:
            # The feasible fixed-value projections form an integer interval;
            # get one feasible anchor value from the free-current-edge flow,
            # then binary-search the upper endpoint inside [anchor, upper].
            holder: dict = {}
            demands0 = [(kk, unpaid[kk]) for kk in range(len(items)) if unpaid[kk] > 0]
            edges0 = [(s["j"], s["k"]) for s in slots[t:]]
            ok = _joint_feasible(cids=cids, balances=balances,
                                 comp_demands=demands0, comp_edges=edges0,
                                 obligations=other_obligations, scope=scope,
                                 net_holder=holder)
            if not ok:
                return None
            cur_handle = holder["comp_handles"].get((sl["j"], k))
            x0 = _Dinic.flow_of(cur_handle) if cur_handle is not None else 0
            lo, hi = x0, upper
            best = x0
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if completion_ok(t, mid):
                    best = mid
                    lo = mid
                else:
                    hi = mid - 1
        if not completion_ok(t, best):
            return None
        balances[cid] -= best
        unpaid[k] -= best
        chosen.append(best)
        sl["amount"] = best

    if any(q != 0 for q in unpaid):
        return None
    # Final hard gate: remaining balances must back every other out piece.
    if not _joint_feasible(cids=cids, balances=balances, comp_demands=[],
                           comp_edges=[], obligations=other_obligations,
                           scope=scope):
        return None
    return {"slots": slots, "balances": balances}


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
        self.accounts: Dict[str, GuaranteeAccount] = {}
        self._counters: Dict[str, int] = {}
        self._boot()

    # ============================================================ boot / durability
    def _boot(self) -> None:
        raw = self.disk.read(STATE_DOC, default=None)
        if not raw:
            self._persist()
            return
        self._load_state(raw)

    def _load_state(self, raw: dict) -> None:
        """Rebuild every in-memory record from the authoritative document.

        Called at boot and again inside each guarded write while holding the
        process/file locks, so a desk that was constructed earlier (or another
        process) can never read-modify-write a stale full document.
        """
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
        self.accounts = {}
        for aid, av in raw.get("accounts", {}).items():
            av = dict(av)
            av["contributions"] = {
                cid: DepositContribution(**cv)
                for cid, cv in av.get("contributions", {}).items()
            }
            av["refunds"] = [RefundRecord(**r) for r in av.get("refunds", [])]
            av["deductions"] = [DeductionLine(**d) for d in av.get("deductions", [])]
            self.accounts[aid] = GuaranteeAccount(**av)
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
            "accounts": {k: asdict(v) for k, v in self.accounts.items()},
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
        """Serialise every write, enforce request-id idempotency, commit once.

        An in-process RLock serialises threads sharing this desk; an advisory
        ``flock`` on the desk directory serialises separate processes opening the
        same disk.  The business change and the request record are written in
        ONE atomic document, so physical handover/return and the corresponding
        money movements can never commit on only one side.
        """
        if not request_no or not isinstance(request_no, str):
            raise LoanConflict("write operations require a non-empty request_no")
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False)
        fingerprint = stable_hash(body)
        with self._lock:
            lock_fh = open(os.path.join(self.disk.root, ".desk.lock"), "w",
                           encoding="utf-8")
            try:
                if fcntl is not None:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                # Re-read the authoritative document under the lock so this
                # call builds on the latest commit (threads in this process and
                # other processes alike) instead of a boot-time snapshot.
                latest = self.disk.read(STATE_DOC, default=None)
                if latest is not None:
                    self._load_state(latest)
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
            finally:
                if fcntl is not None:
                    try:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                lock_fh.close()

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
            # Guarantee gate: an account loan may only hand over samples that
            # carry a registered cap, and the account's scoped contribution
            # balances must cover the new pieces PLUS every still-out account
            # piece.  Computed fully before any mutation.
            g_account, g_caps = self._pickup_guarantee_check(loan, handed)
            receipt_id = self._next_id("RCP")
            receipt = HandoverReceipt(
                receipt_id=receipt_id, loan_id=loan_id, borrower=loan.borrower,
                outbound_day=self.today, start_day=loan.start_day,
                return_day=loan.return_day, handed=dict(handed),
                returned={sid: False for sid in handed.values()},
                account_id=g_account.account_id if g_account else None,
                caps=dict(g_caps),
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
                "guarantee_account": receipt.account_id,
                "guarantee_caps": dict(g_caps),
            })
            self._recompute()
            result = {"receipt_id": receipt_id, "loan_id": loan_id,
                      "outbound_day": receipt.outbound_day,
                      "return_day": receipt.return_day,
                      "handed": dict(handed)}
            if g_account is not None:
                result["guarantee_account_id"] = g_account.account_id
                result["guarantee_caps"] = dict(g_caps)
                result["coverage"] = self._coverage_view(g_account)
            return result

        return self._guarded(request_no, payload, _do)

    def _pickup_guarantee_check(self, loan: Loan, handed: Dict[str, str]
                                ) -> Tuple[Optional[GuaranteeAccount], Dict[str, int]]:
        """Validate caps + scope-aware coverage for a guaranteed handover.

        Returns ``(account, {sid: cap})`` for the handed pieces, or
        ``(None, {})`` when the loan is not in any guarantee account.
        """
        if not loan.account_id:
            return None, {}
        account = self.accounts.get(loan.account_id)
        if account is None:
            raise LoanConflict(
                f"loan {loan.loan_id} references missing guarantee account "
                f"{loan.account_id}")
        caps_snapshot: Dict[str, int] = {}
        for sid in handed.values():
            cap = account.caps.get(sid)
            if cap is None:
                raise LoanConflict(
                    f"sample {sid} is not registered with a compensation cap in "
                    f"guarantee account {account.account_id}; it cannot be handed "
                    "over under the deposit guarantee"
                )
            caps_snapshot[sid] = cap
        balances = {cid: c.remaining for cid, c in account.contributions.items()}
        obligations = self._account_obligations(account)
        # The pieces being handed now are not on any open receipt yet.
        obligations.extend(
            (sid, loan.loan_id, caps_snapshot[sid]) for sid in handed.values()
        )
        if not self._coverage_feasible(account, balances, obligations):
            raise LoanConflict(
                f"handover refused for loan {loan.loan_id}: the account's "
                "contribution balances cannot simultaneously cover the new "
                "samples and all previously unreturned account samples within "
                "each contribution's guarantee scope"
            )
        return account, caps_snapshot

    # ---- guarantee coverage core ----------------------------------------
    def _coverage_feasible(self, account: GuaranteeAccount,
                           balances: Dict[str, int],
                           obligations: List[Tuple[str, str, int]]) -> bool:
        """`obligations`: [(sample_id, loan_id, cap_cents)]."""
        cids = list(account.contrib_order)
        j_of = {cid: j for j, cid in enumerate(cids)}

        def scope(loan_id: str) -> set:
            return {j_of[cid] for cid in cids
                    if loan_id in account.contributions[cid].guarantees}

        return _joint_feasible(
            cids=cids, balances=balances, comp_demands=[], comp_edges=[],
            obligations=[(loan_id, cap) for _, loan_id, cap in obligations],
            scope=scope,
        )

    def _account_obligations(self, account: GuaranteeAccount,
                             exclude_samples: Optional[set] = None
                             ) -> List[Tuple[str, str, int]]:
        """Current cap obligations of every still-unreturned account piece.

        Returns ``[(sample_id, loan_id, cap)]`` derived from immutable handover
        receipts (a piece re-lent under a new receipt is counted separately).
        """
        exclude = exclude_samples or set()
        out: List[Tuple[str, str, int]] = []
        for lid in account.loan_ids:
            loan = self.loans.get(lid)
            if loan is None or not loan.receipt_id:
                continue
            receipt = self.receipts.get(loan.receipt_id)
            if receipt is None:
                continue
            for sid in receipt.handed.values():
                if receipt.returned.get(sid) or sid in exclude:
                    continue
                cap = account.caps.get(sid)
                if cap is None:
                    # Pickup would have refused this; treat as a hard state error.
                    raise LoanConflict(
                        f"account {account.account_id} has an out sample {sid} "
                        "without a registered cap")
                out.append((sid, lid, cap))
        return out

    def _coverage_allocation(self, account: GuaranteeAccount,
                             balances: Dict[str, int],
                             obligations: List[Tuple[str, str, int]]
                             ) -> Optional[Dict[str, List[dict]]]:
        """One feasible scope-respecting backing arrangement (advisory).

        Runs the same flow as the gate and reads the contribution->obligation
        flows.  Returns ``{sample_id: [{"contrib_id", "amount"}, ...]}`` or
        ``None`` when no arrangement exists.
        """
        cids = list(account.contrib_order)
        j_of = {cid: j for j, cid in enumerate(cids)}

        def scope(loan_id: str) -> set:
            return {j_of[cid] for cid in cids
                    if loan_id in account.contributions[cid].guarantees}

        holder: dict = {}
        ok = _joint_feasible(
            cids=cids, balances=balances, comp_demands=[], comp_edges=[],
            obligations=[(loan_id, cap) for _, loan_id, cap in obligations],
            scope=scope, net_holder=holder,
        )
        if not ok:
            return None
        _, _, _, _, _ = holder["layout"]
        alloc: Dict[str, List[dict]] = {sid: [] for sid, _, _ in obligations}
        for (j, oi), handle in holder["obl_handles"].items():
            amount = _Dinic.flow_of(handle)
            if amount > 0:
                sid = obligations[oi][0]
                alloc[sid].append({"contrib_id": cids[j], "amount": amount})
        return alloc

    def _coverage_view(self, account: GuaranteeAccount) -> dict:
        balances = {cid: c.remaining for cid, c in account.contributions.items()}
        obligations = self._account_obligations(account)
        ok = self._coverage_feasible(account, balances, obligations)
        alloc = self._coverage_allocation(account, balances, obligations) if ok else None
        return {
            "account_id": account.account_id,
            "covered": ok,
            "required_cents": sum(cap for _, _, cap in obligations),
            "balance_cents": sum(balances.values()),
            "obligations": [{"sample_id": sid, "loan_id": lid, "cap_cents": cap}
                            for sid, lid, cap in sorted(obligations)],
            "feasible_allocation": alloc or {},
        }

    def _max_refundable(self, account: GuaranteeAccount,
                        contrib_id: str) -> int:
        """Largest refund from one contribution that keeps full cover."""
        contrib = account.contributions[contrib_id]
        ceiling = contrib.remaining
        obligations = self._account_obligations(account)

        def ok_at(refund: int) -> bool:
            balances = {cid: c.remaining for cid, c in account.contributions.items()}
            balances[contrib_id] = ceiling - refund
            return self._coverage_feasible(account, balances, obligations)

        if not ok_at(0):
            # Durable invariant broken; do not advertise a positive number.
            return 0
        lo, hi = 0, ceiling
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if ok_at(mid):
                lo = mid
            else:
                hi = mid - 1
        return lo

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
    @staticmethod
    def _normalize_compensations(compensations: Any) -> Optional[Dict[str, int]]:
        """Normalize the keeper's per-piece final payouts to ``{sid: cents}``.

        Accepted forms: ``{sample_id: cents}`` or a list of
        ``{"sample_id", "compensation"|"amount"}``.  ``None`` means "all intact
        (zero)" and is only used for loans outside a guarantee account.
        """
        if compensations is None:
            return None
        out: Dict[str, int] = {}
        if isinstance(compensations, dict):
            for sid, amount in compensations.items():
                out[str(sid)] = _nonnegative_cents(amount, f"compensation of {sid}")
        elif isinstance(compensations, (list, tuple)):
            for item in compensations:
                if not isinstance(item, dict):
                    raise LoanConflict("compensation entries must be objects")
                sid = str(item.get("sample_id", "")).strip()
                if not sid:
                    raise LoanConflict("each compensation entry needs a sample_id")
                amount = item.get("compensation", item.get("amount", 0))
                out[sid] = _nonnegative_cents(amount, f"compensation of {sid}")
        else:
            raise LoanConflict("compensations must be a mapping or a list of entries")
        return out

    def return_samples(self, request_no: str, loan_id: str,
                       sample_ids: List[str],
                       compensations: Any = None) -> dict:
        """Return pieces against the original receipt.

        For a loan inside a guarantee account, ``compensations`` gives the final
        payout (integer cents) per returned sample; intact pieces are 0 and no
        payout may exceed the piece's registered cap.  The return releases each
        piece's cap occupation and deducts the payouts from the scoped
        contributions with the mandated priority order, keeping the remaining
        out pieces fully covered.  Loans outside an account keep the plain
        physical-return behaviour.
        """
        comp_map = self._normalize_compensations(compensations)
        payload = {"loan_id": loan_id, "sample_ids": sorted(sample_ids),
                   "compensations": comp_map}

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

            account_id = receipt.account_id or loan.account_id
            settlement = None
            comp_for_return: Dict[str, int] = {}
            if account_id:
                account = self.accounts.get(account_id)
                if account is None:
                    raise LoanConflict(
                        f"loan {loan_id} references missing guarantee account {account_id}")
                # Resolve every returned piece's final payout and cap.
                items: List[dict] = []
                for sid in sorted(ids):  # sample-id lexicographic priority
                    cap = account.caps.get(sid)
                    if cap is None:
                        raise LoanConflict(
                            f"returned sample {sid} has no cap in account {account_id}")
                    p = 0 if comp_map is None else comp_map.get(sid, 0)
                    if p > cap:
                        raise LoanConflict(
                            f"final compensation {p} cents for sample {sid} exceeds "
                            f"its cap {cap} cents")
                    comp_for_return[sid] = p
                    items.append({"sid": sid, "loan": loan_id, "p": p})
                # Other still-out account pieces (this batch is released).
                other_obl = [(lid, cap) for _, lid, cap
                             in self._account_obligations(account, exclude_samples=set(ids))]
                contrib_rows = [{
                    "cid": cid, "seq": c.seq, "scopes": set(c.guarantees),
                    "R": c.remaining,
                } for cid, c in account.contributions.items()]
                plan = plan_return_deductions(contrib_rows, items, other_obl)
                if plan is None:
                    raise LoanConflict(
                        "return settlement refused: the compensation cannot be "
                        "deducted from the scoped contributions while keeping all "
                        "remaining out samples fully covered")
                settlement = (account, plan, items)

            day = self.today
            return_id = self._next_id("RET")
            # ---- commit phase: all planning already succeeded; mutate once ----
            for sid in ids:
                receipt.returned[sid] = True
                s = self.samples[sid]
                s.location = S_IN
                s.loan_id_when_out = None
                s.promised_return = None
                s.overdue = False
            rec = ReturnRecord(return_id=return_id, receipt_id=receipt.receipt_id,
                               loan_id=loan_id, sample_ids=list(ids), day=day,
                               at=self.clock.tick(),
                               compensations=dict(comp_for_return) if account_id
                               else dict(comp_map or {}))
            self.returns.append(rec)

            deduction_views: List[dict] = []
            if settlement is not None:
                account, plan, items = settlement
                for slot in plan["slots"]:
                    x = int(slot["amount"])
                    if x <= 0:
                        continue
                    c = account.contributions[slot["cid"]]
                    line = DeductionLine(
                        account_id=account.account_id, return_id=return_id,
                        receipt_id=receipt.receipt_id, loan_id=loan_id,
                        sample_id=slot["sid"], contrib_id=slot["cid"],
                        contrib_seq=c.seq, amount=x, priority=slot["t"] + 1)
                    account.deductions.append(line)
                    c.deducted += x
                    deduction_views.append({
                        "priority": line.priority, "sample_id": slot["sid"],
                        "contrib_id": slot["cid"], "sponsor": c.sponsor,
                        "contrib_seq": c.seq, "amount_cents": x,
                    })
                self._log("guaranteed_return_settled", {
                    "return_id": return_id, "receipt_id": receipt.receipt_id,
                    "account_id": account.account_id, "loan_id": loan_id,
                    "compensations": comp_for_return,
                    "deductions": deduction_views,
                })
            fully_back = receipt.all_returned
            if fully_back:
                loan.status = L_RETURNED
            self._log("samples_returned", {
                "return_id": return_id, "receipt_id": receipt.receipt_id,
                "loan_id": loan_id, "sample_ids": list(ids), "day": day,
                "loan_status": loan.status,
                "compensations": comp_for_return,
            })
            self._recompute()
            result = {"return_id": return_id, "loan_id": loan_id,
                      "receipt_id": receipt.receipt_id, "day": day,
                      "returned": list(ids),
                      "still_unreturned": receipt.unreturned_samples(),
                      "loan_status": loan.status}
            if account_id:
                result["guarantee_account_id"] = account_id
                result["compensations"] = dict(comp_for_return)
                result["deductions"] = deduction_views
                result["coverage"] = self._coverage_view(account)
                result["contributions"] = [
                    self._contribution_view(account, cid)
                    for cid in account.contrib_order
                ]
            return result

        return self._guarded(request_no, payload, _do)

    def settle_guaranteed_return(self, request_no: str, loan_id: str,
                                  items: List[dict]) -> dict:
        """Convenience entry: ``items`` = [{"sample_id", "compensation"}]."""
        ids = [str(it["sample_id"]) for it in items]
        comps = {str(it["sample_id"]): it.get("compensation", it.get("amount", 0))
                 for it in items}
        return self.return_samples(request_no, loan_id, ids, comps)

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

    # ============================================================ 7. guarantee accounts
    def _account(self, account_id: str) -> GuaranteeAccount:
        if account_id not in self.accounts:
            raise LoanConflict(f"unknown guarantee account {account_id}")
        return self.accounts[account_id]

    def open_guarantee_account(self, request_no: str, loan_ids: List[str],
                               caps: Dict[str, int]) -> dict:
        """Open one guarantee account over a fixed group of not-yet-started
        scheduled/waitlist reservations, with fixed per-sample caps.

        Every loan may belong to at most one account; membership and caps are
        frozen once the account opens.
        """
        payload = {"loan_ids": list(loan_ids), "caps": dict(caps)}

        def _do():
            if not isinstance(loan_ids, (list, tuple)) or not loan_ids:
                raise LoanConflict("a guarantee account needs at least one loan")
            norm_loans: List[str] = []
            seen = set()
            for lid in loan_ids:
                lid = str(lid).strip()
                if not lid:
                    raise LoanConflict("loan ids must be non-empty strings")
                if lid in seen:
                    raise LoanConflict(f"loan {lid} listed more than once in the account")
                seen.add(lid)
                norm_loans.append(lid)
            if not isinstance(caps, dict) or not caps:
                raise LoanConflict("the account must register at least one sample cap")
            norm_caps: Dict[str, int] = {}
            for sid, cap in caps.items():
                sid = str(sid).strip()
                if not sid:
                    raise LoanConflict("cap sample ids must be non-empty")
                norm_caps[sid] = _positive_cents(cap, f"cap of sample {sid}")
            for sid in norm_caps:
                if sid not in self.samples:
                    raise LoanConflict(
                        f"cap sample {sid} is unknown to the warehouse; only admitted "
                        "samples can be registered as guaranteeable")
            members: List[Loan] = []
            for lid in norm_loans:
                loan = self._loan(lid)
                if loan.account_id is not None:
                    raise LoanConflict(
                        f"loan {lid} already belongs to guarantee account "
                        f"{loan.account_id}; each loan can join at most one account")
                if loan.status not in (L_SCHEDULED, L_WAITLIST):
                    raise LoanConflict(
                        f"loan {lid} is {loan.status}; only scheduled or waitlist "
                        "reservations before their start day can join an account")
                if loan.start_day < self.today:
                    raise LoanConflict(
                        f"loan {lid} start day {loan.start_day} has already passed "
                        f"(today {self.today}); an account can only group reservations "
                        "that have not crossed their start day")
                members.append(loan)
            account_id = self._next_id("GAC")
            account = GuaranteeAccount(account_id=account_id, loan_ids=norm_loans,
                                       caps=norm_caps, opened_at=self.clock.tick())
            self.accounts[account_id] = account
            for loan in members:
                loan.account_id = account_id
            self._log("guarantee_account_opened", {
                "account_id": account_id, "loan_ids": norm_loans,
                "caps": norm_caps,
            })
            return self._account_view(account)

        return self._guarded(request_no, payload, _do)

    def register_contribution(self, request_no: str, account_id: str,
                               contrib_id: str, sponsor: str,
                               amount_cents: int,
                               loan_ids: List[str]) -> dict:
        """Register one sponsor contribution with a fixed guarantee scope."""
        payload = {"account_id": account_id, "contrib_id": contrib_id,
                   "sponsor": sponsor, "amount_cents": amount_cents,
                   "loan_ids": list(loan_ids)}

        def _do():
            account = self._account(account_id)
            cid = str(contrib_id or "").strip()
            if not cid:
                raise LoanConflict("contribution needs a non-empty contrib_id")
            if cid in account.contributions:
                raise LoanConflict(
                    f"contribution id {cid} already exists in account {account_id}")
            sponsor_name = str(sponsor or "").strip()
            if not sponsor_name:
                raise LoanConflict("contribution needs a sponsor (出资方)")
            amount = _positive_cents(amount_cents, "contribution amount")
            if not isinstance(loan_ids, (list, tuple)) or not loan_ids:
                raise LoanConflict("a contribution must guarantee at least one loan")
            scope: List[str] = []
            seen = set()
            for lid in loan_ids:
                lid = str(lid).strip()
                if not lid:
                    raise LoanConflict("guaranteed loan ids must be non-empty")
                if lid in seen:
                    raise LoanConflict(f"loan {lid} listed more than in contribution scope")
                if lid not in account.loan_ids:
                    raise LoanConflict(
                        f"loan {lid} is not a member of account {account_id}; a "
                        "contribution can only guarantee loans in its account")
                seen.add(lid)
                scope.append(lid)
            contrib = DepositContribution(
                contrib_id=cid, seq=len(account.contrib_order) + 1,
                sponsor=sponsor_name, amount=amount, guarantees=scope)
            account.contributions[cid] = contrib
            account.contrib_order.append(cid)
            self._log("contribution_registered", {
                "account_id": account_id, "contrib_id": cid, "sponsor": sponsor_name,
                "amount_cents": amount, "guarantees": scope, "seq": contrib.seq,
            })
            view = self._contribution_view(account, cid)
            view["account_id"] = account_id
            return view

        return self._guarded(request_no, payload, _do)

    def refund_contribution(self, request_no: str, account_id: str,
                            contrib_id: str, amount_cents: int) -> dict:
        """Return `amount_cents` to the contribution's original sponsor.

        The refund commits only if the remaining balances still cover every
        out account sample within the scopes; otherwise the whole request is
        refused and no money moves.
        """
        payload = {"account_id": account_id, "contrib_id": contrib_id,
                   "amount_cents": amount_cents}

        def _do():
            account = self._account(account_id)
            cid = str(contrib_id or "").strip()
            contrib = account.contributions.get(cid)
            if contrib is None:
                raise LoanConflict(
                    f"contribution {cid} is not registered in account {account_id}")
            amount = _positive_cents(amount_cents, "refund amount")
            if amount > contrib.remaining:
                raise LoanConflict(
                    f"refund {amount} cents exceeds contribution {cid} remaining "
                    f"{contrib.remaining} cents (already refunded "
                    f"{contrib.refunded}, deducted compensation {contrib.deducted})")
            obligations = self._account_obligations(account)
            balances = {c_id: c.remaining for c_id, c in account.contributions.items()}
            balances[cid] = contrib.remaining - amount
            if not self._coverage_feasible(account, balances, obligations):
                max_safe = self._max_refundable(account, cid)
                raise LoanConflict(
                    f"refund of {amount} cents from contribution {cid} refused: "
                    "after the refund the scoped balances cannot fully cover the "
                    f"out samples; the largest safe refund for this contribution "
                    f"is {max_safe} cents")
            refund_id = self._next_id("RFND")
            record = RefundRecord(
                refund_id=refund_id, account_id=account_id, contrib_id=cid,
                sponsor=contrib.sponsor, payee=contrib.sponsor, amount=amount,
                day=self.today, at=self.clock.tick())
            account.refunds.append(record)
            contrib.refunded += amount
            self._log("contribution_refunded", {
                "refund_id": refund_id, "account_id": account_id,
                "contrib_id": cid, "sponsor": contrib.sponsor, "payee": contrib.sponsor,
                "amount_cents": amount, "day": self.today,
                "remaining_cents": contrib.remaining,
            })
            return {
                "refund_id": refund_id, "account_id": account_id,
                "contrib_id": cid, "sponsor": contrib.sponsor, "payee": contrib.sponsor,
                "amount_cents": amount, "day": self.today,
                "refunded_total_cents": contrib.refunded,
                "remaining_cents": contrib.remaining,
                "max_refundable_cents": self._max_refundable(account, cid),
                "coverage": self._coverage_view(account),
            }

        return self._guarded(request_no, payload, _do)

    # ---- guarantee queries ----------------------------------------------
    def _contribution_view(self, account: GuaranteeAccount, cid: str) -> dict:
        c = account.contributions[cid]
        return {
            "contrib_id": c.contrib_id, "seq": c.seq, "sponsor": c.sponsor,
            "payee": c.sponsor,
            "amount_cents": c.amount,
            "refunded_cents": c.refunded,
            "deducted_cents": c.deducted,
            "remaining_cents": c.remaining,
            "guarantees": list(c.guarantees),
            "max_refundable_cents": self._max_refundable(account, cid),
        }

    def _account_view(self, account: GuaranteeAccount) -> dict:
        contributions = [self._contribution_view(account, cid)
                         for cid in account.contrib_order]
        coverage = self._coverage_view(account)
        return {
            "account_id": account.account_id,
            "opened_at": account.opened_at,
            "loan_ids": list(account.loan_ids),
            "caps_cents": dict(account.caps),
            "contributions": contributions,
            "refunds": [asdict(r) for r in account.refunds],
            "totals_cents": {
                "registered": sum(c.amount for c in account.contributions.values()),
                "refunded": sum(c.refunded for c in account.contributions.values()),
                "deducted": sum(c.deducted for c in account.contributions.values()),
                "remaining": sum(c.remaining for c in account.contributions.values()),
            },
            "coverage": coverage,
        }

    def list_guarantee_accounts(self) -> List[dict]:
        return [self._account_view(a) for a in
                sorted(self.accounts.values(), key=lambda a: a.account_id)]

    def guarantee_account(self, account_id: str) -> dict:
        return self._account_view(self._account(account_id))

    def contribution_status(self, account_id: str, contrib_id: str) -> dict:
        account = self._account(account_id)
        if contrib_id not in account.contributions:
            raise LoanConflict(
                f"contribution {contrib_id} is not registered in account {account_id}")
        view = self._contribution_view(account, contrib_id)
        view["account_id"] = account_id
        view["refund_records"] = [asdict(r) for r in account.refunds
                                  if r.contrib_id == contrib_id]
        view["deduction_lines"] = [asdict(d) for d in account.deductions
                                   if d.contrib_id == contrib_id]
        return view

    def list_refunds(self, account_id: Optional[str] = None) -> List[dict]:
        out: List[dict] = []
        accounts = [self._account(account_id)] if account_id else list(self.accounts.values())
        for account in accounts:
            for r in account.refunds:
                out.append(asdict(r))
        out.sort(key=lambda r: (r["day"], r["refund_id"]))
        return out

    def receipt_guarantee_query(self, receipt_id: str) -> dict:
        """Trace one handover receipt: out guarantees + deducted-payout sources."""
        receipt = self.receipts.get(receipt_id)
        if receipt is None:
            raise LoanConflict(f"unknown handover receipt {receipt_id}")
        account = (self.accounts.get(receipt.account_id or "")
                   if receipt.account_id else None)
        if account is None and receipt.loan_id in self.loans:
            aid = self.loans[receipt.loan_id].account_id
            account = self.accounts.get(aid or "") if aid else None
        comp_by_sid: Dict[str, int] = {}
        for rec in self.returns:
            if rec.receipt_id == receipt_id:
                for sid, p in rec.compensations.items():
                    comp_by_sid[sid] = comp_by_sid.get(sid, 0) + p
        items: List[dict] = []
        out_guarantees: List[dict] = []
        source_lines: List[dict] = []
        for booth_id, sid in sorted(receipt.handed.items(), key=lambda kv: kv[1]):
            returned = bool(receipt.returned.get(sid))
            cap = receipt.caps.get(sid)
            if cap is None and account is not None:
                cap = account.caps.get(sid)
            lines = []
            if account is not None:
                for d in account.deductions:
                    if d.receipt_id == receipt_id and d.sample_id == sid:
                        src = {
                            "priority": d.priority, "contrib_id": d.contrib_id,
                            "sponsor": account.contributions[d.contrib_id].sponsor
                            if d.contrib_id in account.contributions else None,
                            "contrib_seq": d.contrib_seq, "amount_cents": d.amount,
                            "return_id": d.return_id,
                        }
                        lines.append(src)
                        source_lines.append({"sample_id": sid, **src})
            lines.sort(key=lambda x: x["priority"])
            row = {
                "booth_id": booth_id, "sample_id": sid,
                "cap_cents": cap, "state": "returned" if returned else "out_on_loan",
                "final_compensation_cents": comp_by_sid.get(sid, 0) if returned else None,
                "deduction_sources": lines,
            }
            items.append(row)
            if not returned and cap is not None:
                out_guarantees.append({"sample_id": sid, "loan_id": receipt.loan_id,
                                       "cap_cents": cap})
        return {
            "receipt_id": receipt_id, "loan_id": receipt.loan_id,
            "borrower": receipt.borrower, "outbound_day": receipt.outbound_day,
            "account_id": account.account_id if account else None,
            "items": items, "out_guarantees": out_guarantees,
            "deducted_total_cents": sum(l["amount_cents"] for l in source_lines),
            "deduction_sources": source_lines,
        }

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
            "account_id": loan.account_id,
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
        self._audit_guarantees(findings)
        return {"today": self.today,
                "samples": len(self.samples), "loans": len(self.loans),
                "receipts": len(self.receipts), "returns": len(self.returns),
                "accounts": len(self.accounts),
                "findings": findings, "ok": not findings}

    def _audit_guarantees(self, findings: List[str]) -> None:
        """Money / scope / coverage invariants for guarantee accounts."""
        # Every loan back-reference must resolve to a consistent membership.
        for loan in self.loans.values():
            if loan.account_id is None:
                continue
            account = self.accounts.get(loan.account_id)
            if account is None:
                findings.append(f"loan {loan.loan_id} references missing account "
                                f"{loan.account_id}")
            elif loan.loan_id not in account.loan_ids:
                findings.append(f"loan {loan.loan_id} points at account "
                                f"{loan.account_id} but is not in its fixed member set")
        for aid, account in self.accounts.items():
            if aid != account.account_id:
                findings.append(f"account key {aid} != account_id {account.account_id}")
            if len(set(account.loan_ids)) != len(account.loan_ids):
                findings.append(f"account {aid} has duplicate member loans")
            for lid in account.loan_ids:
                loan = self.loans.get(lid)
                if loan is None:
                    findings.append(f"account {aid} members reference unknown loan {lid}")
                elif loan.account_id != aid:
                    findings.append(f"account {aid} member loan {lid} back-references "
                                    f"{loan.account_id}")
            for sid, cap in account.caps.items():
                if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
                    findings.append(f"account {aid} cap of sample {sid} is not a "
                                    "positive integer")
                elif sid not in self.samples:
                    findings.append(f"account {aid} registers cap for unknown sample {sid}")
            # contributions and money identity
            seen_seq = set()
            refund_sum: Dict[str, int] = {}
            deducted_sum: Dict[str, int] = {}
            for idx, cid in enumerate(account.contrib_order, start=1):
                c = account.contributions.get(cid)
                if c is None:
                    findings.append(f"account {aid} order lists missing contribution {cid}")
                    continue
                if c.contrib_id != cid:
                    findings.append(f"account {aid} contribution key {cid} != id {c.contrib_id}")
                if c.seq != idx or c.seq in seen_seq:
                    findings.append(f"account {aid} contribution {cid} has bad seq {c.seq}")
                seen_seq.add(c.seq)
                if isinstance(c.amount, bool) or not isinstance(c.amount, int) or c.amount <= 0:
                    findings.append(f"account {aid} contribution {cid} amount invalid")
                if c.refunded < 0 or c.deducted < 0:
                    findings.append(f"account {aid} contribution {cid} negative movements")
                if c.remaining < 0:
                    findings.append(f"account {aid} contribution {cid} remaining negative")
                if not c.guarantees or len(set(c.guarantees)) != len(c.guarantees):
                    findings.append(f"account {aid} contribution {cid} scope empty/duplicate")
                for lid in c.guarantees:
                    if lid not in account.loan_ids:
                        findings.append(f"account {aid} contribution {cid} scopes loan {lid} "
                                         "outside the account")
                refund_sum[cid] = refund_sum.get(cid, 0) + c.refunded
                deducted_sum[cid] = deducted_sum.get(cid, 0) + c.deducted
            for r in account.refunds:
                c = account.contributions.get(r.contrib_id)
                if c is None:
                    findings.append(f"account {aid} refund {r.refund_id} references "
                                    f"unknown contribution {r.contrib_id}")
                    continue
                if r.payee != c.sponsor or r.sponsor != c.sponsor:
                    findings.append(f"account {aid} refund {r.refund_id} payee mismatch")
                if r.amount <= 0:
                    findings.append(f"account {aid} refund {r.refund_id} non-positive")
            for cid, c in account.contributions.items():
                rf = sum(r.amount for r in account.refunds if r.contrib_id == cid)
                if rf != c.refunded:
                    findings.append(f"account {aid} contribution {cid} refunded total "
                                    f"{c.refunded} != refund records {rf}")
                dl = sum(d.amount for d in account.deductions if d.contrib_id == cid)
                if dl != c.deducted:
                    findings.append(f"account {aid} contribution {cid} deducted total "
                                    f"{c.deducted} != deduction lines {dl}")
            for d in account.deductions:
                c = account.contributions.get(d.contrib_id)
                if c is None or d.account_id != aid:
                    findings.append(f"account {aid} deduction line for {d.sample_id} "
                                    "has bad contribution/account")
                if d.amount <= 0 or d.priority <= 0:
                    findings.append(f"account {aid} deduction line {d.return_id}/"
                                    f"{d.sample_id} has bad amount/priority")
                if d.receipt_id not in self.receipts:
                    findings.append(f"account {aid} deduction references unknown receipt "
                                    f"{d.receipt_id}")
            # every account return's per-item compensation equals its deduction lines
            for rec in self.returns:
                if not rec.compensations:
                    continue
                receipt = self.receipts.get(rec.receipt_id)
                if receipt is None or receipt.account_id != aid:
                    continue
                for sid, p in rec.compensations.items():
                    lines_total = sum(d.amount for d in account.deductions
                                      if d.return_id == rec.return_id and d.sample_id == sid)
                    if lines_total != p:
                        findings.append(
                            f"account {aid} return {rec.return_id} sample {sid}: "
                            f"compensation {p} != deducted sources {lines_total}")
            # coverage invariant over current out pieces
            try:
                obligations = self._account_obligations(account)
            except LoanConflict as exc:
                findings.append(str(exc))
                continue
            balances = {cid: c.remaining for cid, c in account.contributions.items()}
            if not self._coverage_feasible(account, balances, obligations):
                findings.append(
                    f"account {aid}: current contribution balances do not cover the "
                    "out samples within guarantee scopes")
            # receipt cap snapshots must match the fixed account caps
            for rid, receipt in self.receipts.items():
                if receipt.account_id != aid:
                    continue
                for sid in receipt.handed.values():
                    if receipt.caps.get(sid) != account.caps.get(sid):
                        findings.append(f"receipt {rid} cap snapshot for {sid} does not "
                                        f"match account {aid} fixed cap")

    # ---- 财务入口的同义名 (deposit 叫法, 同一套语义与请求号规则) ----
    open_deposit_account = open_guarantee_account
    register_deposit_contribution = register_contribution
    refund_deposit = refund_contribution
    deposit_account = guarantee_account
    deposit_status = contribution_status
    list_deposit_refunds = list_refunds
    receipt_deposit_query = receipt_guarantee_query
