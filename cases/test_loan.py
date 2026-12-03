"""借展周转管理 (loan circulation) 的行为测试.

运行: python3 cases/run.py cases/test_loan.py
"""

import os
import sys
import tempfile
import threading
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from craftsim.case import Sandbox, Conflict
from craftsim.loan import (
    L_WAITLIST, L_SCHEDULED, L_PICKED_UP, L_CANCELLED, L_NOSHOW, L_RETURNED,
    S_IN, S_OUT,
)


@pytest.fixture()
def sb():
    return Sandbox(tempfile.mkdtemp())


def day(sb, offset):
    return (date.fromisoformat(sb.loan_desk.today) + timedelta(days=offset)).isoformat()


def ship_box(sb, oid, bags, grams=100):
    sb.create_order(oid, [(bid, grams) for bid in bags])
    for bid in bags:
        sb.weigh(oid, bid, "A", grams)
    box = sb.build_box(oid, 1)
    dr = sb.submit_dispatch(oid, box.box_id)
    assert dr.proof is True
    return box


def admit(sb, box, specs, req="ARR"):
    """specs: list of (bag_id, sample_id, category)."""
    assignments = [{"bag_id": b, "sample_id": s, "category": c}
                   for b, s, c in specs]
    return sb.register_arrival(box.box_id, assignments, req)


def make_warehouse(sb, categories):
    """categories: list of categories; creates one box/sample per entry."""
    bags = [f"b{i}" for i in range(1, len(categories) + 1)]
    box = ship_box(sb, "O1", bags)
    specs = [(bags[i], f"S{i + 1}", categories[i]) for i in range(len(categories))]
    admit(sb, box, specs)
    return box


def reserve(sb, borrower, start_off, end_off, booths, req):
    return sb.submit_loan(borrower, day(sb, start_off), day(sb, end_off),
                          booths, req)


# ============================================================== 到库登记
def test_only_confirmed_first_box_may_be_registered(sb):
    sb.create_order("O1", [("b1", 100)])
    sb.weigh("O1", "b1", "A", 100)
    box = sb.build_box("O1", 1)
    # not dispatched yet -> refused
    with pytest.raises(Conflict):
        admit(sb, box, [("b1", "S1", "陶瓷")])
    sb.submit_dispatch("O1", box.box_id)
    out = admit(sb, box, [("b1", "S1", "陶瓷")])
    assert out["loanable"] is True and out["registered"] == 1


def test_lost_reply_box_cannot_register_until_proven_shipped(sb):
    sb.create_order("O1", [("b1", 100)])
    sb.weigh("O1", "b1", "A", 100)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id, mode="lose")  # outcome unknown
    with pytest.raises(Conflict):
        admit(sb, box, [("b1", "S1", "陶瓷")])
    sb.sync_receipt_status(box.box_id)  # endpoint disk proves consumption
    out = admit(sb, box, [("b1", "S1", "陶瓷")])
    assert out["loanable"] is True


def test_whole_box_registration_and_unique_sample_ids(sb):
    box = ship_box(sb, "O1", ["b1", "b2", "b3"])
    # missing a bag -> whole registration refused
    with pytest.raises(Conflict):
        admit(sb, box, [("b1", "S1", "陶瓷"), ("b2", "S2", "陶瓷")])
    # duplicate sample id -> refused
    with pytest.raises(Conflict):
        admit(sb, box, [("b1", "S1", "陶瓷"), ("b2", "S1", "陶瓷"),
                        ("b3", "S3", "陶瓷")])
    admit(sb, box, [("b1", "S1", "陶瓷"), ("b2", "S2", "刺绣"),
                    ("b3", "S3", "陶瓷")])
    # a bag can only be admitted once
    with pytest.raises(Conflict):
        admit(sb, box, [("b1", "S9", "陶瓷"), ("b2", "S8", "陶瓷"),
                        ("b3", "S7", "陶瓷")])
    assert {s["sample_id"] for s in sb.list_warehouse_samples()} == {"S1", "S2", "S3"}


# ============================================================== 排期规则
def test_scheduled_when_booths_fill_waitlist_otherwise(sb):
    make_warehouse(sb, ["陶瓷", "陶瓷"])  # S1, S2
    a = reserve(sb, "A", 1, 4, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    assert a["status"] == L_SCHEDULED
    b = reserve(sb, "B", 2, 5, [{"booth_id": "W2", "categories": ["陶瓷"]}], "LB")
    assert b["status"] == L_SCHEDULED  # second piece still free
    c = reserve(sb, "C", 2, 3, [{"booth_id": "W3", "categories": ["陶瓷"]}], "LC")
    assert c["status"] == L_WAITLIST  # both pieces occupied in the overlap


def test_registration_order_priority_is_strict(sb):
    make_warehouse(sb, ["陶瓷", "陶瓷"])
    a = reserve(sb, "A", 1, 6, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    b = reserve(sb, "B", 1, 6, [{"booth_id": "W2", "categories": ["陶瓷"]}], "LB")
    c = reserve(sb, "C", 2, 3, [{"booth_id": "W3", "categories": ["陶瓷"]}], "LC")
    assert a["status"] == L_SCHEDULED and b["status"] == L_SCHEDULED
    assert c["status"] == L_WAITLIST
    # cancelling the earliest frees a piece; C (only waiter) gets scheduled
    sb.cancel_loan(a["loan_id"], "CA")
    assert sb.loan_status(a["loan_id"])["status"] == L_CANCELLED
    assert sb.loan_status(c["loan_id"])["status"] == L_SCHEDULED


def test_one_piece_cannot_cover_overlapping_occupations_but_touching_intervals_ok(sb):
    make_warehouse(sb, ["陶瓷"])  # only S1
    a = reserve(sb, "A", 1, 3, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    # overlapping -> waitlist
    b = reserve(sb, "B", 2, 4, [{"booth_id": "W2", "categories": ["陶瓷"]}], "LB")
    assert b["status"] == L_WAITLIST
    # touching boundary [.,3) vs [3,.) -> same piece, no overlap -> scheduled
    c = reserve(sb, "C", 3, 5, [{"booth_id": "W3", "categories": ["陶瓷"]}], "LC")
    assert c["status"] == L_SCHEDULED


def test_category_mismatch_goes_waitlist(sb):
    make_warehouse(sb, ["陶瓷"])
    loan = reserve(sb, "A", 1, 3,
                   [{"booth_id": "W1", "categories": ["刺绣"]}], "LA")
    assert loan["status"] == L_WAITLIST


def test_multi_booth_needs_simultaneous_assignment(sb):
    make_warehouse(sb, ["陶瓷", "刺绣"])
    loan = reserve(sb, "A", 1, 3,
                   [{"booth_id": "W1", "categories": ["陶瓷"]},
                    {"booth_id": "W2", "categories": ["刺绣"]}], "LA")
    assert loan["status"] == L_SCHEDULED
    assert set(loan["assignment"].values()) == {"S1", "S2"}


# ============================================================== 领样交接
def test_pickup_only_on_start_day_and_whole_order(sb):
    make_warehouse(sb, ["陶瓷", "刺绣"])
    loan = reserve(sb, "A", 2, 4,
                   [{"booth_id": "W1", "categories": ["陶瓷"]},
                    {"booth_id": "W2", "categories": ["刺绣"]}], "LA")
    # too early
    with pytest.raises(Conflict):
        sb.pickup_loan(loan["loan_id"],
                       [{"booth_id": "W1", "sample_id": "S1"},
                        {"booth_id": "W2", "sample_id": "S2"}], "P0")
    sb.advance_business_day("D2", 2)  # today == start day
    # partial handover refused
    with pytest.raises(Conflict):
        sb.pickup_loan(loan["loan_id"],
                       [{"booth_id": "W1", "sample_id": "S1"}], "P1")
    # category mismatch refused
    with pytest.raises(Conflict):
        sb.pickup_loan(loan["loan_id"],
                       [{"booth_id": "W1", "sample_id": "S2"},
                        {"booth_id": "W2", "sample_id": "S1"}], "P2")
    rc = sb.pickup_loan(loan["loan_id"],
                        [{"booth_id": "W1", "sample_id": "S1"},
                         {"booth_id": "W2", "sample_id": "S2"}], "POK")
    assert rc["receipt_id"].startswith("RCP")
    assert sb.loan_status(loan["loan_id"])["status"] == L_PICKED_UP
    assert sb.loan_desk.samples["S1"].location == S_OUT
    # receipt keeps actual samples and outbound day
    receipts = sb.list_handover_receipts()
    assert receipts[0]["handed"] == {"W1": "S1", "W2": "S2"}
    assert receipts[0]["outbound_day"] == day(sb, 0)


def test_actual_pickup_replans_other_uncollected_reservation(sb):
    """演示实际领样如何影响另一笔预约: 未领单换样继续排上."""
    make_warehouse(sb, ["陶瓷", "陶瓷"])
    a = reserve(sb, "A", 1, 4, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    b = reserve(sb, "B", 2, 5, [{"booth_id": "W2", "categories": ["陶瓷"]}], "LB")
    planned_for_b = b["assignment"]["W2"]
    other = next(s for s in ("S1", "S2") if s != planned_for_b)
    sb.advance_business_day("D1", 1)
    # A physically takes the piece B had planned; B must swap to the other one
    rc = sb.pickup_loan(a["loan_id"],
                        [{"booth_id": "W1", "sample_id": planned_for_b}], "PA")
    assert rc["handed"]["W1"] == planned_for_b
    b_view = sb.loan_status(b["loan_id"])
    assert b_view["status"] == L_SCHEDULED
    assert b_view["assignment"]["W2"] == other


def test_handover_refused_when_another_scheduled_reservation_breaks_no_partial(sb):
    """交出后此前已排上的预约无法满足 -> 整单拒绝, 无部分交接.

    构造: 只有一件刺绣 S2; B 的展位只收刺绣, 因此 A 一旦把 S2 拿走,
    B 没有任何可替代样品, 交接必须整单拒绝.
    """
    make_warehouse(sb, ["陶瓷", "刺绣"])  # S1 陶瓷, S2 刺绣
    a = reserve(sb, "A", 1, 4,
                [{"booth_id": "W1", "categories": ["陶瓷", "刺绣"]}], "LA")
    b = reserve(sb, "B", 2, 5,
                [{"booth_id": "W2", "categories": ["刺绣"]}], "LB")
    assert sb.loan_status(a["loan_id"])["status"] == L_SCHEDULED
    assert sb.loan_status(b["loan_id"])["status"] == L_SCHEDULED
    sb.advance_business_day("D1", 1)
    # A hands over S2, the only 刺绣 piece B can use -> B becomes unsatisfiable
    with pytest.raises(Conflict):
        sb.pickup_loan(a["loan_id"],
                       [{"booth_id": "W1", "sample_id": "S2"}], "PBAD")
    # nothing moved: S2 still in warehouse, A still scheduled, no receipt written
    assert sb.loan_desk.samples["S2"].location == S_IN
    assert sb.loan_status(a["loan_id"])["status"] == L_SCHEDULED
    assert sb.list_handover_receipts() == []
    # the correct handover (S1, matching A's booth and leaving B intact) works
    rc = sb.pickup_loan(a["loan_id"],
                        [{"booth_id": "W1", "sample_id": "S1"}], "POK")
    assert rc["handed"] == {"W1": "S1"}
    assert sb.loan_status(b["loan_id"])["status"] == L_SCHEDULED


def test_receipt_is_immutable_against_replanning(sb):
    make_warehouse(sb, ["陶瓷"])
    a = reserve(sb, "A", 1, 3, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    sb.advance_business_day("D1", 1)
    rc = sb.pickup_loan(a["loan_id"],
                        [{"booth_id": "W1", "sample_id": "S1"}], "PA")
    # later reservation activity must not rewrite the receipt
    reserve(sb, "B", 3, 5, [{"booth_id": "W2", "categories": ["陶瓷"]}], "LB")
    receipt = sb.list_handover_receipts()[0]
    assert receipt["receipt_id"] == rc["receipt_id"]
    assert receipt["handed"] == {"W1": "S1"}
    assert sb.loan_status(a["loan_id"])["assignment"] == {"W1": "S1"}


# ============================================================== 失约 / 逾期 / 归还
def test_no_show_after_start_day_passes(sb):
    make_warehouse(sb, ["陶瓷"])
    a = reserve(sb, "A", 1, 3, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    assert a["status"] == L_SCHEDULED
    out = sb.advance_business_day("D2", 2)  # skip start day without collection
    assert a["loan_id"] in out["new_no_show"]
    assert sb.loan_status(a["loan_id"])["status"] == L_NOSHOW
    # its piece is free again for a new reservation
    b = reserve(sb, "B", 2, 4, [{"booth_id": "W2", "categories": ["陶瓷"]}], "LB")
    assert b["status"] == L_SCHEDULED


def test_overdue_piece_removed_from_planning_until_returned(sb):
    make_warehouse(sb, ["陶瓷"])
    a = reserve(sb, "A", 1, 3, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    sb.advance_business_day("D1", 1)
    sb.pickup_loan(a["loan_id"], [{"booth_id": "W1", "sample_id": "S1"}], "PA")
    # promise return at day 3; advance past it without returning
    out = sb.advance_business_day("D3", 2)
    assert out["overdue_now"] == ["S1"]
    # still displayed on the original receipt / unreturned list
    unreturned = sb.unreturned_samples()
    assert unreturned[0]["sample_id"] == "S1" and unreturned[0]["overdue"] is True
    # future planning cannot use it even after the promised day
    c = reserve(sb, "C", 3, 6, [{"booth_id": "W9", "categories": ["陶瓷"]}], "LC")
    assert c["status"] == L_WAITLIST
    # physical return puts it back; the waitlisted order is scheduled at once
    ret = sb.return_loan_samples(a["loan_id"], ["S1"], "R1")
    assert ret["loan_status"] == L_RETURNED
    assert sb.loan_status(c["loan_id"])["status"] == L_SCHEDULED


def test_piecewise_return_and_same_day_relend(sb):
    make_warehouse(sb, ["陶瓷", "刺绣"])
    a = reserve(sb, "A", 1, 5,
                [{"booth_id": "W1", "categories": ["陶瓷"]},
                 {"booth_id": "W2", "categories": ["刺绣"]}], "LA")
    sb.advance_business_day("D1", 1)
    sb.pickup_loan(a["loan_id"],
                   [{"booth_id": "W1", "sample_id": "S1"},
                    {"booth_id": "W2", "sample_id": "S2"}], "PA")
    # return one piece only
    ret = sb.return_loan_samples(a["loan_id"], ["S1"], "R1")
    assert ret["still_unreturned"] == ["S2"]
    assert sb.loan_status(a["loan_id"])["status"] == L_PICKED_UP
    assert sb.loan_desk.samples["S1"].location == S_IN
    # the returned piece can be lent again the SAME day
    b = reserve(sb, "B", 1, 3, [{"booth_id": "W3", "categories": ["陶瓷"]}], "LB")
    assert b["status"] == L_SCHEDULED and b["assignment"]["W3"] == "S1"
    # returning the same piece twice is rejected
    with pytest.raises(Conflict):
        sb.return_loan_samples(a["loan_id"], ["S1"], "R2")
    # finish the loan
    ret2 = sb.return_loan_samples(a["loan_id"], ["S2"], "R3")
    assert ret2["loan_status"] == L_RETURNED
    assert sb.list_handover_receipts(include_returned=False) == []


def test_cancel_only_for_uncollected_reservation(sb):
    make_warehouse(sb, ["陶瓷"])
    a = reserve(sb, "A", 1, 3, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    sb.cancel_loan(a["loan_id"], "C1")
    with pytest.raises(Conflict):
        sb.cancel_loan(a["loan_id"], "C2")  # already cancelled
    b = reserve(sb, "B", 1, 3, [{"booth_id": "W2", "categories": ["陶瓷"]}], "LB")
    sb.advance_business_day("D1", 1)
    sb.pickup_loan(b["loan_id"], [{"booth_id": "W2", "sample_id": "S1"}], "PB")
    with pytest.raises(Conflict):
        sb.cancel_loan(b["loan_id"], "C3")  # already collected


# ============================================================== 幂等 / 并发 / 重启
def test_request_id_idempotency_same_content_returns_same_result(sb):
    box = ship_box(sb, "O1", ["b1"])
    assignments = [{"bag_id": "b1", "sample_id": "S1", "category": "陶瓷"}]
    r1 = sb.register_arrival(box.box_id, assignments, "REQ-X")
    r2 = sb.register_arrival(box.box_id, assignments, "REQ-X")
    assert r1 == r2
    # changing content under the same request id is refused
    changed = [{"bag_id": "b1", "sample_id": "S2", "category": "陶瓷"}]
    with pytest.raises(Conflict):
        sb.register_arrival(box.box_id, changed, "REQ-X")


def test_concurrent_writes_have_one_consistent_order(sb):
    sb.set_packing_version(1, 12)
    make_warehouse(sb, ["陶瓷"] * 10)
    errors = []

    def submit(i):
        try:
            sb.submit_loan(f"B{i}", day(sb, 1), day(sb, 4),
                           [{"booth_id": f"W{i}", "categories": ["陶瓷"]}],
                           f"REQ-{i}")
        except Conflict as exc:  # pragma: no cover - contention shouldn't fail
            errors.append(exc)

    threads = [threading.Thread(target=submit, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    loans = sb.list_loans()
    assert len(loans) == 10
    # every scheduled assignment uses a distinct physical piece
    used = [sid for l in loans if l["status"] == L_SCHEDULED
            for sid in l["assignment"].values()]
    assert len(used) == len(set(used))
    # one stored request per submission, plus the arrival request
    assert len(sb.loan_desk.requests) == 11


def test_state_survives_restart_and_keeps_idempotency(sb):
    make_warehouse(sb, ["陶瓷", "刺绣"])
    a = reserve(sb, "A", 1, 4, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    sb.advance_business_day("D1", 1)
    sb.pickup_loan(a["loan_id"], [{"booth_id": "W1", "sample_id": "S1"}], "PA")
    root = sb.loan_desk.disk.root.rsplit("/", 1)[0]
    snap = sb.snapshot().to_dict()
    sb2 = Sandbox.from_snapshot(root, snap)
    # durable facts survive
    assert sb2.loan_status(a["loan_id"])["status"] == L_PICKED_UP
    assert sb2.loan_desk.samples["S1"].location == S_OUT
    assert len(sb2.list_handover_receipts()) == 1
    # same request id replays the stored result
    again = sb2.advance_business_day("D1", 1)
    assert again["today"] == sb.loan_desk.today
    with pytest.raises(Conflict):
        sb2.advance_business_day("D1", 2)
    # the desk passes its own audit and the global report is clean
    assert sb2.loan_audit()["ok"] is True
    assert sb2.report()["ok"] is True


def test_business_day_moves_one_way(sb):
    t0 = sb.loan_desk.today
    with pytest.raises(Conflict):
        sb.advance_business_day("BAD", 0)
    out = sb.advance_business_day("OK", 2)
    expected = (date.fromisoformat(t0) + timedelta(days=2)).isoformat()
    assert out["today"] == expected
    assert out["today"] > t0


def test_audit_detects_tampered_assignment(sb):
    make_warehouse(sb, ["陶瓷"])
    reserve(sb, "A", 1, 3, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    # forge an incomplete assignment directly in durable state
    loan_id = sb.list_loans()[0]["loan_id"]
    sb.loan_desk.loans[loan_id].assignment = {}
    sb.loan_desk._persist()
    assert sb.loan_audit()["ok"] is False
    assert sb.report()["ok"] is False


# ============================================================== 首发箱身份 / 幂等细节
def test_revision_first_box_admitted_but_supplement_refused(sb):
    sb.create_order("O1", [("b1", 100), ("b2", 100)])
    for b in ("b1", "b2"):
        sb.weigh("O1", b, "A", 100)
    old = sb.build_box("O1", 1)
    sb.accept_correction("O1", "b1", kind="weight", new_grams=102)
    sb.confirm_weigh("O1", "b1", "B", 102)
    rev = sb.build_box("O1", 1, role="revision", replaced_box_id=old.box_id)
    assert sb.submit_dispatch("O1", rev.box_id).proof is True
    # the correction-version box that actually first-shipped may be admitted
    out = sb.register_arrival(rev.box_id, [
        {"bag_id": "b1", "sample_id": "S1", "category": "陶瓷"},
        {"bag_id": "b2", "sample_id": "S2", "category": "陶瓷"}], "ARR")
    assert out["loanable"] is True
    # a supplemental box is never a first shipment -> refused at the warehouse
    sb.accept_correction("O1", "b2", kind="replace", damaged=True)
    nid = sb.orders["O1"].supplement_need_ids[0]
    sb.confirm_replacement_bag("O1", nid, "A", 100)
    sup = sb.build_supplement_box("O1", nid, 1)
    sb.submit_dispatch("O1", sup.box_id)
    with pytest.raises(Conflict):
        sb.register_arrival(sup.box_id,
                            [{"bag_id": "b2", "sample_id": "SX", "category": "陶瓷"}],
                            "ARR2")


def test_idempotent_replay_returns_identical_result(sb):
    box = ship_box(sb, "O1", ["b1", "b2"])
    assignments = [{"bag_id": "b1", "sample_id": "S1", "category": "陶瓷"},
                   {"bag_id": "b2", "sample_id": "S2", "category": "刺绣"}]
    first = sb.register_arrival(box.box_id, assignments, "REQ")
    for _ in range(3):
        assert sb.register_arrival(box.box_id, assignments, "REQ") == first


def test_failed_write_consumes_no_request_record(sb):
    make_warehouse(sb, ["陶瓷"])
    # invalid window fails; the request id must remain usable for a valid call
    with pytest.raises(Conflict):
        sb.submit_loan("A", day(sb, 1), day(sb, 1),
                       [{"booth_id": "W1", "categories": ["陶瓷"]}], "REQ")
    ok = sb.submit_loan("A", day(sb, 1), day(sb, 2),
                        [{"booth_id": "W1", "categories": ["陶瓷"]}], "REQ")
    assert ok["status"] == L_SCHEDULED


def test_audit_detects_on_loan_sample_without_open_receipt(sb):
    make_warehouse(sb, ["陶瓷"])
    reserve(sb, "A", 1, 3, [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    # forge a sample location directly
    sb.loan_desk.samples["S1"].location = S_OUT
    sb.loan_desk._persist()
    audit = sb.loan_audit()
    assert audit["ok"] is False
    assert any("no open receipt" in f for f in audit["findings"])
