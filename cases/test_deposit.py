"""借展押金担保结算 (deposit guarantee accounts) 的行为测试.

运行: python3 cases/run.py cases/test_deposit.py

覆盖:
  开户门禁 (仅未跨过开始日的已排上/候补; 每单仅一个账户; 上限正整数/样品存在)
  出资登记 (账户内唯一编号; 正整数分; 固定担保范围; 范围必须是账户成员单)
  领样担保门禁 (未登记上限不可交; 范围+余额同时覆盖新件与全部在外件; 原子拒绝)
  退款 (同额从不同出资结果不同; 范围约束; 最大可退; 整笔拒绝不留痕; 幂等)
  归还赔付 (上限校验; 字典序×登记序优先级; 最大安全扣款; 跨出资拆分;
           分件归还来源汇总; 完好零赔付; 赔付后其余在外件担保)
  查询 (出资余额/单独最大可退/已退金额与收款方; 凭回执查在外担保与扣款来源)
  请求号规则 / 重启恢复 / 并发线性化 / 审计不变量 / 纯算法与穷举参考一致
"""

import os
import sys
import json
import subprocess
import tempfile
import threading
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

import pytest
from craftsim.case import Sandbox, Conflict
from craftsim.loan import (
    L_SCHEDULED, L_WAITLIST, L_PICKED_UP, L_RETURNED, L_NOSHOW,
    S_IN, S_OUT, plan_return_deductions,
)


@pytest.fixture()
def sb():
    return Sandbox(tempfile.mkdtemp())


def day(sb, offset):
    return (date.fromisoformat(sb.loan_desk.today) + timedelta(days=offset)).isoformat()


def ship_and_admit(sb, samples, oid="O1"):
    """samples: [(sample_id, category)] -> 走完整发货+到库登记, 返回 box."""
    bags = [f"bag-{i}" for i in range(1, len(samples) + 1)]
    sb.set_packing_version(1, max(6, len(bags)))
    sb.create_order(oid, [(b, 100) for b in bags])
    for b in bags:
        sb.weigh(oid, b, "A", 100)
    box = sb.build_box(oid, 1)
    dr = sb.submit_dispatch(oid, box.box_id)
    assert dr.proof is True
    out = sb.register_arrival(box.box_id, [
        {"bag_id": bags[i], "sample_id": sid, "category": cat}
        for i, (sid, cat) in enumerate(samples)], f"ARR-{oid}")
    assert out["registered"] == len(samples)
    return box


def reserve(sb, borrower, start_off, end_off, booths, req):
    return sb.submit_loan(borrower, day(sb, start_off), day(sb, end_off),
                          booths, req)


def standard_tour(sb):
    """五件样品 + 三笔同窗口借展, 排期固定为:
    L1 甲展: W1 陶瓷->S1, W2 刺绣->S3
    L2 乙展: W3 陶瓷->S2
    L3 丙展: W4 刺绣->S4
    S5 陶瓷为账户内登记但本轮未交出的备用件.
    """
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷"), ("S3", "刺绣"),
                        ("S4", "刺绣"), ("S5", "陶瓷")])
    l1 = reserve(sb, "甲展", 1, 5,
                 [{"booth_id": "W1", "categories": ["陶瓷"]},
                  {"booth_id": "W2", "categories": ["刺绣"]}], "L1-SUB")
    l2 = reserve(sb, "乙展", 1, 5,
                  [{"booth_id": "W3", "categories": ["陶瓷"]}], "L2-SUB")
    l3 = reserve(sb, "丙展", 1, 5,
                  [{"booth_id": "W4", "categories": ["刺绣"]}], "L3-SUB")
    assert l1["status"] == L_SCHEDULED and l2["status"] == L_SCHEDULED
    assert l3["status"] == L_SCHEDULED
    assert l1["assignment"] == {"W1": "S1", "W2": "S3"}
    assert l2["assignment"] == {"W3": "S2"}
    assert l3["assignment"] == {"W4": "S4"}
    return l1["loan_id"], l2["loan_id"], l3["loan_id"]


def open_standard_account(sb, l1, l2, l3, req="GA-OPEN"):
    return sb.open_guarantee_account(
        [l1, l2, l3],
        {"S1": 6000, "S2": 4000, "S3": 5000, "S4": 3000, "S5": 2000}, req)


def register_standard_contribs(sb, aid, l1, l2, l3, req_prefix="C"):
    c1 = sb.register_contribution(aid, "C1", "北方赞助方", 5000, [l1, l2],
                                   f"{req_prefix}-C1")
    c2 = sb.register_contribution(aid, "C2", "南方赞助方", 12000, [l1],
                                   f"{req_prefix}-C2")
    c3 = sb.register_contribution(aid, "C3", "绣艺基金", 4000, [l3],
                                   f"{req_prefix}-C3")
    return c1, c2, c3


def pickup_all(sb, l1, l2, l3):
    sb.advance_business_day("DAY-START", 1)
    p1 = sb.pickup_loan(l1, [{"booth_id": "W1", "sample_id": "S1"},
                             {"booth_id": "W2", "sample_id": "S3"}], "PICK-L1")
    p2 = sb.pickup_loan(l2, [{"booth_id": "W3", "sample_id": "S2"}], "PICK-L2")
    p3 = sb.pickup_loan(l3, [{"booth_id": "W4", "sample_id": "S4"}], "PICK-L3")
    return p1, p2, p3


def expect_conflict(fn, fragment=None):
    """Run fn expecting Conflict; optionally assert the message fragment.
    Works with the no-pytest runner stub (whose raises() yields an empty box)."""
    try:
        fn()
    except Conflict as exc:
        if fragment is not None and fragment not in str(exc):
            raise AssertionError(f"expected message containing {fragment!r}, got: {exc}")
        return exc
    raise AssertionError("expected Conflict to be raised")


# ============================================================== 开户
def test_open_account_groups_scheduled_and_waitlist_before_start(sb):
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷")])
    a = reserve(sb, "A", 1, 4, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    b = reserve(sb, "B", 1, 4, [{"booth_id": "W2", "categories": ["陶瓷"]}], "LB")
    # S1/S2 两件都被 A/B 占用同窗口 -> 再来 C 必候补
    c = reserve(sb, "C", 1, 4, [{"booth_id": "W3", "categories": ["陶瓷"]}], "LC")
    assert c["status"] == L_WAITLIST
    acc = sb.open_guarantee_account([a["loan_id"], c["loan_id"]],
                                    {"S1": 1000, "S2": 1000}, "GA1")
    assert acc["account_id"].startswith("GAC-")
    assert acc["loan_ids"] == [a["loan_id"], c["loan_id"]]
    assert sb.loan_status(a["loan_id"])["account_id"] == acc["account_id"]
    assert sb.guarantee_account(acc["account_id"])["caps_cents"] == \
        {"S1": 1000, "S2": 1000}


def test_open_account_rejects_loan_after_start_crossed(sb):
    ship_and_admit(sb, [("S1", "陶瓷")])
    a = reserve(sb, "A", 1, 4, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    sb.advance_business_day("D2", 2)  # 跨过开始日且未领 -> 失约
    assert sb.loan_status(a["loan_id"])["status"] == L_NOSHOW
    with pytest.raises(Conflict):
        sb.open_guarantee_account([a["loan_id"]], {"S1": 1000}, "GA-BAD")


def test_open_account_allows_start_day_itself(sb):
    ship_and_admit(sb, [("S1", "陶瓷")])
    a = reserve(sb, "A", 1, 4, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    sb.advance_business_day("D1", 1)  # 今天 == 开始日, 尚未跨过
    acc = sb.open_guarantee_account([a["loan_id"]], {"S1": 1000}, "GA-DAY")
    assert acc["account_id"]


def test_each_loan_can_join_only_one_account(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    with pytest.raises(Conflict):
        sb.open_guarantee_account([l1], {"S1": 1000}, "GA2")
    # 另一账户不能把已属于账户的单与新单混组
    ship_and_admit(sb, [("S6", "刺绣")], oid="O2")
    l4 = reserve(sb, "丁展", 2, 6, [{"booth_id": "W9", "categories": ["刺绣"]}], "L4")
    with pytest.raises(Conflict):
        sb.open_guarantee_account([l1, l4["loan_id"]], {"S1": 1000, "S6": 1000}, "GA3")
    # 原账户成员关系与上限固定不变
    view = sb.guarantee_account(acc["account_id"])
    assert set(view["loan_ids"]) == {l1, l2, l3}
    assert "S6" not in view["caps_cents"]


def test_open_account_validates_caps(sb):
    l1, _, _ = standard_tour(sb)
    with pytest.raises(Conflict):  # 空上限
        sb.open_guarantee_account([l1], {}, "GA-EMPTY")
    with pytest.raises(Conflict):  # 零 / 负数 / 非整数 / 布尔
        sb.open_guarantee_account([l1], {"S1": 0}, "GA-ZERO")
    with pytest.raises(Conflict):
        sb.open_guarantee_account([l1], {"S1": -5}, "GA-NEG")
    with pytest.raises(Conflict):
        sb.open_guarantee_account([l1], {"S1": 1.5}, "GA-FLOAT")
    with pytest.raises(Conflict):
        sb.open_guarantee_account([l1], {"S1": True}, "GA-BOOL")
    with pytest.raises(Conflict):  # 未知样品
        sb.open_guarantee_account([l1], {"NOPE": 100}, "GA-UNKNOWN-S")
    with pytest.raises(Conflict):  # 未知借展单
        sb.open_guarantee_account(["LOAN-9999"], {"S1": 100}, "GA-UNKNOWN-L")
    # 失败不占用请求号: 同一请求号随后可用于合法开户
    acc = sb.open_guarantee_account([l1], {"S1": 6000}, "GA-REUSE")
    assert acc["account_id"]


# ============================================================== 出资登记
def test_register_contribution_rules_and_fixed_scope(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    aid = acc["account_id"]
    c = sb.register_contribution(aid, "C1", "赞助甲", 5000, [l1, l2], "REG1")
    assert c["remaining_cents"] == 5000 and c["max_refundable_cents"] == 5000
    assert c["guarantees"] == [l1, l2]
    # 账户内出资编号唯一
    with pytest.raises(Conflict):
        sb.register_contribution(aid, "C1", "赞助乙", 100, [l3], "REG-DUP")
    # 金额必须正整数分
    with pytest.raises(Conflict):
        sb.register_contribution(aid, "C2", "赞助乙", 0, [l3], "REG-ZERO")
    with pytest.raises(Conflict):
        sb.register_contribution(aid, "C2", "赞助乙", 100.0, [l3], "REG-FLOAT")
    # 担保范围必须是本账户成员单且非空/不重复
    with pytest.raises(Conflict):
        sb.register_contribution(aid, "C2", "赞助乙", 100, ["LOAN-9999"], "REG-SCOPE-BAD")
    with pytest.raises(Conflict):
        sb.register_contribution(aid, "C2", "赞助乙", 100, [], "REG-SCOPE-EMPTY")
    with pytest.raises(Conflict):
        sb.register_contribution(aid, "C2", "赞助乙", 100, [l3, l3], "REG-SCOPE-DUP")
    # 同一出资编号可在另一个账户内使用 (唯一性仅限账户内)
    ship_and_admit(sb, [("S6", "刺绣")], oid="O2")
    l4 = reserve(sb, "丁展", 2, 6, [{"booth_id": "W9", "categories": ["刺绣"]}], "L4")
    acc2 = sb.open_guarantee_account([l4["loan_id"]], {"S6": 1000}, "GA2")
    c_other = sb.register_contribution(acc2["account_id"], "C1", "另一赞助", 1000,
                                        [l4["loan_id"]], "REG-OTHER-ACCOUNT")
    assert c_other["contrib_id"] == "C1"


def test_contribution_request_id_idempotency_and_content_change(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3, "GA")
    aid = acc["account_id"]
    args = (aid, "C1", "赞助甲", 1000, [l1])
    r1 = sb.register_contribution(*args, "REG-X")
    r2 = sb.register_contribution(*args, "REG-X")
    assert r1 == r2
    with pytest.raises(Conflict):
        sb.register_contribution(aid, "C1", "赞助甲", 1001, [l1], "REG-X")


# ============================================================== 领样担保门禁
def test_guaranteed_pickup_requires_registered_cap(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    aid = acc["account_id"]
    register_standard_contribs(sb, aid, l1, l2, l3)
    sb.advance_business_day("DAY1", 1)
    # 新到库的 S6 未在账户上限表中 -> 不能交出
    ship_and_admit(sb, [("S6", "陶瓷")], oid="O2")
    with pytest.raises(Conflict):
        sb.pickup_loan(l1, [{"booth_id": "W1", "sample_id": "S6"},
                            {"booth_id": "W2", "sample_id": "S3"}], "PICK-BAD-CAP")
    # 拒绝不留痕迹: 无回执, 样品在库, 单仍排上
    assert sb.loan_status(l1)["status"] == L_SCHEDULED
    assert sb.loan_desk.samples["S6"].location == S_IN
    assert sb.list_handover_receipts() == []


def test_pickup_refused_when_scope_cannot_cover_atomically(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    aid = acc["account_id"]
    # 只有 C1, 且只担保 L3 -> L1/L2 无任何出资可覆盖
    sb.register_contribution(aid, "C9", "唯一赞助", 99999, [l3], "C9")
    sb.advance_business_day("DAY1", 1)
    with pytest.raises(Conflict):
        sb.pickup_loan(l1, [{"booth_id": "W1", "sample_id": "S1"},
                            {"booth_id": "W2", "sample_id": "S3"}], "PICK-NO-SCOPE")
    assert sb.loan_status(l1)["status"] == L_SCHEDULED
    assert sb.list_handover_receipts() == []
    assert sb.loan_desk.samples["S1"].location == S_IN
    # L3 仍可由 C9 覆盖并正常领样
    p3 = sb.pickup_loan(l3, [{"booth_id": "W4", "sample_id": "S4"}], "PICK-L3")
    assert p3["receipt_id"]


def test_pickup_coverage_gate_considers_all_prior_out_pieces(sb):
    """先领 L2 (S2 上限4000, 仅 C2 担保 L1? 构造范围: C 只担保 L2 且金额刚好).
    再领 L1 时, 新件 + 已在外的 S2 必须同时被覆盖."""
    l1, l2, l3 = standard_tour(sb)
    acc = sb.open_guarantee_account([l1, l2], {"S1": 6000, "S2": 4000, "S3": 5000}, "GA")
    aid = acc["account_id"]
    # C1 担保 L1+L2, 金额 4000: 仅够 S2(4000); L1 的 S1+S3 共 11000 无其他款
    sb.register_contribution(aid, "C1", "小赞助", 4000, [l1, l2], "C1")
    sb.advance_business_day("DAY1", 1)
    p2 = sb.pickup_loan(l2, [{"booth_id": "W3", "sample_id": "S2"}], "PICK-L2")
    assert p2["guarantee_account_id"] == aid
    # 领 L1 必失败: 4000 已被 S2 占满且 L1 无其他出资
    with pytest.raises(Conflict):
        sb.pickup_loan(l1, [{"booth_id": "W1", "sample_id": "S1"},
                             {"booth_id": "W2", "sample_id": "S3"}], "PICK-L1-BAD")
    assert sb.loan_status(l1)["status"] == L_SCHEDULED
    assert sb.loan_desk.samples["S1"].location == S_IN
    # 追加一笔只担保 L1 的出资后即可交接
    sb.register_contribution(aid, "C2", "大赞助", 11000, [l1], "C2")
    p1 = sb.pickup_loan(l1, [{"booth_id": "W1", "sample_id": "S1"},
                             {"booth_id": "W2", "sample_id": "S3"}], "PICK-L1-OK")
    assert p1["guarantee_caps"] == {"S1": 6000, "S3": 5000}
    assert sb.loan_audit()["ok"]


def test_full_standard_tour_pickup_and_coverage_view(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    aid = acc["account_id"]
    register_standard_contribs(sb, aid, l1, l2, l3)
    p1, p2, p3 = pickup_all(sb, l1, l2, l3)
    view = sb.guarantee_account(aid)
    assert view["coverage"]["covered"] is True
    assert view["coverage"]["required_cents"] == 18000  # 6000+5000+4000+3000
    assert view["coverage"]["balance_cents"] == 21000
    # 每笔出资的单独最大可退符合范围瓶颈
    by_id = {c["contrib_id"]: c for c in view["contributions"]}
    assert by_id["C1"]["remaining_cents"] == 5000
    assert by_id["C1"]["max_refundable_cents"] == 1000   # 须留 4000 独保 S2
    assert by_id["C2"]["max_refundable_cents"] == 2000   # C1 只能再为 L1 出 1000
    assert by_id["C3"]["max_refundable_cents"] == 1000   # 须留 3000 独保 S4
    # 回执带账户与上限快照
    q = sb.receipt_guarantee_query(p1["receipt_id"])
    assert q["account_id"] == aid and len(q["out_guarantees"]) == 2
    assert {g["sample_id"] for g in q["out_guarantees"]} == {"S1", "S3"}
    assert sb.loan_audit()["ok"] and sb.report()["ok"]


# ============================================================== 退款
def test_same_amount_refund_from_two_contributions_differs(sb):
    """案例核心: 同额 1500 分从 C1(范围含独保的 L2) 退被拒; 从 C2(仅 L1 且有余) 退成功."""
    def fresh_branch():
        root = tempfile.mkdtemp()
        s = Sandbox(root)
        l1, l2, l3 = standard_tour(s)
        acc = open_standard_account(s, l1, l2, l3, "GA")
        aid = acc["account_id"]
        register_standard_contribs(s, aid, l1, l2, l3)
        pickup_all(s, l1, l2, l3)
        return s, aid

    sA, aidA = fresh_branch()
    expect_conflict(
        lambda: sA.refund_contribution(aidA, "C1", 1500, "REF-A"),
        fragment="largest safe refund for this contribution is 1000")
    # 拒绝后无退款记录、余额不变、请求号未被占用
    assert sA.list_contribution_refunds(aidA) == []
    c1 = sA.contribution_status(aidA, "C1")
    assert c1["remaining_cents"] == 5000 and c1["refunded_cents"] == 0
    # 失败不占请求号: 同一请求号可用于合法退款 (内容不同也允许, 因为首次未记录)
    ok = sA.refund_contribution(aidA, "C1", 1000, "REF-A")
    assert ok["amount_cents"] == 1000 and ok["remaining_cents"] == 4000
    assert sA.contribution_status(aidA, "C1")["refunded_cents"] == 1000

    sB, aidB = fresh_branch()
    r = sB.refund_contribution(aidB, "C2", 1500, "REF-B")
    assert r["payee"] == "南方赞助方" and r["refunded_total_cents"] == 1500
    assert r["remaining_cents"] == 10500
    # 退款后覆盖仍足: S2 由 C1 独保 4000, S4 由 C3 独保 3000, L1 由 C1+C2
    assert r["coverage"]["covered"] is True
    refunds = sB.list_contribution_refunds(aidB)
    assert len(refunds) == 1 and refunds[0]["payee"] == "南方赞助方"
    assert sB.loan_audit()["ok"]


def test_refund_cannot_exceed_remaining_and_idempotent(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    aid = acc["account_id"]
    register_standard_contribs(sb, aid, l1, l2, l3)
    sb.advance_business_day("D", 1)
    sb.pickup_loan(l3, [{"booth_id": "W4", "sample_id": "S4"}], "P3")
    # C3 金额 4000, S4 占用上限 3000 -> 最多退 1000; 直接退 4000 超过剩余?
    # remaining=4000, 金额不超 remaining 但覆盖门禁拒绝 (安全额 1000)
    with pytest.raises(Conflict):
        sb.refund_contribution(aid, "C3", 4000, "R-BIG")
    # 超过剩余 (先退 1000 后再退 3001)
    sb.refund_contribution(aid, "C3", 1000, "R-OK")
    with pytest.raises(Conflict):
        sb.refund_contribution(aid, "C3", 3001, "R-OVER")
    # 幂等重送
    again = sb.refund_contribution(aid, "C3", 1000, "R-OK")
    assert again["refund_id"] == "RFND-0001"
    assert sb.contribution_status(aid, "C3")["refunded_cents"] == 1000
    # 同号改内容拒绝
    with pytest.raises(Conflict):
        sb.refund_contribution(aid, "C3", 999, "R-OK")
    # 收款方查询
    refs = sb.list_contribution_refunds()
    assert refs[0]["contrib_id"] == "C3" and refs[0]["payee"] == "绣艺基金"


def test_refund_without_any_out_samples_can_return_all(sb):
    l1, _, _ = standard_tour(sb)
    acc = sb.open_guarantee_account([l1], {"S1": 6000, "S3": 5000}, "GA")
    aid = acc["account_id"]
    sb.register_contribution(aid, "C1", "赞助甲", 7777, [l1], "REG")
    # 未领样 -> 不占款; 可全额退回
    r = sb.refund_contribution(aid, "C1", 7777, "REF-ALL")
    assert r["remaining_cents"] == 0 and r["max_refundable_cents"] == 0
    assert sb.contribution_status(aid, "C1")["refunded_cents"] == 7777


# ============================================================== 归还赔付与扣款优先级
def test_return_compensation_caps_and_validation(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    aid = acc["account_id"]
    register_standard_contribs(sb, aid, l1, l2, l3)
    p1, _, _ = pickup_all(sb, l1, l2, l3)
    with pytest.raises(Conflict):  # 赔付超过上限
        sb.return_loan_samples(l1, ["S1"], "RET-BAD-CAP",
                                compensations={"S1": 6001})
    with pytest.raises(Conflict):  # 负赔付
        sb.return_loan_samples(l1, ["S1"], "RET-BAD-NEG",
                                compensations={"S1": -1})
    with pytest.raises(Conflict):  # 非整数
        sb.return_loan_samples(l1, ["S1"], "RET-BAD-FLOAT",
                                compensations={"S1": 10.5})
    # 拒绝后 S1 仍在外, 无归还记录
    assert sb.loan_desk.receipts[p1["receipt_id"]].returned["S1"] is False
    assert sb.unreturned_samples() and any(
        u["sample_id"] == "S1" for u in sb.unreturned_samples())


def test_return_priority_lex_sample_then_contrib_seq_max_safe_split(sb):
    """单件 S1 赔付 6000; C1(seq1, 范围 L1+L2) 余额10000 且独保 L2 的 S2 上限8000,
    故 C1 最多扣 2000; 余下 4000 由 seq2 的 C2(仅 L1) 承担 —— 严格的最大安全值."""
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷")])
    l1 = reserve(sb, "甲展", 1, 5, [{"booth_id": "W1", "categories": ["陶瓷"]}], "L1")
    l2 = reserve(sb, "乙展", 1, 5, [{"booth_id": "W2", "categories": ["陶瓷"]}], "L2")
    acc = sb.open_guarantee_account([l1["loan_id"], l2["loan_id"]],
                                     {"S1": 6000, "S2": 8000}, "GA")
    aid = acc["account_id"]
    sb.register_contribution(aid, "C1", "优先赞助", 10000,
                             [l1["loan_id"], l2["loan_id"]], "C1")
    sb.register_contribution(aid, "C2", "次位赞助", 10000, [l1["loan_id"]], "C2")
    sb.advance_business_day("D1", 1)
    sb.pickup_loan(l1["loan_id"], [{"booth_id": "W1", "sample_id": "S1"}], "P1")
    sb.pickup_loan(l2["loan_id"], [{"booth_id": "W2", "sample_id": "S2"}], "P2")
    ret = sb.return_loan_samples(l1["loan_id"], ["S1"], "RET1",
                                 compensations={"S1": 6000})
    assert [(d["contrib_id"], d["amount_cents"]) for d in ret["deductions"]] == \
        [("C1", 2000), ("C2", 4000)]
    assert ret["compensations"] == {"S1": 6000}
    c1 = sb.contribution_status(aid, "C1")
    c2 = sb.contribution_status(aid, "C2")
    assert c1["deducted_cents"] == 2000 and c1["remaining_cents"] == 8000
    assert c2["deducted_cents"] == 4000 and c2["remaining_cents"] == 6000
    # C1 剩下的 8000 正好覆盖独保的 S2(上限8000), 单独最大可退为 0
    assert c1["max_refundable_cents"] == 0
    assert ret["coverage"]["covered"] is True
    assert ret["coverage"]["required_cents"] == 8000
    q = sb.receipt_guarantee_query(ret["receipt_id"])
    assert q["deducted_total_cents"] == 6000
    assert [(s["contrib_id"], s["amount_cents"]) for s in q["deduction_sources"]] == \
        [("C1", 2000), ("C2", 4000)]
    assert sb.loan_audit()["ok"]


def test_multi_sample_return_order_and_safety_redirect(sb):
    """L1 同批归还 S1(赔1000, 字典序先) 与 S3(赔4000);
    C1(seq1, 范围 L1+L2) 金额5000 且须留 4000 独保 S2 ->
    S1 的 1000 由 C1 承担(恰好用尽其安全余量), S3 的 4000 改由 C2(seq2, 仅L1) 承担."""
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    aid = acc["account_id"]
    # 用本测试专属金额重建出资: C1=5000 范围 L1+L2; C2=12000 仅 L1; C3=4000 仅 L3
    sb.register_contribution(aid, "C1", "北方赞助方", 5000, [l1, l2], "C1")
    sb.register_contribution(aid, "C2", "南方赞助方", 12000, [l1], "C2")
    sb.register_contribution(aid, "C3", "绣艺基金", 4000, [l3], "C3")
    p1, p2, p3 = pickup_all(sb, l1, l2, l3)
    ret = sb.return_loan_samples(l1, ["S3", "S1"], "RET-BATCH",
                                  compensations={"S1": 1000, "S3": 4000})
    # 扣款按样品字典序 S1 先于 S3; 每件内按出资 seq
    assert [(d["sample_id"], d["contrib_id"], d["amount_cents"])
            for d in ret["deductions"]] == [
        ("S1", "C1", 1000), ("S3", "C2", 4000)]
    c1 = sb.contribution_status(aid, "C1")
    assert c1["deducted_cents"] == 1000 and c1["remaining_cents"] == 4000
    assert c1["max_refundable_cents"] == 0  # 4000 全留给 S2
    c2 = sb.contribution_status(aid, "C2")
    assert c2["deducted_cents"] == 4000 and c2["remaining_cents"] == 8000
    # 其余在外件 S2(4000,C1) 与 S4(3000,C3) 仍足额
    cov = ret["coverage"]
    assert cov["covered"] and cov["required_cents"] == 7000
    assert {o["sample_id"] for o in cov["obligations"]} == {"S2", "S4"}
    assert sb.loan_audit()["ok"]


def test_intact_return_zero_compensation_deducts_nothing(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    aid = acc["account_id"]
    register_standard_contribs(sb, aid, l1, l2, l3)
    p1, _, _ = pickup_all(sb, l1, l2, l3)
    ret = sb.return_loan_samples(l1, ["S1"], "RET-INTACT",
                                  compensations={"S1": 0})
    assert ret["deductions"] == []
    c1 = sb.contribution_status(aid, "C1")
    assert c1["deducted_cents"] == 0
    # S1 释放后, L1 仅剩 S3; 担保视图相应更新
    q = sb.receipt_guarantee_query(p1["receipt_id"])
    s1 = next(i for i in q["items"] if i["sample_id"] == "S1")
    assert s1["state"] == "returned" and s1["final_compensation_cents"] == 0
    assert sb.loan_desk.samples["S1"].location == S_IN
    assert sb.loan_audit()["ok"]


def test_piecewise_guaranteed_returns_aggregate_sources_on_receipt(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    aid = acc["account_id"]
    register_standard_contribs(sb, aid, l1, l2, l3)
    p1, _, _ = pickup_all(sb, l1, l2, l3)
    sb.return_loan_samples(l1, ["S1"], "R1", compensations={"S1": 1000})
    sb.return_loan_samples(l1, ["S3"], "R2", compensations={"S3": 4000})
    assert sb.loan_status(l1)["status"] == L_RETURNED
    q = sb.receipt_guarantee_query(p1["receipt_id"])
    assert q["deducted_total_cents"] == 5000
    by_sid = {i["sample_id"]: i for i in q["items"]}
    assert [(s["contrib_id"], s["amount_cents"])
            for s in by_sid["S1"]["deduction_sources"]] == [("C1", 1000)]
    # 分两次归还: 第一次后 C1 仅剩 4000 且须独保 S2, 第二次 S3 的 4000
    # 在 (S3,C1) 槽位的最大安全扣款为 0 -> 全部由 C2 承担.
    assert [(s["contrib_id"], s["amount_cents"])
            for s in by_sid["S3"]["deduction_sources"]] == [("C2", 4000)]
    # 重复归还拒绝
    with pytest.raises(Conflict):
        sb.return_loan_samples(l1, ["S1"], "R-DUP", compensations={"S1": 0})
    assert sb.loan_audit()["ok"]


def test_returned_guaranteed_piece_relends_under_new_receipt_separately(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    aid = acc["account_id"]
    register_standard_contribs(sb, aid, l1, l2, l3)
    p1, _, _ = pickup_all(sb, l1, l2, l3)
    # L1 全部完好归还
    sb.return_loan_samples(l1, ["S1", "S3"], "R-ALL",
                           compensations={"S1": 0, "S3": 0})
    assert sb.loan_status(l1)["status"] == L_RETURNED
    # 同一实物 S1 当天被一笔新的、未纳入担保账户的预约借走 -> 按普通流程单独计算
    l4 = reserve(sb, "丁展", 0, 2, [{"booth_id": "W9", "categories": ["陶瓷"]}], "L4")
    assert l4["status"] == L_SCHEDULED and l4["assignment"]["W9"] == "S1"
    p4 = sb.pickup_loan(l4["loan_id"], [{"booth_id": "W9", "sample_id": "S1"}], "P-L4")
    assert p4.get("guarantee_account_id") is None
    q_old = sb.receipt_guarantee_query(p1["receipt_id"])
    assert all(i["state"] == "returned" for i in q_old["items"])
    # 新回执是普通回执, 与原担保账户款项无关
    sb.return_loan_samples(l4["loan_id"], ["S1"], "R-L4")
    assert sb.loan_audit()["ok"] and sb.report()["ok"]


# ============================================================== 幂等 / 重启 / 并发
def test_deposit_writes_survive_restart_and_replay(sb):
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3, "GA")
    aid = acc["account_id"]
    register_standard_contribs(sb, aid, l1, l2, l3, "REG")
    p1, p2, p3 = pickup_all(sb, l1, l2, l3)
    # 先归还 L1 两件: 标准范围下 S1 的 1000 由 C1 承担, S3 的 4000 由 C2 承担
    ret = sb.return_loan_samples(l1, ["S1", "S3"], "RET-L1",
                                 compensations={"S1": 1000, "S3": 4000})
    assert [(d["contrib_id"], d["amount_cents"]) for d in ret["deductions"]] == \
        [("C1", 1000), ("C2", 4000)]
    # 再从 C3 (独保 S4 上限3000, 余额4000) 退 1000
    ref = sb.refund_contribution(aid, "C3", 1000, "REF-C3")
    assert ref["refund_id"] == "RFND-0001"
    root = sb.loan_desk.disk.root.rsplit("/", 1)[0]
    snap = sb.snapshot().to_dict()
    sb2 = Sandbox.from_snapshot(root, snap)
    view = sb2.guarantee_account(aid)
    by_id = {c["contrib_id"]: c for c in view["contributions"]}
    assert by_id["C1"]["refunded_cents"] == 0
    assert by_id["C1"]["deducted_cents"] == 1000
    assert by_id["C1"]["remaining_cents"] == 4000
    assert by_id["C2"]["deducted_cents"] == 4000
    assert by_id["C2"]["remaining_cents"] == 8000
    assert by_id["C3"]["refunded_cents"] == 1000
    assert by_id["C3"]["remaining_cents"] == 3000
    # 请求号记录保留: 重放退款返回原结果 (不重复扣款/退款)
    again = sb2.refund_contribution(aid, "C3", 1000, "REF-C3")
    assert again["refund_id"] == "RFND-0001"
    assert sb2.contribution_status(aid, "C3")["refunded_cents"] == 1000
    # 重放归还(含赔付内容)返回同一结果
    again_ret = sb2.return_loan_samples(l1, ["S1", "S3"], "RET-L1",
                                        compensations={"S1": 1000, "S3": 4000})
    assert again_ret["return_id"] == ret["return_id"]
    # 同号改内容拒绝
    with pytest.raises(Conflict):
        sb2.refund_contribution(aid, "C3", 999, "REF-C3")
    q = sb2.receipt_guarantee_query(p1["receipt_id"])
    assert q["deducted_total_cents"] == 5000
    assert [(s["sample_id"], s["contrib_id"], s["amount_cents"])
            for s in q["deduction_sources"]] == [
        ("S1", "C1", 1000), ("S3", "C2", 4000)]
    assert sb2.loan_audit()["ok"] and sb2.report()["ok"]


def test_concurrent_refunds_linearize_under_guard(sb):
    """10 笔各退 100 分 C3 (独保 S4 上限3000, 余额4000 -> 安全退款总额1000),
    并发办理等价于某个逐笔顺序: 恰好 10 笔成功, 第 11 笔拒绝, 款项与实物一致."""
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3)
    aid = acc["account_id"]
    register_standard_contribs(sb, aid, l1, l2, l3)
    pickup_all(sb, l1, l2, l3)
    errors = []

    def refund(i):
        try:
            sb.refund_contribution(aid, "C3", 100, f"REF-C3-{i}")
        except Conflict as exc:
            errors.append(str(exc))

    threads = [threading.Thread(target=refund, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    c3 = sb.contribution_status(aid, "C3")
    assert c3["refunded_cents"] == 1000
    assert c3["remaining_cents"] == 3000
    assert len(sb.list_contribution_refunds(aid)) == 10
    # 安全额度已用尽: 再退 1 分也被拒
    with pytest.raises(Conflict):
        sb.refund_contribution(aid, "C3", 1, "REF-C3-EXTRA")
    assert sb.loan_audit()["ok"]


def test_concurrent_contribution_registration_has_unique_order(sb):
    l1, _, _ = standard_tour(sb)
    acc = sb.open_guarantee_account([l1], {"S1": 6000}, "GA")
    aid = acc["account_id"]
    errors = []

    def reg(i):
        try:
            sb.register_contribution(aid, f"CC{i:02d}", f"赞助{i}", 1000 + i,
                                     [l1], f"REG-CC-{i}")
        except Conflict as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reg, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    view = sb.guarantee_account(aid)
    assert len(view["contributions"]) == 12
    seqs = sorted(c["seq"] for c in view["contributions"])
    assert seqs == list(range(1, 13))
    assert sb.loan_audit()["ok"]


MP_WORKER = r"""
import sys, json
sys.path.insert(0, "__REPO_ROOT__")
from craftsim import Sandbox, Conflict
root, aid, pid, n = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
sb = Sandbox(root)
ok = rej = 0
for i in range(n):
    try:
        sb.refund_contribution(aid, "C3", 100, "MP-" + pid + "-" + str(i))
        ok += 1
    except Conflict:
        rej += 1
print("MPRESULT " + json.dumps({"pid": pid, "ok": ok, "rej": rej}))
""".replace("__REPO_ROOT__", REPO_ROOT)


def test_cross_process_refunds_linearize_on_shared_disk():
    """多个独立进程并发对同一磁盘退款: flock + 锁内重读使办理等价于逐笔顺序.

    C3 余额 4000 且独保 S4 上限 3000 -> 全系统安全退款总额恰为 1000 分,
    即 24 笔 100 分请求中恰好 10 笔成功、14 笔被拒; 重启/新进程读到的
    款项与退款记录完全一致且审计通过.
    """
    root = tempfile.mkdtemp(prefix="craft_mp_deposit_")
    sb = Sandbox(root)
    l1, l2, l3 = standard_tour(sb)
    acc = open_standard_account(sb, l1, l2, l3, "GA-MP")
    aid = acc["account_id"]
    register_standard_contribs(sb, aid, l1, l2, l3, "REG-MP")
    pickup_all(sb, l1, l2, l3)

    nproc, per = 6, 4
    procs = [subprocess.Popen(
        [sys.executable, "-c", MP_WORKER, root, aid, str(p), str(per)],
        stdout=subprocess.PIPE, text=True) for p in range(nproc)]
    total_ok = total_rej = 0
    for p in procs:
        out, err = p.communicate(timeout=180)
        assert p.returncode == 0, err
        lines = [ln for ln in out.splitlines() if ln.startswith("MPRESULT")]
        assert lines, out
        r = json.loads(lines[-1][len("MPRESULT "):])
        total_ok += r["ok"]
        total_rej += r["rej"]
    assert (total_ok, total_rej) == (10, nproc * per - 10)

    # 一个全新进程/实例从同一磁盘恢复, 看到的就是线性化后的终态
    reader = Sandbox(root).loan_desk
    c3 = reader.contribution_status(aid, "C3")
    assert c3["refunded_cents"] == 1000 and c3["remaining_cents"] == 3000
    assert len(reader.list_refunds(aid)) == 10
    audit = reader.audit()
    assert audit["ok"] and audit["findings"] == []


# ============================================================== 纯算法对照
def test_planner_matches_exhaustive_lex_max_on_small_instances():
    """对小规模随机实例, 优先级贪心必须等于穷举所有扣款向量得到的字典序最大可行解."""
    import random
    from craftsim.loan import _joint_feasible

    def brute_lex_max(rows, items, other):
        cids = [r["cid"] for r in sorted(rows, key=lambda r: r["seq"])]
        cmap = {r["cid"]: r for r in rows}
        jof = {c: i for i, c in enumerate(cids)}

        def scope(loan):
            return {jof[r["cid"]] for r in rows if loan in r["scopes"]}

        slots = []
        for k, it in enumerate(items):
            for r in sorted((r for r in rows if it["loan"] in r["scopes"]),
                            key=lambda r: r["seq"]):
                slots.append((k, r["cid"]))
        dom_max = [min(items[k]["p"], cmap[cid]["R"]) for k, cid in slots]
        best = None

        def rec(i, vec, row, col):
            nonlocal best
            if i == len(slots):
                if any(col[k] != items[k]["p"] for k in range(len(items))):
                    return
                bal = {c: cmap[c]["R"] - row[c] for c in cids}
                if any(b < 0 for b in bal.values()):
                    return
                if not _joint_feasible(cids=cids, balances=bal, comp_demands=[],
                                       comp_edges=[], obligations=other, scope=scope):
                    return
                t = tuple(vec)
                if best is None or t > best:
                    best = t
                return
            k, cid = slots[i]
            add_max = sum(dom_max[j] for j in range(i, len(slots)) if slots[j][0] == k)
            if col[k] > items[k]["p"] or col[k] + add_max < items[k]["p"]:
                return
            for x in range(dom_max[i], -1, -1):
                if row[cid] + x > cmap[cid]["R"] or col[k] + x > items[k]["p"]:
                    continue
                vec.append(x)
                row[cid] += x
                col[k] += x
                rec(i + 1, vec, row, col)
                col[k] -= x
                row[cid] -= x
                vec.pop()

        rec(0, [], {c: 0 for c in cids}, [0] * len(items))
        return best

    rng = random.Random(20261203)
    matched = 0
    for _ in range(300):
        n_c = rng.randint(1, 3)
        loans = [f"L{l}" for l in range(rng.randint(1, 3))]
        rows = []
        for j in range(n_c):
            rows.append({"cid": f"C{j}", "seq": j + 1,
                         "scopes": set(rng.sample(loans, rng.randint(1, len(loans)))),
                         "R": rng.randint(0, 6)})
        items = []
        for k in range(rng.randint(1, 3)):
            cap = rng.randint(1, 5)
            items.append({"sid": f"S{k}", "loan": rng.choice(loans),
                           "p": rng.randint(0, cap)})
        items.sort(key=lambda it: it["sid"])
        other = [(rng.choice(loans), rng.randint(1, 5))
                 for _ in range(rng.randint(0, 3))]
        plan = plan_return_deductions(rows, items, other)
        best = brute_lex_max(rows, items, other)
        if best is None:
            assert plan is None
            continue
        assert plan is not None
        gvec = tuple(s["amount"] for s in plan["slots"])
        assert gvec == best, (rows, items, other, best, gvec)
        matched += 1
    assert matched > 40
