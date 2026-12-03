"""事故隔离与放行 · 可复跑案例 / accident isolation walkthrough.

运行:  python3 demo/accident_demo.py
       python3 demo/accident_demo.py --json      # 另写 demo/accident_audit.json

同一份接触记录, 在补充先后证据之后, 从"全部隔离、一件都借不出"变成
"确定串色的一件仍隔离、另外两件确定洁净可以照常借出"——完全不用改操作清单.

场景:
  一  封存时的判定: 三条操作(工装验净 + 两次接触)无语序证据 -> 三件样品都
      可能串色, 全部从借展排期移除, 已发出的交接回执不受影响
  二  后补先后关系: 同一份操作, 补上"先接触 S1、再验净、再接触 S2/S3"
      -> S1 确定串色, S2/S3 确定洁净, 排期按原预约优先级重排
  三  已借出但需隔离: 列出当前持有人与实际交接回执; 归还本身不解除隔离
  四  现场验净: 质检员对在库样品按事故登记一次现场验净, 解除该事故隔离,
      保留封存判定; 另一宗事故仍要求隔离时仍不可借
  五  补证不成: 与原证据无法同时成立的关系整次拒绝, 一条也不写入
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from craftsim import Sandbox, Conflict

STATUS_ZH = {"waitlist": "候补", "scheduled": "已排上", "picked_up": "已领样",
             "cancelled": "已取消", "no_show": "失约", "returned": "已还清"}
VERDICT_ZH = {"certain_contaminated": "确定串色", "possible": "可能串色",
              "certain_clean": "确定洁净"}

TRAIL = []


def line(title):
    print(f"\n{'=' * 10} {title} {'=' * 10}")


def note(obj):
    TRAIL.append(obj)


def day(sb, offset):
    return (date.fromisoformat(sb.loan_desk.today) + timedelta(days=offset)).isoformat()


def contact(op_id, sid, tid="T1"):
    return {"op_id": op_id, "kind": "contact", "sample_id": sid, "tooling_id": tid}


def clean(op_id, tid, target_type="tooling"):
    return {"op_id": op_id, "kind": "clean", "target_type": target_type,
            "target_id": tid}


def ship_and_admit(sb, samples):
    """samples: [(sample_id, category)] — 走完整的原发货流程再到库登记."""
    bags = [f"bag-{i}" for i in range(1, len(samples) + 1)]
    sb.set_packing_version(1, max(6, len(bags)))
    sb.create_order("O1", [(b, 100) for b in bags])
    for b in bags:
        sb.weigh("O1", b, "A", 100)
    box = sb.build_box("O1", 1)
    dr = sb.submit_dispatch("O1", box.box_id)
    assert dr.proof, dr
    assignments = [{"bag_id": bags[i], "sample_id": sid, "category": cat}
                   for i, (sid, cat) in enumerate(samples)]
    sb.register_arrival(box.box_id, assignments, f"REQ-ARR-{box.box_id}")
    return box


def show_samples(sb):
    for row in sb.isolation_report():
        verdicts = ", ".join(f"{aid}={VERDICT_ZH[v]}"
                             for aid, v in row["sealed_verdicts"].items())
        state = "隔离" if row["isolated"] else "可借"
        print(f"    {row['sample_id']}  {state}  封存判定: {verdicts}  "
              f"在库={row['location'] == 'in_warehouse'}")


def show_schedule(sb):
    for v in sb.list_loans():
        plan = ", ".join(f"{b}→{s}" for b, s in sorted(v["assignment"].items())) or "-"
        print(f"    {v['loan_id']} [{v['borrower']}] {v['start_day']}~{v['return_day']} "
              f"{STATUS_ZH[v['status']]}  排期: {plan}")
    for sid in ("S1", "S2", "S3"):
        q = sb.sample_loanability(sid) if any(
            s["sample_id"] == sid for s in sb.list_warehouse_samples()) else None
        if q:
            print(f"    {sid}: {'可领出' if q['loanable'] else '不可领出'}"
                  f"{'（' + ','.join(q['isolating_accidents']) + '）' if q['isolating_accidents'] else ''}")


# ============================================================ scenarios
def scenario_one_and_two():
    line("场景一  封存时只有操作清单, 无语序证据")
    sb = Sandbox(tempfile.mkdtemp())
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷"), ("S3", "刺绣")])
    first = sb.submit_loan("甲展", day(sb, 1), day(sb, 4),
                           [{"booth_id": "W1", "categories": ["陶瓷"]}], "REQ-1")
    second = sb.submit_loan("乙展", day(sb, 1), day(sb, 4),
                            [{"booth_id": "W2", "categories": ["陶瓷"]}], "REQ-2")
    third = sb.submit_loan("丙展", day(sb, 1), day(sb, 4),
                           [{"booth_id": "W3", "categories": ["刺绣"]}], "REQ-3")
    print("  登记时三张预约都在排期上:")
    show_schedule(sb)

    ops = [clean("qt", "T1"), contact("c1", "S1"),
           contact("c2", "S2"), contact("c3", "S3")]
    acc = sb.register_accident("T1", ops, "REQ-ACC-1", registered_by="质检员甲",
                               day=sb.loan_desk.today)
    print(f"\n  事故 {acc['accident_id']} 封存, 操作清单固定为 "
          f"{[o['op_id'] for o in acc['operations']]}, 未登记任何先后关系")
    print(f"  可能的完整操作顺序数: {acc['final_states']}")
    show_samples(sb)
    print("  三件都可能串色 -> 全部从借展排期移除:")
    show_schedule(sb)
    note({"scenario": "sealed", "accident": acc["accident_id"],
          "sealed_verdicts": acc["sealed_verdicts"],
          "final_states": acc["final_states"],
          "loanable": {s: sb.sample_loanability(s)["loanable"]
                       for s in ("S1", "S2", "S3")}})

    line("场景二  同一份接触记录, 补上先后证据后改变可领出的样品")
    out = sb.add_accident_orderings(
        acc["accident_id"],
        [{"before": "c1", "after": "qt"},    # 先接触 S1, 当时工装还带颜料
         {"before": "qt", "after": "c2"},    # 验净之后才接触 S2
         {"before": "qt", "after": "c3"}],   # 验净之后才接触 S3
        "REQ-ACC-ORD-1")
    print(f"  补证后: 可能的完整操作顺序数 {out['final_states']}")
    show_samples(sb)
    print("  S1 确定串色继续隔离; S2/S3 确定洁净恢复可借, 且按原预约优先级重排:")
    show_schedule(sb)
    print("  说明: 甲展登记在先, 先占到唯一确定洁净的陶瓷件 S2; 乙展只能候补——"
          "重排只按原预约优先级, 不改写已发出的交接回执.")
    receipt_before = [r["receipt_id"] for r in sb.list_handover_receipts()]
    note({"scenario": "supplemented", "accident": acc["accident_id"],
          "orderings_added": [{"before": "c1", "after": "qt"},
                              {"before": "qt", "after": "c2"},
                              {"before": "qt", "after": "c3"}],
          "current_verdicts": out["current_verdicts"],
          "final_states": out["final_states"],
          "loanable": {s: sb.sample_loanability(s)["loanable"]
                       for s in ("S1", "S2", "S3")}})
    assert sb.sample_loanability("S1")["loanable"] is False
    assert sb.sample_loanability("S2")["loanable"] is True
    assert sb.sample_loanability("S3")["loanable"] is True
    assert sb.loan_status(first["loan_id"])["status"] == "scheduled"
    assert sb.loan_status(second["loan_id"])["status"] == "waitlist"
    assert sb.loan_status(third["loan_id"])["status"] == "scheduled"
    assert sb.report()["ok"]

    line("场景五  新增关系若与原证据无法同时成立, 整次拒绝")
    before = sb.accident_status(acc["accident_id"])["orderings"]
    try:
        sb.add_accident_orderings(acc["accident_id"],
                                  [{"before": "qt", "after": "c1"}],
                                  "REQ-ACC-ORD-BAD")
        raise AssertionError("contradictory supplement should have been refused")
    except Conflict as exc:
        print(f"  补 '验净先于接触 S1' 被拒绝: {exc}")
    after = sb.accident_status(acc["accident_id"])["orderings"]
    print(f"  已有关系条数 {len(before)} -> {len(after)} (整次拒绝, 一条未写)")
    assert len(before) == len(after)
    note({"scenario": "refuted", "orderings_unchanged": len(after),
          "verdicts": sb.accident_status(acc["accident_id"])["current_verdicts"]})
    return sb, acc


def scenario_three_and_four(sb, acc):
    line("场景三  仍需隔离却已借出的样品: 持有人与实际交接回执")
    # 新构造: 事故封存前甲展已把 S1 实际领走
    sb2 = Sandbox(tempfile.mkdtemp())
    ship_and_admit(sb2, [("S1", "陶瓷"), ("S2", "陶瓷")])
    loan = sb2.submit_loan("甲展", day(sb2, 1), day(sb2, 5),
                           [{"booth_id": "W1", "categories": ["陶瓷"]}], "REQ-P")
    sb2.advance_business_day("REQ-D1", 1)
    rc = sb2.pickup_loan(loan["loan_id"],
                         [{"booth_id": "W1", "sample_id": "S1"}], "REQ-PICK")
    print(f"  甲展 {rc['outbound_day']} 领走 S1, 交接回执 {rc['receipt_id']}")
    # 没有先后关系: S1 与 S2 都只是"可能串色"; S1 已在外 -> 需隔离却已借出
    acc2 = sb2.register_accident("T1", [
        clean("qt", "T1"), contact("c1", "S1"), contact("c2", "S2")],
        "REQ-ACC-2", registered_by="质检员乙", day=sb2.loan_desk.today)
    print(f"  事故 {acc2['accident_id']} 封存后 S1/S2 都需隔离 (S1 已在外):")
    out = sb2.list_isolated_out_samples()
    for row in out:
        print(f"    样品 {row['sample_id']} 持有人 {row['holder']} "
              f"回执 {row['receipt_id']} 出库日 {row['outbound_day']} "
              f"约定归还日 {row['return_day']} 事故 {row['isolating_accidents']}")
    ret = sb2.return_loan_samples(loan["loan_id"], ["S1"], "REQ-RET")
    print(f"  照原规则归还 S1 ({ret['day']}); 归还本身不解除隔离: "
          f"S1 仍{'可借' if sb2.sample_loanability('S1')['loanable'] else '不可借'}")
    print(f"  交接回执未被改写: {[(r['receipt_id'], r['handed'], r['returned']) for r in sb2.list_handover_receipts()]}")
    note({"scenario": "isolated_out", "out": out, "after_return_loanable":
          sb2.sample_loanability("S1")["loanable"],
          "receipts": sb2.list_handover_receipts()})

    line("场景四  质检员现场验净: 解除该事故隔离, 保留封存判定")
    out = sb2.field_clean_sample(acc2["accident_id"], ["S1"], "质检员乙", "REQ-FC")
    print(f"  现场验净回执 {out['field_clean_receipt']['receipt_id']}: "
          f"样品 {out['field_clean_receipt']['sample_ids']}, 经办 {out['field_clean_receipt']['actor']}")
    print(f"    封存判定保留: {out['sealed_verdicts']}  "
          f"解除时判定: {out['field_clean_receipt']['verdicts_at_release']}")
    print(f"    S1 现在{'可领出' if sb2.sample_loanability('S1')['loanable'] else '不可领出'}; "
          f"本事故内仍隔离: {out['still_isolated']}")
    # 另一宗事故仍要求隔离: S1 进第二宗事故, 即使第一宗已验净也不可借
    acc3 = sb2.register_accident("T2", [contact("d1", "S1", "T2")],
                                 "REQ-ACC-3", registered_by="质检员丙")
    print(f"  另立事故 {acc3['accident_id']} (S1 确定串色) -> "
          f"S1 {'可领出' if sb2.sample_loanability('S1')['loanable'] else '不可领出'}, "
          f"仍需隔离的事故: {sb2.sample_loanability('S1')['isolating_accidents']}")
    note({"scenario": "field_clean", "receipt": out["field_clean_receipt"],
          "still_isolated": out["still_isolated"],
          "another_accident":
          sb2.sample_loanability("S1")["isolating_accidents"]})


def main():
    sb, acc = scenario_one_and_two()
    scenario_three_and_four(sb, acc)
    print("\n全部事故隔离案例演示完成: 同一份接触记录在补证后, "
          "确定串色的样品继续隔离, 确定洁净的样品恢复借用.")
    if "--json" in sys.argv:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "accident_audit.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(TRAIL, fh, ensure_ascii=False, indent=1, sort_keys=True)
        print(f"审计轨迹已写入 {path}")


if __name__ == "__main__":
    main()
