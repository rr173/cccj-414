"""巡展事故隔离与放行 (tour accident isolation / release).

Vocabulary
----------
工装 tooling      a display/transport fixture; case-local id (案内编号)
样品 sample        a warehouse sample; re-uses the existing arrival id (到库编号)
操作 operation      contact(sample, tooling) or clean(target) before sealing
先后关系 ordering   "op A happened before op B"; explicitly registered evidence
封存 seal           the moment the accident record is registered; only operations
                    before it count
事故 accident       one initially-painted tooling + the day's operations + evidence

Reasoning model
---------------
Every object starts clean except the one initially painted tooling.  Walking one
complete order of the fixed operation list:

* contact: if either side is painted, both are painted afterwards (nothing can
  become clean through contact);
* clean: the named object becomes clean, until it is painted again.

A complete order is *consistent* with the evidence iff it is a linear extension
of the registered orderings.  The registration order is NOT evidence.  For each
sample in the case:

* certain_contaminated — every consistent complete order ends painted;
* possible             — some order ends painted, some ends clean;
* certain_clean        — every consistent complete order ends clean.

A sample is *isolated* while any accident judges it anything but certain_clean.
Field verification (现场验净) on a physically-present sample lifts THIS accident's
isolation without rewriting the sealed verdict or the evidence.

The search is a breadth-first walk over (executed operation set, contamination
bitset) pairs.  At most 12 operations are allowed per accident, so the state
space is small; the walk also yields the two complete witness orders that must
be shown for every possible sample.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional, Tuple

from .model import stable_hash

# accident sample verdicts
C_CERTAIN_CONTAMINATED = "certain_contaminated"   # 确定串色
C_POSSIBLE = "possible"                            # 可能串色
C_CERTAIN_CLEAN = "certain_clean"                  # 确定洁净

K_CONTACT = "contact"
K_CLEAN = "clean"
TARGET_SAMPLE = "sample"
TARGET_TOOLING = "tooling"

MAX_OPERATIONS = 12
MAX_ORDERINGS = MAX_OPERATIONS * (MAX_OPERATIONS - 1) // 2


# ---------------------------------------------------------------- records
@dataclass
class AccidentOperation:
    op_id: str
    kind: str                       # contact | clean
    index: int                      # recorded before/after position; NOT evidence
    sample_id: Optional[str] = None
    tooling_id: Optional[str] = None       # contact only
    target_type: Optional[str] = None      # clean only: sample | tooling
    target_id: Optional[str] = None        # clean only


@dataclass
class AccidentOrdering:
    before: str
    after: str
    added_at: str = ""


@dataclass
class FieldCleanRecord:
    receipt_id: str
    accident_id: str
    sample_ids: List[str]
    actor: str
    at: str
    # Verdicts as they stood at the sealed accident (never rewritten).
    sealed_verdicts: Dict[str, str] = field(default_factory=dict)
    # Verdicts at the moment the field clean was registered.
    verdicts_at_release: Dict[str, str] = field(default_factory=dict)


@dataclass
class Accident:
    accident_id: str
    seq: int
    registered_by: str
    registered_at: str
    sealed_at: str                  # logical time of sealing
    day: str = ""                   # accident day claimed at registration
    initial_painted_tooling: str = ""
    toolings: List[str] = field(default_factory=list)
    operations: List[AccidentOperation] = field(default_factory=list)
    orderings: List[AccidentOrdering] = field(default_factory=list)
    field_clean: Optional[FieldCleanRecord] = None
    # Determination at sealing; kept for review even after later evidence or
    # a field clean changes what may be lent out.  `seal_witnesses` keeps the
    # two complete witness orders that existed at sealing for each sample.
    seal_verdicts: Dict[str, str] = field(default_factory=dict)
    seal_witnesses: Dict[str, Dict] = field(default_factory=dict)


# ---------------------------------------------------------------- pure reasoning
def _object_index(initial_painted: str, operations: List[Dict]):
    """Return (object key list, op object tuples, painted object index)."""
    objects: List[Tuple[str, str]] = []

    def idx(key: Tuple[str, str]) -> int:
        if key not in objects:
            objects.append(key)
        return objects.index(key)

    op_objects = []
    for op in operations:
        if op["kind"] == K_CONTACT:
            op_objects.append((idx((TARGET_SAMPLE, op["sample_id"])),
                               idx((TARGET_TOOLING, op["tooling_id"]))))
        else:
            tt = op["target_type"]
            op_objects.append((idx((tt, op["target_id"])), None))
    painted = idx((TARGET_TOOLING, initial_painted))
    return objects, op_objects, painted


def case_sample_ids(operations: List[Dict]) -> List[str]:
    """Every sample named in the accident, contact or clean target."""
    sids = set()
    for op in operations:
        if op["kind"] == K_CONTACT:
            sids.add(op["sample_id"])
        elif op.get("target_type") == TARGET_SAMPLE:
            sids.add(op["target_id"])
    return sorted(sids)


def analyze(initial_painted: str, operations: List[Dict],
            orderings: Optional[List[Dict]] = None) -> dict:
    """Enumerate every consistent complete order and classify each sample.

    Returns::

        {
          "samples": {sid: {"status": ..., "witness_contaminated": [op ids]|None,
                             "witness_clean": [op ids]|None}},
          "final_states": int, "explored_states": int,
        }

    The witnesses are complete orders (all operations, in execution order).
    """
    orderings = orderings or []
    n = len(operations)
    if n > MAX_OPERATIONS:
        raise ValueError(f"an accident records at most {MAX_OPERATIONS} operations")
    objects, op_objects, painted = _object_index(initial_painted, operations)
    nb = len(objects)
    full = (1 << n) - 1

    pos = {}
    for i, op in enumerate(operations):
        if op["op_id"] in pos:
            raise ValueError(f"duplicate operation id {op['op_id']}")
        pos[op["op_id"]] = i
    pred = [0] * n
    for edge in orderings:
        if edge["before"] not in pos or edge["after"] not in pos:
            raise ValueError("ordering references an unknown operation")
        if edge["before"] == edge["after"]:
            raise ValueError("an operation cannot precede itself")
        pred[pos[edge["after"]]] |= 1 << pos[edge["before"]]

    initial = 1 << painted
    start = (0, initial)
    seen = {start}
    parents: Dict[Tuple[int, int], Optional[Tuple[Tuple[int, int], int]]] = {start: None}
    queue = deque([start])
    finals: List[Tuple[int, int]] = []
    while queue:
        mask, state = queue.popleft()
        if mask == full:
            finals.append((mask, state))
            continue
        for i in range(n):
            if mask >> i & 1:
                continue
            if pred[i] & ~mask:
                continue
            a, b = op_objects[i]
            nxt = state
            if b is None:                      # clean
                nxt = state & ~(1 << a)
            elif (state >> a & 1) or (state >> b & 1):
                nxt = state | (1 << a) | (1 << b)
            key = (mask | (1 << i), nxt)
            if key not in seen:
                seen.add(key)
                parents[key] = ((mask, state), i)
                queue.append(key)
    if not finals:  # a DAG always has a topological order; only a bad caller hits this
        raise ValueError("the evidence admits no complete order")

    def order_of(key: Tuple[int, int]) -> List[str]:
        out = []
        while parents[key] is not None:
            prev, i = parents[key]
            out.append(operations[i]["op_id"])
            key = prev
        return list(reversed(out))

    samples = case_sample_ids(operations)
    result = {}
    for sid in samples:
        bit = 1 << objects.index((TARGET_SAMPLE, sid))
        dirty = [k for k in seen if k[0] == full and k[1] & bit]
        clean = [k for k in seen if k[0] == full and not (k[1] & bit)]
        if not clean:
            status = C_CERTAIN_CONTAMINATED
        elif not dirty:
            status = C_CERTAIN_CLEAN
        else:
            status = C_POSSIBLE
        result[sid] = {
            "status": status,
            "witness_contaminated": order_of(dirty[0]) if dirty else None,
            "witness_clean": order_of(clean[0]) if clean else None,
        }
    return {"samples": result,
            "final_states": len(finals),
            "explored_states": len(seen)}


def evidence_signature(initial_painted: str, operations: List[Dict],
                       orderings: List[Dict]) -> str:
    return stable_hash({
        "initial": initial_painted,
        "operations": operations,
        "orderings": sorted((o["before"], o["after"]) for o in orderings),
    })


def validate_operations(operations) -> None:
    """Structural validation; raises ValueError with a human message."""
    if not isinstance(operations, list):
        raise ValueError("operations must be a list")
    if len(operations) > MAX_OPERATIONS:
        raise ValueError(f"an accident records at most {MAX_OPERATIONS} operations")
    seen = set()
    for i, op in enumerate(operations):
        if not isinstance(op, dict):
            raise ValueError("each operation must be an object")
        op_id = str(op.get("op_id", "")).strip()
        if not op_id:
            raise ValueError("each operation needs a non-empty op_id")
        if op_id in seen:
            raise ValueError(f"duplicate operation id {op_id}")
        seen.add(op_id)
        kind = op.get("kind")
        if kind == K_CONTACT:
            sid = str(op.get("sample_id", "")).strip()
            tid = str(op.get("tooling_id", "")).strip()
            if not sid or not tid:
                raise ValueError(
                    f"contact {op_id} needs both a sample_id and a tooling_id")
        elif kind == K_CLEAN:
            tt = op.get("target_type")
            tid = str(op.get("target_id", "")).strip()
            if tt not in (TARGET_SAMPLE, TARGET_TOOLING):
                raise ValueError(
                    f"clean {op_id} needs target_type sample|tooling")
            if not tid:
                raise ValueError(f"clean {op_id} needs a target_id")
        else:
            raise ValueError(f"operation {op_id} kind must be contact or clean")


def validate_orderings(orderings) -> None:
    if orderings is None:
        return
    if not isinstance(orderings, list):
        raise ValueError("orderings must be a list")
    for edge in orderings:
        if not isinstance(edge, dict):
            raise ValueError("each ordering must be an object")
        if not str(edge.get("before", "")).strip() or \
                not str(edge.get("after", "")).strip():
            raise ValueError("each ordering needs non-empty before and after")
    if len(orderings) > MAX_ORDERINGS:
        raise ValueError("too many ordering relations for one accident")


def _normalize_operations(operations: List[dict]) -> List[dict]:
    out = []
    for i, op in enumerate(operations):
        if op["kind"] == K_CONTACT:
            out.append({"op_id": str(op["op_id"]).strip(), "kind": K_CONTACT,
                        "index": i, "sample_id": str(op["sample_id"]).strip(),
                        "tooling_id": str(op["tooling_id"]).strip()})
        else:
            out.append({"op_id": str(op["op_id"]).strip(), "kind": K_CLEAN,
                        "index": i, "target_type": op["target_type"],
                        "target_id": str(op["target_id"]).strip()})
    return out


def tooling_ids(initial_painted: str, operations: List[dict]) -> List[str]:
    out = [initial_painted]
    for op in operations:
        if op["kind"] == K_CONTACT:
            tid = op["tooling_id"]
            if tid not in out:
                out.append(tid)
        elif op["target_type"] == TARGET_TOOLING and op["target_id"] not in out:
            out.append(op["target_id"])
    return out


def has_cycle(n_ops: int, operations: List[dict], orderings: List[dict]) -> bool:
    pos = {op["op_id"]: i for i, op in enumerate(operations)}
    succ = [[] for _ in range(n_ops)]
    indeg = [0] * n_ops
    for edge in orderings:
        a, b = pos[edge["before"]], pos[edge["after"]]
        succ[a].append(b)
        indeg[b] += 1
    q = [i for i in range(n_ops) if indeg[i] == 0]
    done = 0
    while q:
        u = q.pop()
        done += 1
        for v in succ[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)
    return done != n_ops


def operations_to_dicts(ops: List[AccidentOperation]) -> List[dict]:
    return [asdict(o) for o in ops]


def orderings_to_dicts(ords: List[AccidentOrdering]) -> List[dict]:
    return [{"before": o.before, "after": o.after} for o in ords]


__all__ = [
    "C_CERTAIN_CLEAN", "C_CERTAIN_CONTAMINATED", "C_POSSIBLE",
    "K_CLEAN", "K_CONTACT", "TARGET_SAMPLE", "TARGET_TOOLING",
    "MAX_OPERATIONS", "Accident", "AccidentOperation", "AccidentOrdering",
    "FieldCleanRecord", "analyze", "case_sample_ids", "evidence_signature",
    "validate_operations", "validate_orderings", "has_cycle",
    "tooling_ids",
]
