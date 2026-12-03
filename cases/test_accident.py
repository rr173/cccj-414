"""事故隔离与放行 (accident isolation / release) 的行为测试.

运行: python3 cases/run.py cases/test_accident.py
"""

import os
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from craftsim import Sandbox, Conflict
from craftsim.accident import (
    C_CERTAIN_CLEAN, C_CERTAIN_CONTAMINATED, C_POSSIBLE, MAX_OPERATIONS,
    analyze,
)
from craftsim.loan import L_SCHEDULED, L_WAITLIST, L_PICKED_UP, S_IN, S_OUT


@pytest.fixture()
def sb():
    return Sandbox(tempfile.mkdtemp())


def ship_and_admit(sb, samples, oid="O1", req="ARR"):
    """samples: [(sample_id, category)] — full original shipment flow."""
    bags = [f"bag-{i}" for i in range(1, len(samples) + 1)]
    sb.set_packing_version(1, max(6, len(bags)))
    sb.create_order(oid, [(b, 100) for b in bags])
    for b in bags:
        sb.weigh(oid, b, "A", 100)
    box = sb.build_box(oid, 1)
    dr = sb.submit_dispatch(oid, box.box_id)
    assert dr.proof is True
    assignments = [{"bag_id": bags[i], "sample_id": sid, "category": cat}
                   for i, (sid, cat) in enumerate(samples)]
    sb.register_arrival(box.box_id, assignments, req)
    return box


def day(sb, offset):
    from datetime import date, timedelta
    return (date.fromisoformat(sb.loan_desk.today) + timedelta(days=offset)).isoformat()


def contact(op_id, sid, tid="T1"):
    return {"op_id": op_id, "kind": "contact", "sample_id": sid, "tooling_id": tid}


def clean(op_id, target_id, target_type="tooling"):
    return {"op_id": op_id, "kind": "clean", "target_type": target_type,
            "target_id": target_id}


# ========================================================== pure reasoning model
def test_pure_analysis_classifies_three_verdicts():
    ops = [clean("qt", "T1"), contact("c1", "S1"), contact("c2", "S2")]
    res = analyze("T1", ops, [
        {"before": "c1", "after": "qt"},      # S1 touched while still painted
        {"before": "qt", "after": "c2"},      # clean, then S2 -> S2 clean
    ])["samples"]
    assert res["S1"]["status"] == C_CERTAIN_CONTAMINATED
    assert res["S2"]["status"] == C_CERTAIN_CLEAN
    # witness orders are complete and agree with the verdict
    assert res["S1"]["witness_clean"] is None
    assert set(res["S1"]["witness_contaminated"]) == {"qt", "c1", "c2"}


def test_list_order_is_not_evidence_but_is_a_possible_ambiguity():
    ops = [contact("c1", "S1"), contact("c2", "S2"),
           clean("qt", "T1"), contact("c3", "S3")]
    res = analyze("T1", ops, [])["samples"]
    assert all(r["status"] == C_POSSIBLE for r in ("S1", "S2", "S3")
               for r in [res[r]])


def test_possible_sample_gets_two_complete_opposite_witness_orders():
    ops = [contact("c1", "S1"), contact("c2", "S2")]   # T1 painted from start
    res = analyze("T1", ops, [])["samples"]["S1"]
    assert res["status"] == C_CERTAIN_CONTAMINATED
    # a genuinely possible one needs a clean in between
    ops2 = [contact("c1", "S1"), clean("qt", "T1"), contact("c2", "S2")]
    row = analyze("T1", ops2, [])["samples"]["S1"]
    assert row["status"] == C_POSSIBLE
    assert row["witness_contaminated"] and row["witness_clean"]
    assert row["witness_contaminated"] != row["witness_clean"]
    assert sorted(row["witness_contaminated"]) == ["c1", "c2", "qt"]


def test_contradictory_ordering_supplement_is_an_isolated_cycle():
    from craftsim.accident import has_cycle
    ops = [contact("c1", "S1"), clean("qt", "T1")]
    assert has_cycle(2, ops, [{"before": "c1", "after": "qt"},
                              {"before": "qt", "after": "c1"}]) is True
    assert has_cycle(2, ops, [{"before": "c1", "after": "qt"}]) is False


def test_clean_then_recontact_and_clean_target_samples():
    ops = [contact("c1", "S1"), clean("qt", "T1"), contact("c2", "S1")]
    o = [{"before": "c1", "after": "qt"}, {"before": "qt", "after": "c2"}]
    row = analyze("T1", ops, o)["samples"]["S1"]
    assert row["status"] == C_CERTAIN_CONTAMINATED   # re-painted after the clean
    # cleaning the sample itself makes it certain clean
    ops2 = [contact("c1", "S1"), clean("qs", "S1", "sample")]
    o2 = [{"before": "c1", "after": "qs"}]
    assert analyze("T1", ops2, o2)["samples"]["S1"]["status"] == C_CERTAIN_CLEAN


def test_operations_cap_is_twelve(sb):
    ops = [contact(f"c{i}", "S1") for i in range(MAX_OPERATIONS + 1)]
    with pytest.raises(Conflict):
        sb.register_accident("T1", ops, "ACC", registered_by="Q")


def test_solver_matches_brute_force_on_random_small_instances():
    """analyze 的三分类必须与"穷举所有完整顺序"的参考实现完全一致."""
    import itertools
    import random

    def brute(initial, ops, ords):
        objs = {("t", initial)}
        for op in ops:
            if op["kind"] == "contact":
                objs.add(("s", op["sample_id"]))
                objs.add(("t", op["tooling_id"]))
            else:
                objs.add((op["target_type"][0], op["target_id"]))
        rows = {}
        for sid in [o[1] for o in objs if o[0] == "s"]:
            dirty = clean = False
            for perm in itertools.permutations([o["op_id"] for o in ops]):
                if any(perm.index(e["before"]) > perm.index(e["after"]) for e in ords):
                    continue
                state = {k: (k == ("t", initial)) for k in objs}
                for op_id in perm:
                    op = next(o for o in ops if o["op_id"] == op_id)
                    if op["kind"] == "contact":
                        a, b = ("s", op["sample_id"]), ("t", op["tooling_id"])
                        if state[a] or state[b]:
                            state[a] = state[b] = True
                    else:
                        state[(op["target_type"][0], op["target_id"])] = False
                if state[("s", sid)]:
                    dirty = True
                else:
                    clean = True
            rows[sid] = "both" if (dirty and clean) else ("dirty" if dirty else "clean")
        return rows

    mapping = {C_CERTAIN_CONTAMINATED: "dirty", C_POSSIBLE: "both",
               C_CERTAIN_CLEAN: "clean"}
    rng = random.Random(7)
    for _ in range(120):
        n = rng.randint(1, 5)
        ops = []
        for i in range(n):
            if rng.random() < 0.7:
                ops.append({"op_id": f"o{i}", "kind": "contact",
                            "sample_id": f"S{rng.randint(1, 3)}",
                            "tooling_id": f"T{rng.randint(1, 2)}"})
            else:
                tt = rng.choice(["sample", "tooling"])
                ops.append({"op_id": f"o{i}", "kind": "clean", "target_type": tt,
                            "target_id": (f"S{rng.randint(1, 3)}" if tt == "sample"
                                          else f"T{rng.randint(1, 2)}")})
        ords = []
        for i in range(n):
            for j in range(i + 1, n):
                if rng.random() < 0.2:
                    ords.append({"before": f"o{i}", "after": f"o{j}"})
        got = analyze("T1", ops, ords)["samples"]
        expected = brute("T1", ops, ords)
        for sid, verdict in expected.items():
            assert mapping[got[sid]["status"]] == verdict, (sid, ops, ords)


# ========================================================== registration / sealing
def test_registration_is_sealed_and_classifies_samples(sb):
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷")])
    out = sb.register_accident(
        "T1", [clean("qt", "T1"), contact("c1", "S1"), contact("c2", "S2")],
        "ACC-1", registered_by="质检员甲", day=sb.loan_desk.today,
        orderings=[{"before": "qt", "after": "c1"}, {"before": "qt", "after": "c2"}])
    assert out["sealed_verdicts"] == {"S1": C_CERTAIN_CLEAN, "S2": C_CERTAIN_CLEAN}
    assert out["current_verdicts"] == out["sealed_verdicts"]
    assert out["day"] == sb.loan_desk.today
    for row in out["samples"]:
        assert row["status"] == C_CERTAIN_CLEAN


def test_unknown_sample_refused_use_arrival_id(sb):
    ship_and_admit(sb, [("S1", "陶瓷")])
    with pytest.raises(Conflict):
        sb.register_accident("T1", [contact("c1", "S9")], "ACC", registered_by="Q")


def test_operation_list_is_fixed_and_only_orderings_may_grow(sb):
    ship_and_admit(sb, [("S1", "陶瓷")])
    first = sb.register_accident("T1", [contact("c1", "S1")], "ACC",
                                 registered_by="Q")
    ops_before = first["operations"]
    out = sb.add_accident_orderings(first["accident_id"],
                                    [clean("qt", "T1")], "BAD") \
        if False else None
    # an ordering may only reference operations already in the sealed list
    with pytest.raises(Conflict):
        sb.add_accident_orderings(first["accident_id"],
                                  [{"before": "c1", "after": "nope"}], "BAD-REF")
    # no API appends operations: a second registration is a different accident
    second = sb.register_accident("T1", [contact("c1", "S1"),
                                          contact("c2", "S1")],
                                  "ACC2", registered_by="Q")
    assert second["accident_id"] != first["accident_id"]
    assert sb.accident_status(first["accident_id"])["operations"] == ops_before


def test_supplement_must_be_simultaneously_feasible_or_whole_request_refused(sb):
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷")])
    acc = sb.register_accident("T1", [
        clean("qt", "T1"), contact("c1", "S1"), contact("c2", "S2")],
        "ACC", registered_by="Q")
    aid = acc["accident_id"]
    assert acc["final_states"] > 1
    # one consistent update
    out = sb.add_accident_orderings(aid, [{"before": "c1", "after": "qt"}],
                                    "A1")
    assert out["current_verdicts"]["S1"] == C_CERTAIN_CONTAMINATED
    # adding the reverse now has no complete order -> the WHOLE call is refused
    with pytest.raises(Conflict):
        sb.add_accident_orderings(aid, [{"before": "qt", "after": "c1"},
                                        {"before": "c1", "after": "c2"}], "A2")
    # nothing was written by the refused call
    after = sb.accident_status(aid)
    assert len(after["orderings"]) == 1


def test_duplicate_ordering_refused_and_idempotency(sb):
    ship_and_admit(sb, [("S1", "陶瓷")])
    acc = sb.register_accident("T1", [contact("c1", "S1"), clean("qt", "T1")],
                               "ACC", registered_by="Q")
    aid = acc["accident_id"]
    out = sb.add_accident_orderings(aid, [{"before": "c1", "after": "qt"}], "EDGE1")
    again = sb.add_accident_orderings(aid, [{"before": "c1", "after": "qt"}], "EDGE1")
    assert again["current_verdicts"] == out["current_verdicts"]
    with pytest.raises(Conflict):
        sb.add_accident_orderings(aid, [{"before": "c1", "after": "qt"}], "EDGE2")


# ========================================================== isolation in the schedule
def test_certain_and_possible_are_removed_from_the_schedule(sb):
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷")])
    a = sb.submit_loan("甲展", day(sb, 1), day(sb, 4),
                       [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    b = sb.submit_loan("乙展", day(sb, 1), day(sb, 4),
                       [{"booth_id": "W2", "categories": ["陶瓷"]}], "LB")
    assert a["status"] == L_SCHEDULED and b["status"] == L_SCHEDULED
    acc = sb.register_accident("T1", [
        clean("qt", "T1"), contact("c1", "S1"), contact("c2", "S2")],
        "ACC", registered_by="Q")         # both possible at first
    assert acc["current_verdicts"] == {"S1": C_POSSIBLE, "S2": C_POSSIBLE}
    assert [l["status"] for l in sb.list_loans()] == [L_WAITLIST, L_WAITLIST]
    assert sb.list_detained_samples()


def test_supplement_restores_borrowing_and_repacks_in_priority_order(sb):
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷")])
    first = sb.submit_loan("甲展", day(sb, 1), day(sb, 4),
                           [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    second = sb.submit_loan("乙展", day(sb, 1), day(sb, 4),
                            [{"booth_id": "W2", "categories": ["陶瓷"]}], "LB")
    acc = sb.register_accident("T1", [
        clean("qt", "T1"), contact("c1", "S1"), contact("c2", "S2")],
        "ACC", registered_by="Q")
    aid = acc["accident_id"]
    # c1 actually preceded the clean (S1 painted while still painted);
    # the clean preceded c2 (S2 touched only after the tooling was clean).
    out = sb.add_accident_orderings(aid, [
        {"before": "c1", "after": "qt"}, {"before": "qt", "after": "c2"}], "SUP")
    assert out["current_verdicts"] == {
        "S1": C_CERTAIN_CONTAMINATED, "S2": C_CERTAIN_CLEAN}
    assert sb.sample_loanability("S2")["loanable"] is True
    assert sb.sample_loanability("S1")["loanable"] is False
    loans = {l["loan_id"]: l for l in sb.list_loans()}
    assert loans[first["loan_id"]]["status"] == L_SCHEDULED
    assert loans[second["loan_id"]]["status"] == L_WAITLIST
    assert loans[first["loan_id"]]["assignment"] == {"W1": "S2"}


def test_pickup_of_isolated_sample_is_refused_but_safe_one_works(sb):
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷")])
    a = sb.submit_loan("甲展", day(sb, 1), day(sb, 3),
                       [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    acc = sb.register_accident("T1", [clean("qt", "T1"),
                                      contact("c1", "S1"), contact("c2", "S2")],
                               "ACC", registered_by="Q")
    sb.add_accident_orderings(acc["accident_id"],
                              [{"before": "c1", "after": "qt"},
                               {"before": "qt", "after": "c2"}], "SUP")
    sb.advance_business_day("D1", 1)
    status = sb.loan_status(a["loan_id"])
    # the plan must not contain S1 after the accident
    assert "S1" not in status["assignment"].values()
    with pytest.raises(Conflict):
        sb.pickup_loan(a["loan_id"], [{"booth_id": "W1", "sample_id": "S1"}], "P-BAD")
    ok = sb.pickup_loan(a["loan_id"],
                        [{"booth_id": "W1", "sample_id": status["assignment"]["W1"]}], "P-OK")
    assert ok["handed"] == {"W1": "S2"}


# ========================================================== already-out samples
def test_isolated_out_sample_is_reported_with_holder_and_receipt(sb):
    ship_and_admit(sb, [("S1", "陶瓷")])
    a = sb.submit_loan("甲展", day(sb, 1), day(sb, 4),
                       [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    sb.advance_business_day("D1", 1)
    rc = sb.pickup_loan(a["loan_id"], [{"booth_id": "W1", "sample_id": "S1"}], "P1")
    sb.register_accident("T1", [clean("qt", "T1"), contact("c1", "S1")],
                         "ACC", registered_by="Q")
    out = sb.list_isolated_out_samples()
    assert len(out) == 1
    row = out[0]
    assert row["sample_id"] == "S1" and row["holder"] == "甲展"
    assert row["receipt_id"] == rc["receipt_id"]
    assert row["outbound_day"] == rc["outbound_day"]
    assert row["isolating_accidents"]


def test_return_does_not_lift_isolation_and_next_loan_waits(sb):
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷")])
    a = sb.submit_loan("甲展", day(sb, 1), day(sb, 4),
                       [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    sb.advance_business_day("D1", 1)
    sb.pickup_loan(a["loan_id"], [{"booth_id": "W1", "sample_id": "S1"}], "P1")
    sb.register_accident("T1", [clean("qt", "T1"), contact("c1", "S1")],
                         "ACC", registered_by="Q")
    ret = sb.return_loan_samples(a["loan_id"], ["S1"], "R1")
    assert ret["returned"] == ["S1"]
    assert sb.loan_desk.samples["S1"].location == S_IN
    assert sb.sample_loanability("S1")["loanable"] is False
    later = sb.submit_loan("乙展", day(sb, 0), day(sb, 2),
                           [{"booth_id": "W2", "categories": ["陶瓷"]}], "LB")
    assert later["status"] == L_SCHEDULED and later["assignment"] == {"W2": "S2"}


def test_release_repacks_waitlist_at_original_priority(sb):
    ship_and_admit(sb, [("S1", "陶瓷")])
    loans = [sb.submit_loan(f"B{i}", day(sb, 1), day(sb, 4),
                            [{"booth_id": f"W{i}", "categories": ["陶瓷"]}], f"L{i}")
             for i in range(4)]
    assert loans[0]["status"] == L_SCHEDULED
    acc = sb.register_accident("T1", [clean("qt", "T1"), contact("c1", "S1")],
                               "ACC", registered_by="Q")
    assert [l["status"] for l in sb.list_loans()] == [L_WAITLIST] * 4
    sb.field_clean_sample(acc["accident_id"], ["S1"], "质检员", "FC")
    after = sb.list_loans()
    # earliest registered reservation gets the only released piece back
    assert after[0]["status"] == L_SCHEDULED and after[0]["assignment"] == {"W0": "S1"}
    assert [l["status"] for l in after[1:]] == [L_WAITLIST] * 3


# ========================================================== field clean / release
def test_field_clean_lifts_only_this_accident_and_keeps_the_sealed_verdict(sb):
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷")])
    acc = sb.register_accident("T1", [
        clean("qt", "T1"), contact("c1", "S1"), contact("c2", "S2")],
        "ACC", registered_by="Q")
    assert acc["current_verdicts"]["S1"] == C_POSSIBLE
    out = sb.field_clean_sample(acc["accident_id"], ["S1"], "质检员", "FC1")
    assert out["field_clean_receipt"]["sample_ids"] == ["S1"]
    assert out["fully_released"] is False            # S2 is still possible
    assert out["still_isolated"] == ["S2"]
    assert out["sealed_verdicts"]["S1"] == C_POSSIBLE
    assert out["current_verdicts"]["S1"] == C_POSSIBLE   # verdict not rewritten
    assert sb.sample_loanability("S1")["loanable"] is True


def test_field_clean_requires_physically_in_warehouse_and_one_per_accident(sb):
    ship_and_admit(sb, [("S1", "陶瓷")])
    a = sb.submit_loan("甲展", day(sb, 1), day(sb, 4),
                       [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    sb.advance_business_day("D1", 1)
    sb.pickup_loan(a["loan_id"], [{"booth_id": "W1", "sample_id": "S1"}], "P1")
    acc = sb.register_accident("T1", [clean("qt", "T1"), contact("c1", "S1")],
                               "ACC", registered_by="Q")
    with pytest.raises(Conflict):
        sb.field_clean_sample(acc["accident_id"], ["S1"], "质检员", "FC1")
    sb.return_loan_samples(a["loan_id"], ["S1"], "R1")
    out = sb.field_clean_sample(acc["accident_id"], ["S1"], "质检员", "FC2")
    assert out["released"] == ["S1"]
    with pytest.raises(Conflict):
        sb.field_clean_sample(acc["accident_id"], ["S1"], "质检员", "FC3")


def test_later_evidence_changes_verdict_but_keeps_field_clean_and_seal(sb):
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷")])
    acc = sb.register_accident("T1", [
        clean("qt", "T1"), contact("c1", "S1"), contact("c2", "S2")],
        "ACC", registered_by="Q")
    sb.field_clean_sample(acc["accident_id"], ["S1"], "质检员", "FC1")
    assert sb.sample_loanability("S1")["loanable"] is True
    out = sb.add_accident_orderings(acc["accident_id"],
                                    [{"before": "c1", "after": "qt"}], "SUP")
    assert out["current_verdicts"]["S1"] == C_CERTAIN_CONTAMINATED
    assert out["sealed_verdicts"]["S1"] == C_POSSIBLE     # seal untouched
    assert out["field_clean"] is not None                 # receipt untouched
    # the field clean still releases THIS accident for S1
    assert sb.sample_loanability("S1")["loanable"] is True
    assert sb.sample_loanability("S2")["loanable"] is False


def test_field_clean_does_not_release_another_accidents_isolation(sb):
    ship_and_admit(sb, [("S1", "陶瓷")])
    a1 = sb.register_accident("T1", [clean("q1", "T1"), contact("a1", "S1")],
                              "AC1", registered_by="Q")
    a2 = sb.register_accident("T2", [clean("q2", "T2"), contact("b1", "S1", "T2")],
                              "AC2", registered_by="Q")
    sb.field_clean_sample(a1["accident_id"], ["S1"], "质检员", "FC1")
    assert sb.sample_loanability("S1")["loanable"] is False
    assert sb.sample_loanability("S1")["isolating_accidents"] == [a2["accident_id"]]
    sb.field_clean_sample(a2["accident_id"], ["S1"], "质检员", "FC2")
    assert sb.sample_loanability("S1")["loanable"] is True


# ========================================================== durability / concurrency
def test_restart_keeps_isolation_and_schedule(sb):
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷")])
    a = sb.submit_loan("甲展", day(sb, 1), day(sb, 4),
                       [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    acc = sb.register_accident("T1", [clean("qt", "T1"), contact("c1", "S1"),
                                      contact("c2", "S2")], "ACC", registered_by="Q")
    sb.add_accident_orderings(acc["accident_id"],
                              [{"before": "c1", "after": "qt"},
                               {"before": "qt", "after": "c2"}], "SUP")
    root = sb.loan_desk.disk.root.rsplit("/", 1)[0]
    snap = sb.snapshot().to_dict()
    sb2 = Sandbox.from_snapshot(root, snap)
    assert sb2.sample_loanability("S1")["loanable"] is False
    assert sb2.sample_loanability("S2")["loanable"] is True
    assert sb2.loan_status(a["loan_id"])["assignment"] == {"W1": "S2"}
    assert sb2.report()["ok"] is True
    # request replay still works after restart
    again = sb2.add_accident_orderings(acc["accident_id"],
                                       [{"before": "c1", "after": "qt"},
                                        {"before": "qt", "after": "c2"}], "SUP")
    assert again["current_verdicts"]["S2"] == C_CERTAIN_CLEAN


def test_concurrent_supplements_and_loans_linearize(sb):
    ship_and_admit(sb, [("S1", "陶瓷"), ("S2", "陶瓷"), ("S3", "陶瓷")])
    acc = sb.register_accident("T1", [
        clean("qt", "T1"), contact("c1", "S1"), contact("c2", "S2"),
        contact("c3", "S3")], "ACC", registered_by="Q")
    aid = acc["accident_id"]
    errors = []

    def supply(before, after, req):
        try:
            sb.add_accident_orderings(aid, [{"before": before, "after": after}], req)
        except Conflict:
            pass

    def reserve(i):
        try:
            sb.submit_loan(f"B{i}", day(sb, 1), day(sb, 4),
                           [{"booth_id": f"W{i}", "categories": ["陶瓷"]}],
                           f"L{i}")
        except Conflict as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reserve, args=(i,)) for i in range(6)]
    threads += [threading.Thread(target=supply,
                                 args=("qt", f"c{k}", f"S{k}")) for k in (1, 2, 3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    # terminal state equals some serial run: recompute is deterministic and the
    # desk still satisfies its own invariants.
    audit = sb.loan_audit()
    assert audit["ok"] is True and audit["findings"] == []
    for loan in sb.list_loans():
        if loan["status"] == L_SCHEDULED:
            for sid in loan["assignment"].values():
                assert sb.sample_loanability(sid)["loanable"] is True


def test_audit_detects_scheduled_isolated_sample(sb):
    ship_and_admit(sb, [("S1", "陶瓷")])
    sb.submit_loan("甲展", day(sb, 1), day(sb, 4),
                   [{"booth_id": "W1", "categories": ["陶瓷"]}], "LA")
    # forge: schedule a loan onto a sample, then isolate it without recompute
    loan_id = sb.list_loans()[0]["loan_id"]
    sb.loan_desk.loans[loan_id].assignment = {"W1": "S1"}
    sb.loan_desk.loans[loan_id].status = L_SCHEDULED
    acc = sb.register_accident("T1", [contact("c1", "S1")], "ACC", registered_by="Q")
    sb.loan_desk.loans[loan_id].assignment = {"W1": "S1"}
    sb.loan_desk.loans[loan_id].status = L_SCHEDULED
    sb.loan_desk._persist()
    audit = sb.loan_audit()
    assert audit["ok"] is False
    assert any("isolated" in f for f in audit["findings"])
