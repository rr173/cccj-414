"""状态收敛矩阵 / state-convergence matrix.

Enumerates the reachable (old-parcel verdict × correction kind) inputs and
prints the resulting order state, then asserts the table matches the rules.
Run:  python demo/convergence_matrix.py
"""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from craftsim.case import Sandbox, Conflict
from craftsim.model import (
    ALERT_OLD_SHIPPED, ALERT_OLD_UNSHIPPED, ALERT_OLD_VERIFY,
    S_CLOSED, S_DRAFT, S_HOLD_VERIFY, S_READY, S_REPLACE_PENDING,
    S_SUPPLEMENT_READY, S_AWAIT_RECEIPT, S_REWEIGH_PENDING,
)


def fresh(bags=3):
    sb = Sandbox(tempfile.mkdtemp())
    sb.create_order("M", [(f"m{i}", 100) for i in range(1, bags + 1)])
    for i in range(1, bags + 1):
        sb.weigh("M", f"m{i}", "A", 100)
    return sb


def prepare(variant: str):
    """variant: never_submitted | submitted_ok | submitted_lost | legacy_unknown"""
    sb = fresh()
    box = sb.build_box("M", 1)
    if variant == "never_submitted":
        pass
    elif variant == "submitted_ok":
        sb.submit_dispatch("M", box.box_id)
    elif variant == "submitted_lost":
        sb.submit_dispatch("M", box.box_id, mode="lose")
    elif variant == "legacy_unknown":
        sb.adopt_legacy_label(box.label_id, box.box_id)
    else:
        raise ValueError(variant)
    return sb, box


def verdict(sb, box):
    st = sb.assess_old_box(box)
    return {
        ALERT_OLD_SHIPPED: "已发",
        ALERT_OLD_UNSHIPPED: "未发",
        ALERT_OLD_VERIFY: "待核",
    }[st["status"]]


def run():
    rows = []
    expectations = {
        # (variant, kind) -> (verdict, order state after correction)
        ("never_submitted", "weight"): ("未发", S_DRAFT),
        ("submitted_ok", "weight"): ("已发", S_REWEIGH_PENDING),  # 更正后须补验重
        ("submitted_ok", "replace"): ("已发", S_REPLACE_PENDING),
        ("submitted_lost", "weight"): ("待核", S_HOLD_VERIFY),
        ("submitted_lost", "replace"): ("待核", S_HOLD_VERIFY),
        ("legacy_unknown", "weight"): ("待核", S_HOLD_VERIFY),
        ("legacy_unknown", "replace"): ("待核", S_HOLD_VERIFY),
    }
    for (variant, kind), (want_verdict, want_state) in expectations.items():
        sb, box = prepare(variant)
        before = verdict(sb, box)
        if kind == "weight":
            out = sb.accept_correction("M", "m1", kind="weight", new_grams=103)
        else:
            out = sb.accept_correction("M", "m1", kind="replace", damaged=True)
        after_verdict = verdict(sb, box)
        alert_state = sb.alerts[-1]["old_state"] if sb.alerts else "-"
        rows.append({
            "variant": variant,
            "kind": kind,
            "verdict_before": before,
            "verdict_after": after_verdict,
            "alert_state": alert_state,
            "order_state": sb.orders["M"].state,
            "expected": (want_verdict, want_state),
            "ok": (after_verdict == want_verdict
                   and alert_state in (want_verdict, "待核")
                   and sb.orders["M"].state == want_state),
        })
    return rows


def follow_ups():
    """After a hold, an explicit endpoint answer decides the branch."""
    out = []
    for answer in ("consumed", "unused"):
        sb, box = prepare("submitted_lost")
        sb.accept_correction("M", "m1", kind="replace", damaged=True)
        sb.endpoint.set_responsive(True)
        r = sb.sync_receipt_status(box.box_id, endpoint_reply=answer)
        out.append({
            "answer": answer,
            "sync_outcome": r["outcome"],
            "order_state": sb.orders["M"].state,
            "needs": len(sb.orders["M"].supplement_need_ids),
            "first_shipment": sb.orders["M"].first_shipment_box_id,
        })
    return out


if __name__ == "__main__":
    ok = True
    print(f"{'旧包情形':<18}{'更正':<10}{'判定(改前)':<10}{'判定(改后)':<10}"
          f"{'告示':<8}{'订单状态':<18}")
    for r in run():
        print(f"{r['variant']:<18}{r['kind']:<10}{r['verdict_before']:<10}"
              f"{r['verdict_after']:<10}{r['alert_state']:<8}"
              f"{r['order_state']:<18}{'OK' if r['ok'] else 'MISMATCH'}")
        ok = ok and r["ok"]
    print("\n待核后的显式裁决:")
    for r in follow_ups():
        branch = "已发->补寄" if r["answer"] == "consumed" else "未发->新版首次发"
        print(f"  端回答={r['answer']:<9} -> {r['sync_outcome']:<10} "
              f"订单={r['order_state']:<16} 分支={branch:<14} "
              f"补寄需求={r['needs']} 首次发出版本={r['first_shipment']}")
    print("\n矩阵一致" if ok else "\n矩阵不一致")
    raise SystemExit(0 if ok else 1)
