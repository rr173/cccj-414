"""借展押金结算 · 可复跑财务案例 (deposit guarantee settlement walkthrough).

运行:
    python3 demo/deposit_demo.py            # 人读演示 + 内置断言核对
    python3 demo/deposit_demo.py --json     # 另写 demo/deposit_audit.json

所有款项均为本地模拟、整数分记账; 每个场景都落在全新临时目录的真实磁盘上,
写操作全部带请求号, 可安全重送. 本脚本末尾的断言同时是可复跑的核对清单:

  1. 同一担保账户内三笔出资、范围不同, 领样后各笔"单独最多能退"受担保范围瓶颈约束;
  2. 同一金额 1500 分从 C1(北方赞助方, 独保乙展 S2) 退被整笔拒绝,
     从 C2(南方赞助方, 只担保甲展且有余) 退成功 —— 即使账户总余额足够;
  3. 甲展两件赔付归还 (S1 赔 1000、S3 赔 4000) 按
     "样品字典序 -> 出资登记先后 -> 每步取保住其余担保的最大值" 扣款:
     S1 的 1000 由 C1 承担; C1 余额只剩 4000 且须独保乙展 S2,
     故 S3 的 4000 改由 C2 承担;
  4. 赔付后其余在外件 S2(上限4000)、S4(上限3000) 仍足额覆盖;
  5. 重启后实物、出资、退款、扣款来源与请求号记录只办成一边的情况不存在.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from craftsim import Sandbox, Conflict

# 演示金额单位: 内部一律整数分; 展示时换算为元.
def yuan(cents: int) -> str:
    return f"{cents / 100:.2f} 元（{cents} 分）"


def line(title: str) -> None:
    print(f"\n{'=' * 9} {title} {'=' * 9}")


def day(sb: Sandbox, offset: int) -> str:
    return (date.fromisoformat(sb.loan_desk.today) + timedelta(days=offset)).isoformat()


def build_tour(root: str) -> tuple:
    """走完整发货/到库流程, 建五件样品与三笔同窗口借展.

    排期 (按预约登记先后的严格优先级 + 二分图匹配) 固定为:
      L1 甲展: W1 陶瓷 -> S1, W2 刺绣 -> S3 (两件)
      L2 乙展: W3 陶瓷 -> S2
      L3 丙展: W4 刺绣 -> S4
      S5 陶瓷: 账户内登记上限但本轮不交出的备用件.
    """
    sb = Sandbox(root)
    samples = [("S1", "陶瓷"), ("S2", "陶瓷"), ("S3", "刺绣"),
               ("S4", "刺绣"), ("S5", "陶瓷")]
    bags = [f"bag-{i}" for i in range(1, len(samples) + 1)]
    sb.set_packing_version(1, max(6, len(bags)))
    sb.create_order("O1", [(b, 100) for b in bags])
    for b in bags:
        sb.weigh("O1", b, "A", 100)
    box = sb.build_box("O1", 1)
    dr = sb.submit_dispatch("O1", box.box_id)
    assert dr.proof, dr
    sb.register_arrival(box.box_id, [
        {"bag_id": bags[i], "sample_id": sid, "category": cat}
        for i, (sid, cat) in enumerate(samples)], "ARR-1")

    l1 = sb.submit_loan("甲展", day(sb, 1), day(sb, 5),
                        [{"booth_id": "W1", "categories": ["陶瓷"]},
                         {"booth_id": "W2", "categories": ["刺绣"]}], "REQ-L1")
    l2 = sb.submit_loan("乙展", day(sb, 1), day(sb, 5),
                        [{"booth_id": "W3", "categories": ["陶瓷"]}], "REQ-L2")
    l3 = sb.submit_loan("丙展", day(sb, 1), day(sb, 5),
                        [{"booth_id": "W4", "categories": ["刺绣"]}], "REQ-L3")
    assert l1["assignment"] == {"W1": "S1", "W2": "S3"}
    assert l2["assignment"] == {"W3": "S2"}
    assert l3["assignment"] == {"W4": "S4"}
    return sb, l1["loan_id"], l2["loan_id"], l3["loan_id"]


def open_account_and_fund(sb: Sandbox, l1: str, l2: str, l3: str,
                          open_req: str = "REQ-OPEN") -> str:
    """开户 (固定成员与上限) + 三笔范围不同的出资."""
    acc = sb.open_guarantee_account(
        [l1, l2, l3],
        {"S1": 6000, "S2": 4000, "S3": 5000, "S4": 3000, "S5": 2000},
        open_req)
    aid = acc["account_id"]
    sb.register_contribution(aid, "C1", "北方赞助方", 5000, [l1, l2], "REQ-C1")
    sb.register_contribution(aid, "C2", "南方赞助方", 12000, [l1], "REQ-C2")
    sb.register_contribution(aid, "C3", "绣艺基金", 4000, [l3], "REQ-C3")
    return aid


def collect_all(sb: Sandbox, l1: str, l2: str, l3: str):
    sb.advance_business_day("REQ-DAY1", 1)  # 营业日到各单开始日
    p1 = sb.pickup_loan(l1, [{"booth_id": "W1", "sample_id": "S1"},
                             {"booth_id": "W2", "sample_id": "S3"}], "REQ-PICK-L1")
    p2 = sb.pickup_loan(l2, [{"booth_id": "W3", "sample_id": "S2"}], "REQ-PICK-L2")
    p3 = sb.pickup_loan(l3, [{"booth_id": "W4", "sample_id": "S4"}], "REQ-PICK-L3")
    return p1, p2, p3


def print_contrib_table(sb: Sandbox, aid: str) -> dict:
    view = sb.guarantee_account(aid)
    print("  账户", aid, "固定成员", view["loan_ids"])
    print("  赔付上限(分):", view["caps_cents"])
    print(f"  {'出资编号':<5}{'出资方':<8}{'登记金额':>12}{'已退':>8}"
          f"{'已扣赔付':>10}{'剩余':>10}{'单独最多可退':>14}  担保单")
    table = {}
    for c in view["contributions"]:
        table[c["contrib_id"]] = c
        print(f"  {c['contrib_id']:<6}{c['sponsor']:<9}"
              f"{c['amount_cents']:>10}分{c['refunded_cents']:>7}分"
              f"{c['deducted_cents']:>9}分{c['remaining_cents']:>9}分"
              f"{c['max_refundable_cents']:>13}分  {c['guarantees']}")
    cov = view["coverage"]
    print(f"  当前在外担保需求合计 {cov['required_cents']} 分; "
          f"各出资剩余合计 {cov['balance_cents']} 分; 范围约束下可足额覆盖: {cov['covered']}")
    print("  一套可行的担保留额安排 (可在合资格出资间重排, 非冻结):")
    for sid, srcs in sorted(cov["feasible_allocation"].items()):
        print(f"    {sid} 上限 {dict((o['sample_id'], o['cap_cents']) for o in cov['obligations']).get(sid)} 分 <- "
              + ", ".join(f"{s['contrib_id']} {s['amount']}分" for s in srcs))
    return table


def scenario_refund_comparison(trace: dict) -> None:
    line("场景一  同金额从两笔不同出资退款的对比 (两个全新同构巡展)")
    amount = 1500  # 15.00 元, 同一金额
    result = {"same_amount_cents": amount, "branches": {}}

    # 分支 A: 从 C1 (北方赞助方, 担保 L1+L2; C1 是乙展 S2 的唯一担保款) 退
    root_a = tempfile.mkdtemp(prefix="craft_deposit_refund_c1_")
    sA, a1, a2, a3 = build_tour(root_a)
    aidA = open_account_and_fund(sA, a1, a2, a3, "REQ-OPEN-A")
    collect_all(sA, a1, a2, a3)
    max_a = sA.contribution_status(aidA, "C1")["max_refundable_cents"]
    print(f"  分支 A: 尝试从 C1(北方赞助方) 退 {yuan(amount)}; C1 单独最多可退 {yuan(max_a)}")
    rejected = None
    try:
        sA.refund_contribution(aidA, "C1", amount, "REQ-REF-A")
    except Conflict as exc:
        rejected = str(exc)
        print(f"    -> 整笔拒绝: {rejected}")
    assert rejected is not None and f"largest safe refund for this contribution is {max_a}" in rejected
    assert sA.list_contribution_refunds(aidA) == []  # 拒绝不留退款
    # 财务改退安全上限 1000 分, 成功
    ok_a = sA.refund_contribution(aidA, "C1", max_a, "REQ-REF-A-SAFE")
    print(f"    -> 改退安全额 {yuan(max_a)} 成功: 退款单 {ok_a['refund_id']}, "
          f"收款方 {ok_a['payee']}, C1 剩余 {yuan(ok_a['remaining_cents'])}")
    result["branches"]["C1"] = {
        "contrib": "C1", "sponsor": "北方赞助方", "requested": amount,
        "max_refundable_before": max_a, "rejected": rejected is not None,
        "safe_refund": max_a, "safe_result": ok_a,
        "refunds": sA.list_contribution_refunds(aidA),
        "audit_ok": sA.loan_audit()["ok"],
    }
    assert sA.loan_audit()["ok"]

    # 分支 B: 从 C2 (南方赞助方, 仅担保甲展 L1; L1 的两件还可由 C1 分担) 退同额
    root_b = tempfile.mkdtemp(prefix="craft_deposit_refund_c2_")
    sB, b1, b2, b3 = build_tour(root_b)
    aidB = open_account_and_fund(sB, b1, b2, b3, "REQ-OPEN-B")
    collect_all(sB, b1, b2, b3)
    max_b = sB.contribution_status(aidB, "C2")["max_refundable_cents"]
    print(f"  分支 B: 尝试从 C2(南方赞助方) 退同样 {yuan(amount)}; C2 单独最多可退 {yuan(max_b)}")
    ok_b = sB.refund_contribution(aidB, "C2", amount, "REQ-REF-B")
    print(f"    -> 退款成功: 退款单 {ok_b['refund_id']}, 收款方 {ok_b['payee']}, "
          f"C2 剩余 {yuan(ok_b['remaining_cents'])} (退款后单独最多可退 "
          f"{yuan(ok_b['max_refundable_cents'])})")
    print(f"    -> 退款后覆盖仍足额: covered={ok_b['coverage']['covered']}, "
          f"需求 {ok_b['coverage']['required_cents']} 分 / 余额 "
          f"{ok_b['coverage']['balance_cents']} 分")
    assert ok_b["coverage"]["covered"] is True
    assert ok_b["remaining_cents"] == 10500 and ok_b["max_refundable_cents"] == 500
    refunds_b = sB.list_contribution_refunds(aidB)
    assert len(refunds_b) == 1 and refunds_b[0]["payee"] == "南方赞助方"
    result["branches"]["C2"] = {
        "contrib": "C2", "sponsor": "南方赞助方", "requested": amount,
        "max_refundable_before": max_b, "accepted": True, "result": ok_b,
        "refunds": refunds_b, "audit_ok": sB.loan_audit()["ok"],
    }
    assert sB.loan_audit()["ok"]

    print("  对比结论: 账户总余额都超过退款额, 但 C1 的钱因担保范围集中"
          "(乙展 S2 只能由 C1 赔付) 而不能提前退回 1500 分; "
          "C2 有可重排的分担空间, 同额退款成功. 退款门禁按各笔款自己的担保范围计算.")
    trace["refund_comparison"] = result


def scenario_return_and_coverage(trace: dict):
    line("场景二  甲展赔付归还: 优先级扣款来源 + 赔付后其余在外件担保")
    root = tempfile.mkdtemp(prefix="craft_deposit_return_")
    sb, l1, l2, l3 = build_tour(root)
    aid = open_account_and_fund(sb, l1, l2, l3)
    p1, p2, p3 = collect_all(sb, l1, l2, l3)
    print("  领样完成, 领样后出资台账:")
    table = print_contrib_table(sb, aid)
    assert table["C1"]["max_refundable_cents"] == 1000
    assert table["C2"]["max_refundable_cents"] == 2000
    assert table["C3"]["max_refundable_cents"] == 1000

    # 库管归还甲展两件实物并给出最终赔付额: S1 完好小损赔 1000; S3 损坏赔 4000.
    ret = sb.return_loan_samples(
        l1, ["S3", "S1"], "REQ-RET-L1",
        compensations={"S1": 1000, "S3": 4000})
    print(f"\n  归还单 {ret['return_id']}: 本次收回 S1、S3; 最终赔付 "
          f"{ret['compensations']} (分; 均不超过各自上限)")
    print("  同一笔归还的扣款顺序 (样品字典序 S1<S3, 再按出资登记先后):")
    for d in ret["deductions"]:
        print(f"    槽位#{d['priority']}  {d['sample_id']} 赔付扣款 -> "
              f"{d['contrib_id']} {d['sponsor']}  {yuan(d['amount_cents'])}")
    # 核对确定性结果
    assert [(d["sample_id"], d["contrib_id"], d["amount_cents"])
            for d in ret["deductions"]] == [
        ("S1", "C1", 1000), ("S3", "C2", 4000)]

    cov = ret["coverage"]
    print(f"\n  释放甲展两件原上限占用后, 其余在外件担保核对: "
          f"covered={cov['covered']}, 需求 {cov['required_cents']} 分")
    for o in cov["obligations"]:
        print(f"    在外 {o['sample_id']} ({o['loan_id']}) 上限 {o['cap_cents']} 分")
    assert cov["covered"] is True and cov["required_cents"] == 7000
    assert {o["sample_id"] for o in cov["obligations"]} == {"S2", "S4"}

    print("  赔付后各笔出资:")
    after = {}
    for c in ret["contributions"]:
        after[c["contrib_id"]] = c
        print(f"    {c['contrib_id']} {c['sponsor']}: 登记 {c['amount_cents']} 分, "
              f"已退 {c['refunded_cents']}, 已扣赔付 {c['deducted_cents']}, "
              f"剩余 {c['remaining_cents']}, 单独最多可退 {c['max_refundable_cents']} 分")
    assert after["C1"]["remaining_cents"] == 4000
    assert after["C1"]["deducted_cents"] == 1000
    assert after["C1"]["max_refundable_cents"] == 0   # 4000 全部留给独保的 S2
    assert after["C2"]["remaining_cents"] == 8000
    assert after["C2"]["deducted_cents"] == 4000
    assert after["C2"]["max_refundable_cents"] == 8000  # 甲展已清, 无在保单
    assert after["C3"]["remaining_cents"] == 4000
    assert after["C3"]["max_refundable_cents"] == 1000  # 仍须留 3000 保 S4

    # 凭交接回执追溯在外担保与已扣赔付来源
    q = sb.receipt_guarantee_query(p1["receipt_id"])
    print(f"\n  凭交接回执 {p1['receipt_id']} 查询: 已扣赔付合计 {q['deducted_total_cents']} 分")
    for it in q["items"]:
        src = ", ".join(f"{s['contrib_id']}<-{s['amount_cents']}分"
                        for s in it["deduction_sources"]) or "无扣款"
        print(f"    {it['sample_id']}: {it['state']}, 上限 {it['cap_cents']} 分, "
              f"最终赔付 {it['final_compensation_cents']} 分, 来源: {src}")
    assert q["deducted_total_cents"] == 5000

    # 审计 + 全局对账
    audit = sb.loan_audit()
    report = sb.report()
    print(f"\n  借展审计 ok={audit['ok']} findings={audit['findings']}")
    print(f"  全局 report ok={report['ok']}")
    assert audit["ok"] and report["ok"]

    # 重启: 实物与款项在同一份原子状态文档中, 重启后一致; 旧请求号重放原结果
    root = sb.loan_desk.disk.root.rsplit("/", 1)[0]
    snap = sb.snapshot().to_dict()
    sb2 = Sandbox.from_snapshot(root, snap)
    v2 = sb2.guarantee_account(aid)
    m2 = {c["contrib_id"]: c for c in v2["contributions"]}
    assert (m2["C1"]["remaining_cents"], m2["C1"]["deducted_cents"]) == (4000, 1000)
    assert (m2["C2"]["remaining_cents"], m2["C2"]["deducted_cents"]) == (8000, 4000)
    assert sb2.receipt_guarantee_query(p1["receipt_id"])["deducted_total_cents"] == 5000
    replay = sb2.return_loan_samples(
        l1, ["S3", "S1"], "REQ-RET-L1",
        compensations={"S1": 1000, "S3": 4000})
    assert replay["return_id"] == ret["return_id"]  # 重读原成功结果, 不重复扣款
    print(f"  重启恢复后款项/实物一致; 重放归还请求号 REQ-RET-L1 得到原回执 "
          f"{replay['return_id']} (未二次扣款); 重启审计 ok={sb2.loan_audit()['ok']}")
    assert sb2.loan_audit()["ok"]

    trace["return_settlement"] = {
        "root": root, "account_id": aid, "receipt_id": p1["receipt_id"],
        "return_id": ret["return_id"], "deductions": ret["deductions"],
        "post_coverage": cov, "after": after,
        "receipt_query_total": q["deducted_total_cents"],
        "restart_ok": True,
    }


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    as_json = "--json" in argv
    trace: dict = {"unit": "integer cents (分)", "scenarios": {}}
    line("craftsim 借展押金结算 · 可复跑财务案例")
    print("  所有款项本地模拟, 整数分记账; 状态落在全新临时目录的磁盘上.")

    scenario_refund_comparison(trace["scenarios"])
    scenario_return_and_coverage(trace["scenarios"])

    line("复跑核对全部通过")
    print("  同额 1500 分: C1 退款被拒 (最大安全 1000), C2 退款成功;")
    print("  赔付扣款来源与优先级、赔付后 S2/S4 的足额担保、重启一致性均已断言核对.")

    if as_json:
        out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "deposit_audit.json")
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(trace, fh, ensure_ascii=False, indent=2, default=str)
        print(f"\nJSON 结果 -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
