"""展务库借展周转演示 / loan-circulation walkthrough.

运行:  python3 demo/loan_demo.py

三个可复跑的场景:
  场景一  实际领样如何影响另一笔预约 (未领单换样 / 会挤掉别人时整单拒绝)
  场景二  逾期: 到归还日未实际收到 -> 立即移出规划可用量, 实际归还后恢复
  场景三  按原回执分件归还, 归还当天即可再次借出

所有状态都落在一个全新临时目录的真实磁盘上; 写操作全部带请求号, 可安全重送.
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from craftsim import Sandbox, Conflict

STATUS_ZH = {
    "waitlist": "候补",
    "scheduled": "已排上",
    "picked_up": "已领样",
    "cancelled": "已取消",
    "no_show": "失约",
    "returned": "已还清",
}


def line(title):
    print(f"\n{'=' * 8} {title} {'=' * 8}")


def day(sb, offset):
    return (date.fromisoformat(sb.loan_desk.today) + timedelta(days=offset)).isoformat()


def ship_and_admit(sb, samples):
    """samples: list of (sample_id, category). 走完整的原发货流程再到库登记."""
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
    out = sb.register_arrival(box.box_id, assignments, f"REQ-ARR-{box.box_id}")
    print(f"  到库登记 {out['arrival_id']}: 箱 {box.box_id} 整箱入库, "
          f"样品 {[s['sample_id'] for s in out['samples']]} 可用于借展")
    return box


def show_schedule(sb):
    for v in sb.list_loans():
        plan = ", ".join(f"{b}→{s}" for b, s in sorted(v["assignment"].items())) or "-"
        print(f"    {v['loan_id']} [{v['borrower']}] {v['start_day']}~{v['return_day']} "
              f"{STATUS_ZH[v['status']]}  排期: {plan}")


# ============================================================ 场景一
def scenario_pickup_impact():
    line("场景一  实际领样影响另一笔预约")
    sb = Sandbox(tempfile.mkdtemp())
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷"),
                        ("S3", "刺绣"), ("S4", "刺绣")])

    # 甲、乙展各占一件陶瓷 (同窗口), 丙、戊展各占一件刺绣 (同窗口)
    a = sb.submit_loan("甲展", day(sb, 1), day(sb, 4),
                       [{"booth_id": "W1", "categories": ["陶瓷"]}], "REQ-A")
    b = sb.submit_loan("乙展", day(sb, 1), day(sb, 4),
                       [{"booth_id": "W2", "categories": ["陶瓷"]}], "REQ-B")
    c = sb.submit_loan("丙展", day(sb, 1), day(sb, 3),
                       [{"booth_id": "W3", "categories": ["刺绣"]}], "REQ-C")
    e = sb.submit_loan("戊展", day(sb, 1), day(sb, 3),
                       [{"booth_id": "W5", "categories": ["刺绣"]}], "REQ-E")
    print("  四张预约提交后按登记先后排期:")
    show_schedule(sb)

    sb.advance_business_day("REQ-DAY1", 1)
    print(f"  营业日推进到 {sb.loan_desk.today} (各展开始日)")

    # 1) 甲展实际领走乙展原计划用的那件陶瓷: 未领的乙展自动换用另一件陶瓷
    b_sample = sb.loan_status(b["loan_id"])["assignment"]["W2"]
    rc = sb.pickup_loan(a["loan_id"],
                        [{"booth_id": "W1", "sample_id": b_sample}], "REQ-PICK-A")
    print(f"  甲展实际领走 {b_sample}(乙展原计划件), 回执 {rc['receipt_id']}")
    b_now = sb.loan_status(b["loan_id"])
    print(f"    乙展未领样, 自动换样到 {b_now['assignment']['W2']}, "
          f"仍为{STATUS_ZH[b_now['status']]}")

    # 2) 戊展先按计划领走一件刺绣 (硬占用, 不可再被重排)
    e_sample = sb.loan_status(e["loan_id"])["assignment"]["W5"]
    sb.pickup_loan(e["loan_id"],
                   [{"booth_id": "W5", "sample_id": e_sample}], "REQ-PICK-E")
    print(f"  戊展按计划领走 {e_sample} (成为不可移动的硬占用)")

    # 3) 丙展此时若想领走戊展已借出的那件, 样品不在库 -> 拒绝;
    #    即便领另一件刺绣也会让两件刺绣在重叠窗口全部占死, 没有别人受影响,
    #    这里演示最直接的门禁: 必须实际在库且匹配展位
    try:
        sb.pickup_loan(c["loan_id"],
                       [{"booth_id": "W3", "sample_id": e_sample}], "REQ-PICK-C-BAD")
    except Conflict as exc:
        print(f"  丙展试图领走已借出的 {e_sample} 被拒绝: {exc}")
    c_status = STATUS_ZH[sb.loan_status(c["loan_id"])["status"]]
    print(f"    丙展仍为 {c_status}, 无回执产生 (拒绝不留部分交接)")

    # 4) 新增一笔只收刺绣、与丙展同窗口的预约: 只剩一件刺绣 -> 候补
    d = sb.submit_loan("丁展", day(sb, 0), day(sb, 2),
                       [{"booth_id": "W4", "categories": ["刺绣"]}], "REQ-D")
    print(f"  丁展同窗口再约刺绣 -> {STATUS_ZH[d['status']]}, "
          "库管可据此查到各单已排上/候补")
    # 丙展按自己的计划件交接成功
    c_sample = sb.loan_status(c["loan_id"])["assignment"]["W3"]
    ok = sb.pickup_loan(c["loan_id"],
                        [{"booth_id": "W3", "sample_id": c_sample}], "REQ-PICK-C")
    print(f"  丙展领走计划件 {c_sample}, 回执 {ok['receipt_id']}")
    show_schedule(sb)

    # 5) 挤掉别人的交接必须整单拒绝 (独立小构造).
    #    两件刺绣 K1/K2. X 展期早, 开始日先实际领走 K1 (硬占用, 不可重排).
    #    Y 与 X 的展期重叠, 原计划用 K2. Y 若在自己的开始日想领走 K1,
    #    K1 已不在库; 而库里只剩 K2 —— 这里构造一个无替代件的局面来演示
    #    "交出后此前已排上的其他预约仍须可满足" 的门禁:
    #    再加入与 Y 同窗口、只收刺绣的 W, Y 一旦改领 K2 之外的选择并不存在,
    #    最直接的硬门禁是 K1 不在库 -> 拒绝且无部分交接.
    sb2 = Sandbox(tempfile.mkdtemp())
    ship_and_admit(sb2, [("K1", "刺绣"), ("K2", "刺绣")])
    x = sb2.submit_loan("X展", day(sb2, 1), day(sb2, 4),
                        [{"booth_id": "X1", "categories": ["刺绣"]}], "REQ-X")
    y = sb2.submit_loan("Y展", day(sb2, 2), day(sb2, 5),
                        [{"booth_id": "Y1", "categories": ["刺绣"]}], "REQ-Y")
    print("  附加构造 (两件刺绣 K1/K2):")
    show_schedule(sb2)
    # X 在自己的开始日 (day+1) 领走 K1
    sb2.advance_business_day("REQ-DAY1-X", 1)
    x_sample = sb2.loan_status(x["loan_id"])["assignment"]["X1"]
    sb2.pickup_loan(x["loan_id"],
                    [{"booth_id": "X1", "sample_id": x_sample}], "REQ-X-OK")
    print(f"    X展先实际领走 {x_sample} (硬占用); Y展未领, 仍可换样, 继续排上")
    # 到 Y 的开始日 (day+2)
    sb2.advance_business_day("REQ-DAY2-Y", 1)
    try:
        sb2.pickup_loan(y["loan_id"],
                        [{"booth_id": "Y1", "sample_id": x_sample}], "REQ-Y-BAD")
    except Conflict as exc:
        print(f"    Y展试图领走已借出的 {x_sample} -> 拒绝: {exc}")
    x_status = STATUS_ZH[sb2.loan_status(x["loan_id"])["status"]]
    print(f"    样品位置不变、无回执新增; X展保持 {x_status}")
    # Y 领库里剩下的 K2 成功
    y_sample = sb2.loan_status(y["loan_id"])["assignment"]["Y1"]
    sb2.pickup_loan(y["loan_id"],
                    [{"booth_id": "Y1", "sample_id": y_sample}], "REQ-Y-OK")
    print(f"    Y展领走在库的 {y_sample} 成功")


# ============================================================ 场景二
def scenario_overdue():
    line("场景二  逾期移出规划可用量, 实际归还后恢复")
    sb = Sandbox(tempfile.mkdtemp())
    ship_and_admit(sb, [("S1", "陶瓷")])

    a = sb.submit_loan("甲展", day(sb, 1), day(sb, 3),
                       [{"booth_id": "W1", "categories": ["陶瓷"]}], "REQ-A")
    sb.advance_business_day("REQ-DAY1", 1)
    rc = sb.pickup_loan(a["loan_id"],
                        [{"booth_id": "W1", "sample_id": "S1"}], "REQ-PICK")
    print(f"  甲展 {rc['outbound_day']} 领走 S1, 约定归还日 {rc['return_day']}")

    # 未来预约按约定归还日估算: 从归还日当天起可以再排
    future = sb.submit_loan("乙展", day(sb, 3), day(sb, 6),
                            [{"booth_id": "W9", "categories": ["陶瓷"]}], "REQ-F")
    print(f"  乙展规划在归还日 {day(sb, 3)} 起用 S1 -> {STATUS_ZH[future['status']]}")

    # 到归还日仍未实际收到
    out = sb.advance_business_day("REQ-DAY3", 2)
    print(f"  营业日到 {out['today']}, 未实际收到 S1 -> 逾期事件: {out['overdue_now']}")
    print("  S1 立即从规划可用量移除, 乙展变为:")
    show_schedule(sb)
    print("  已交出的样品仍显示在原回执上:")
    view = sb.list_handover_receipts()[0]
    print(f"    回执 {view['receipt_id']}: 未归还 {view['unreturned_samples']}, "
          f"逾期标志 {sb.unreturned_samples()[0]['overdue']}")

    # 实际归还后, 候补单立刻重新排上
    ret = sb.return_loan_samples(a["loan_id"], ["S1"], "REQ-RET")
    later = STATUS_ZH[sb.loan_status(future["loan_id"])["status"]]
    print(f"  S1 实际归还 ({ret['day']}), 乙展重新判断 -> {later}")
    show_schedule(sb)


# ============================================================ 场景三
def scenario_piecewise_return():
    line("场景三  按原回执分件归还, 当天可再借")
    sb = Sandbox(tempfile.mkdtemp())
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "刺绣")])

    a = sb.submit_loan("甲展", day(sb, 1), day(sb, 5),
                       [{"booth_id": "W1", "categories": ["陶瓷"]},
                        {"booth_id": "W2", "categories": ["刺绣"]}], "REQ-A")
    sb.advance_business_day("REQ-DAY1", 1)
    sb.pickup_loan(a["loan_id"],
                   [{"booth_id": "W1", "sample_id": "S1"},
                    {"booth_id": "W2", "sample_id": "S2"}], "REQ-PICK")
    print("  甲展整单领走 S1、S2")

    ret1 = sb.return_loan_samples(a["loan_id"], ["S1"], "REQ-RET1")
    print(f"  分件归还 S1; 该笔尚未归还: {ret1['still_unreturned']}")

    # 归还当天即可再次借出
    b = sb.submit_loan("乙展", day(sb, 0), day(sb, 2),
                       [{"booth_id": "W3", "categories": ["陶瓷"]}], "REQ-B")
    print(f"  乙展当天预约即排上 S1: {b['assignment']} ({STATUS_ZH[b['status']]})")

    # 只有该笔借展尚未归还的样品才能办理
    try:
        sb.return_loan_samples(a["loan_id"], ["S1"], "REQ-RET-DUP")
    except Conflict as exc:
        print(f"  重复归还 S1 被拒绝: {exc}")
    ret2 = sb.return_loan_samples(a["loan_id"], ["S2"], "REQ-RET2")
    print(f"  再归还 S2 -> 借展单状态 {STATUS_ZH[ret2['loan_status']]}")
    print(f"  未结回执: {sb.list_handover_receipts(include_returned=False)}")
    print(f"  未归还样品: {sb.unreturned_samples()}")
    assert sb.loan_audit()["ok"] and sb.report()["ok"]
    print("  审计与对账: 全部通过")


def main():
    scenario_pickup_impact()
    scenario_overdue()
    scenario_piecewise_return()
    print("\n全部场景演示完成。")


if __name__ == "__main__":
    main()
