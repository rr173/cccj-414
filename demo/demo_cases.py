"""模拟发货演示 / simulated dispatch walkthrough.

Run:  python demo/demo_cases.py            # all cases, human-readable
      python demo/demo_cases.py --json     # also dump a JSON audit trail

Every case uses real on-disk state in a fresh temp directory; nothing is
mocked in memory except the physical world itself.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from craftsim.case import Conflict, Sandbox

STATE_ZH = {
    "draft": "草稿(未齐)",
    "ready": "可发",
    "hold_verify": "待核(暂停)",
    "replace_pending": "待补寄",
    "supplement_ready": "补寄可发",
    "reweigh_pending": "待补验重",
    "await_receipt": "待回执",
    "closed": "已结案",
    "cancelled": "已取消",
}
BOX_ZH = {
    "draft": "草稿",
    "awaiting_weigh": "待验重",
    "built_wait_verdict": "待结论",
    "void_unshipped": "作废·未发",
    "blocked_old_unknown": "阻塞·旧签未知",
    "dispatching": "寄出中",
    "receipt_lost": "回执不明",
    "shipped_unacked": "已发·无回执",
    "confirmed": "已发·回执确认",
}


def line(title=""):
    if title:
        print(f"\n{'=' * 6} {title} {'=' * 6}")
    else:
        print()


def show(sb, note=""):
    if note:
        print(f"  · {note}")
    for oid, o in sb.orders.items():
        boxes = ", ".join(
            f"{b.box_id}(v{b.version}/{b.role}):{BOX_ZH.get(b.state, b.state)}"
            for b in (sb.boxes[x] for x in o.box_ids)
        ) or "-"
        print(f"  [{oid}] {STATE_ZH.get(o.state, o.state):<10} 箱: {boxes}")
        if o.first_shipment_box_id:
            print(f"        首次发出版本 = {o.first_shipment_box_id}")
        for nid in o.supplement_need_ids:
            n = sb.needs[nid]
            print(f"        补寄 {nid} bag={n.damaged_bag_id} 状态={n.state} "
                  f"替换袋验重={'合格' if n.replacement_qualified else '未合格'} "
                  f"回执={'有' if n.replacement_receipt else '无'} "
                  f"旧包签={n.old_parcel_label} 袋签={n.damaged_bag_label}")


def alert_line(alert):
    print(f"  ! 值班员告示: 旧包 {alert['old_box_id']} => {alert['old_state']}"
          f"  (证据={alert['evidence']})")


def build_order(sb, oid, bags=(("b1", 100), ("b2", 100), ("b3", 100))):
    sb.create_order(oid, list(bags))
    for bag_id, g in bags:
        sb.weigh(oid, bag_id, "A", g)


# ------------------------------------------------------------------ case A
def case_a_clean(sb):
    line("A. 全部验重合格 → 一次寄出 → 回执确认 → 结案")
    build_order(sb, "A-ORDER")
    show(sb, "A/B 两台称台分别验重")
    box = sb.build_box("A-ORDER", 1)
    res = sb.submit_dispatch("A-ORDER", box.box_id)
    print(f"  提交寄出: {res.reply}, proof={res.proof}, label={res.label_id}")
    show(sb)
    return sb.report()


# ------------------------------------------------------------------ case B
def case_b_reply_lost(sb):
    line("B. 回包丢失 (标签已被实际收下) → 待核 → 显式对账 → 收敛")
    build_order(sb, "B-ORDER")
    box = sb.build_box("B-ORDER", 1)
    res = sb.submit_dispatch("B-ORDER", box.box_id, mode="lose")
    print(f"  提交寄出: accepted={res.accepted} reply={res.reply} "
          f"proof={res.proof}  → 不能据此认定已发")
    show(sb, "回包丢了：本地只知‘未知’，不得推断")

    # 质检员此时要求替换一袋
    out = sb.accept_correction("B-ORDER", "b2", kind="replace", damaged=True)
    alert_line(out["alert"])
    show(sb, "更正被接受：立刻向值班员标明旧包=待核")

    # 只看超时 -> 永远不能结案
    sb.endpoint.set_responsive(False)
    for _ in range(3):
        r = sb.sync_receipt_status(box.box_id)
    print(f"  三次超时问询: outcome={r['outcome']} proves_unused={r['proves_unused']}"
          f"  -> 仍为 {STATE_ZH[sb.orders['B-ORDER'].state]}")
    show(sb)

    # 回执端恢复，显式对账确认标签已被消费
    sb.endpoint.set_responsive(True)
    r = sb.sync_receipt_status(box.box_id)
    print(f"  回执端磁盘确认 consumed; 保持实发版本，开出补寄需求")
    show(sb, "旧包已发：保留实际发出版本 + 补寄需求")

    nid = sb.orders["B-ORDER"].supplement_need_ids[0]
    need = sb.needs[nid]
    # 旧读数不算；必须更正后的新验重
    early = sb.effective_weight_ok(sb.orders["B-ORDER"], "b2")
    print(f"  替换袋在更正的旧读数: qualified={early} (不得复用)")
    ok = sb.confirm_replacement_bag("B-ORDER", nid, "B", 102)
    print(f"  替换袋新验重: qualified={ok['qualified']}")
    sup = sb.build_supplement_box("B-ORDER", nid, 2)
    print(f"  补寄箱 {sup.box_id} 用新标签 {sup.label_id}")
    d = sb.submit_dispatch("B-ORDER", sup.box_id)
    print(f"  补寄寄出: {d.reply} proof={d.proof}")
    show(sb, "替换袋验重合格 + 寄出回执 => 结案")
    return sb.report()


# ------------------------------------------------------------------ case C
def case_c_old_unused(sb):
    line("C. 旧标签未用（旧端明确关闭）→ 新版用新标签首次发")
    build_order(sb, "C-ORDER")
    box = sb.build_box("C-ORDER", 1)
    # 旧包由旧运输端点持有旧标签：本轮从未对旧端成功提交过
    sb.adopt_legacy_label(box.label_id, box.box_id)
    sb.old_endpoint.set_responsive(False)
    out = sb.accept_correction("C-ORDER", "b1", kind="weight", new_grams=98)
    alert_line(out["alert"])
    print("     (旧端此刻不应答 —— 只有超时，属待核，不能据此放行)")
    sb.old_endpoint.set_responsive(True)
    closed = sb.close_old_label(box.box_id)
    print(f"  旧端明确关闭旧标签且没发: closed={closed['closed']} "
          f"-> {BOX_ZH[sb.boxes[box.box_id].state]}")
    sb.confirm_weigh("C-ORDER", "b1", "B", 98)
    rev = sb.build_box("C-ORDER", 2, role="revision", replaced_box_id=box.box_id)
    print(f"  新版 {rev.box_id} 自带新标签 {rev.label_id} "
          f"(旧签 {box.label_id} 不复用)")
    d = sb.submit_dispatch("C-ORDER", rev.box_id)
    print(f"  新版首次发: {d.reply} proof={d.proof}")
    show(sb)
    return sb.report()


# ------------------------------------------------------------------ case D
def case_d_hold_then_ship(sb):
    line("D. 同一订单不得既首次发新版又收到旧包有效回执；无关订单不受阻")
    build_order(sb, "D-ORDER")
    build_order(sb, "D-OTHER", bags=(("d1", 100), ("d2", 100)))
    box = sb.build_box("D-ORDER", 1)
    sb.submit_dispatch("D-ORDER", box.box_id, mode="lose")
    sb.accept_correction("D-ORDER", "b3", kind="weight", new_grams=101)
    sb.confirm_weigh("D-ORDER", "b3", "B", 101)
    try:
        sb.build_box("D-ORDER", 2, role="revision", replaced_box_id=box.box_id)
    except Conflict as e:
        print(f"  D-ORDER 新版首次发被拒: {e}")
    other = sb.build_box("D-OTHER", 1)
    d = sb.submit_dispatch("D-OTHER", other.box_id)
    print(f"  D-OTHER 不受阻: {d.reply} proof={d.proof}")

    r = sb.receive_late_receipt(box.box_id)   # 丢失的回执终于送达
    print(f"  旧包有效回执迟到但送达: 订单 -> {STATE_ZH[sb.orders['D-ORDER'].state]}"
          f" (首次发出版本锁定 {sb.orders['D-ORDER'].first_shipment_box_id})")
    try:
        sb.build_box("D-ORDER", 2, role="revision", replaced_box_id=box.box_id)
    except Conflict as e:
        print(f"  D-ORDER 仍拒绝首次发新版: {e}")
    show(sb, "D-ORDER 只保留第一次实际发出；D-OTHER 独立结案")
    return sb.report()


# ------------------------------------------------------------------ case E
def case_e_offline(sb):
    line("E. 称台离线写结果；未回放不算合格；回放后收敛")
    sb.create_order("E-ORDER", [("e1", 100), ("e2", 100), ("e3", 100)])
    sb.station_offline("A")
    sb.weigh("E-ORDER", "e1", "A", 100)     # 写 A 自己的盘
    sb.weigh("E-ORDER", "e2", "A", 100)
    sb.weigh("E-ORDER", "e3", "A", 100)
    print(f"  离线写 3 条读数；可发? {sb.orders['E-ORDER'].state}"
          f"  (读数为盘上真实、但未 surface)")
    sb.station_online("A")
    surfaced = sb.replay_station("E-ORDER", "A")
    print(f"  回放 {len(surfaced)} 条 -> 状态 {STATE_ZH[sb.orders['E-ORDER'].state]}")
    box = sb.build_box("E-ORDER", 3)
    print(f"  按装箱版本 3 装箱 ({box.weight_summary['bag_count']} 袋)")
    d = sb.submit_dispatch("E-ORDER", box.box_id)
    print(f"  寄出: {d.reply} proof={d.proof}")
    show(sb)
    return sb.report()


# ------------------------------------------------------------------ case F
def case_f_reconcile(sb):
    line("F. 对账：运行中报告异常，且不修复")
    build_order(sb, "F-ORDER")
    box = sb.build_box("F-ORDER", 1)
    sb.submit_dispatch("F-ORDER", box.box_id)
    # 人为制造一个‘冲突’：伪造一个已确认的首发包、且无回执
    from craftsim.model import BoxVersion, B_CONFIRMED
    fake = BoxVersion(box_id="FAKE-1", order_id="F-ORDER", version=9,
                      state=B_CONFIRMED, label_id="FAKE-LABEL")
    sb.boxes[fake.box_id] = fake
    sb.orders["F-ORDER"].box_ids.append(fake.box_id)
    sb.receipts[fake.box_id] = []
    rep = sb.report()
    print(f"  对账 ok={rep['ok']}  账本链问题={rep['ledger_chain_problems']}")
    for f in rep["findings"]:
        print(f"    - {f}")
    for a in rep.get("advisories", []):
        print(f"    ~ {a}")
    return rep


CASES = [
    ("A", case_a_clean),
    ("B", case_b_reply_lost),
    ("C", case_c_old_unused),
    ("D", case_d_hold_then_ship),
    ("E", case_e_offline),
    ("F", case_f_reconcile),
]


def main(argv):
    as_json = "--json" in argv
    only = [a for a in argv if not a.startswith("--")]
    artifacts = {}
    for name, fn in CASES:
        if only and name not in only:
            continue
        line(f"场景 {name}")
        root = tempfile.mkdtemp(prefix=f"craft_{name}_")
        sb = Sandbox(root)
        report = fn(sb)
        print(f"\n  账本: {len(sb.ledger.entries)} 条, "
              f"链校验={'OK' if not sb.ledger.verify_chain() else 'BROKEN'}")
        if as_json:
            artifacts[name] = {
                "root": root,
                "report": report,
                "orders": {o: {"state": sb.orders[o].state,
                               "first": sb.orders[o].first_shipment_box_id,
                               "boxes": sb.orders[o].box_ids,
                               "needs": sb.orders[o].supplement_need_ids}
                           for o in sb.orders},
                "alerts": sb.alerts,
                "ledger": [{"seq": e.seq, "event": e.event, "hash": e.hash}
                           for e in sb.ledger.entries],
            }
    if as_json:
        out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "audit_trail.json")
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(artifacts, fh, ensure_ascii=False, indent=2, default=str)
        print(f"\nJSON audit trail -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
