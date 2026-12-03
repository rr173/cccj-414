import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from craftsim.case import Sandbox, Conflict
from craftsim.model import (
    ALERT_OLD_SHIPPED, ALERT_OLD_UNSHIPPED, ALERT_OLD_VERIFY,
    B_CONFIRMED, B_RECEIPT_LOST, B_SHIPPED_UNACKED, B_VOID_UNSHIPPED,
    S_AWAIT_RECEIPT, S_CLOSED, S_HOLD_VERIFY, S_READY,
    S_REPLACE_PENDING,
)


@pytest.fixture()
def sb():
    root = tempfile.mkdtemp()
    return Sandbox(root)


def weigh_all(sb, oid="O1", grams=100, station="A"):
    for bag_id in sb.orders[oid].bags:
        sb.weigh(oid, bag_id, station, grams)


def make_ready(sb, oid="O1", n=3, grams=100):
    sb.create_order(oid, [(f"{oid}-B{i}", grams) for i in range(1, n + 1)])
    weigh_all(sb, oid, grams)
    assert sb.orders[oid].state == S_READY


# ---------------------------------------------------------------- R1/R2
def test_all_bags_must_qualify(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    assert sb.submit_dispatch("O1", box.box_id).proof is True


def test_one_bad_bag_blocks_shipment(sb):
    make_ready(sb)
    sb.weigh("O1", "O1-B2", "B", 104)  # rewrite to in-range
    sb.weigh("O1", "O1-B3", "B", 90)   # out of range, newest wins
    box = sb.build_box("O1", 1)
    with pytest.raises(Conflict):
        sb.submit_dispatch("O1", box.box_id)


def test_boundary_weights_are_inclusive(sb):
    sb.create_order("O1", [("x1", 100), ("x2", 100)])
    sb.weigh("O1", "x1", "A", 95)
    sb.weigh("O1", "x2", "A", 105)
    assert sb.orders["O1"].state == S_READY


def test_fractional_weight_rejected(sb):
    sb.create_order("O1", [("x1", 100)])
    with pytest.raises(ValueError):
        sb.weigh("O1", "x1", "A", 100.5)


# ---------------------------------------------------------------- R3 offline
def test_offline_reading_does_not_count_until_replay(sb):
    sb.create_order("O1", [("x1", 100), ("x2", 100)])
    sb.station_offline("A")
    sb.weigh("O1", "x1", "A", 100)   # written to A's own disk, not surfaced
    assert sb.effective_weight_ok(sb.orders["O1"], "x1") is None
    assert sb.orders["O1"].state == "draft"
    sb.station_online("A")
    assert sb.effective_weight_ok(sb.orders["O1"], "x1") is None
    surfaced = sb.replay_station("O1", "A")
    assert len(surfaced) == 1
    assert sb.effective_weight_ok(sb.orders["O1"], "x1") is True
    # replay is idempotent
    assert sb.replay_station("O1", "A") == []


def test_offline_disk_survives_new_station_instance(sb):
    sb.create_order("O1", [("x1", 100)])
    sb.station_offline("A")
    sb.weigh("O1", "x1", "A", 100)
    a = sb.twin.station("A")
    assert any(r.recorded is False for r in a.readings("x1"))


# ---------------------------------------------------------------- R5/R8 lost reply
def test_lost_reply_is_unknown_then_synced_from_endpoint_disk(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    d = sb.submit_dispatch("O1", box.box_id, mode="lose")
    assert d.accepted is None or d.reply == "lost"
    assert sb.boxes[box.box_id].state == B_RECEIPT_LOST
    assert sb.orders["O1"].state == S_HOLD_VERIFY
    # timeout alone must not resolve it
    sb.endpoint.set_responsive(False)
    r = sb.sync_receipt_status(box.box_id)
    assert r["outcome"] == "timeout" and r["proves_unused"] is False
    assert sb.orders["O1"].state == S_HOLD_VERIFY
    # endpoint disk explicitly says consumed
    sb.endpoint.set_responsive(True)
    sb.old_endpoint.set_responsive(True)
    r = sb.sync_receipt_status(box.box_id)
    assert r["outcome"] == "consumed"
    assert sb.boxes[box.box_id].state == B_SHIPPED_UNACKED
    # physically established => case settles; the missing transport ack is
    # recorded on the box, not blocking closure
    assert sb.orders["O1"].state == S_CLOSED
    assert sb.boxes[box.box_id].state == B_SHIPPED_UNACKED


def test_transport_error_means_label_not_used(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    d = sb.submit_dispatch("O1", box.box_id, mode="tls_error")
    assert d.accepted is False
    assert sb.boxes[box.box_id].state == B_VOID_UNSHIPPED


# ---------------------------------------------------------------- R9 alerts
def test_correction_immediately_alerts_unshipped(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    r = sb.accept_correction("O1", "O1-B1", kind="weight", new_grams=98)
    assert r["alert"]["old_state"] == "未发"
    assert r["old_box_status"]["status"] == ALERT_OLD_UNSHIPPED


def test_correction_immediately_alerts_shipped(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    r = sb.accept_correction("O1", "O1-B1", kind="weight", new_grams=98)
    assert r["alert"]["old_state"] == "已发"
    assert r["old_box_status"]["status"] == ALERT_OLD_SHIPPED


def test_correction_immediately_alerts_verify_when_reply_lost(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id, mode="lose")
    r = sb.accept_correction("O1", "O1-B1", kind="weight", new_grams=98)
    assert r["alert"]["old_state"] == "待核"
    assert r["alert"]["label_usage_unknown"] is True
    assert sb.orders["O1"].state == S_HOLD_VERIFY


# ---------------------------------------------------------------- R7 unshipped branch
def test_old_unshipped_revision_may_first_ship_with_new_label(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    r = sb.accept_correction("O1", "O1-B1", kind="weight", new_grams=102)
    # the revised weight must itself be verified on a bench
    sb.confirm_weigh("O1", "O1-B1", "B", 102)
    rev = sb.build_box("O1", 1, role="revision", replaced_box_id=box.box_id)
    assert rev.label_id is not None
    assert rev.label_id != box.label_id
    d = sb.submit_dispatch("O1", rev.box_id)
    assert d.proof is True
    assert sb.orders["O1"].first_shipment_box_id == rev.box_id
    assert sb.orders["O1"].state == S_CLOSED


def test_old_shipped_forbids_first_shipping_a_revision(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    sb.accept_correction("O1", "O1-B1", kind="weight", new_grams=102)
    with pytest.raises(Conflict):
        sb.build_box("O1", 1, role="revision", replaced_box_id=box.box_id)


# ---------------------------------------------------------------- R10 duplicate defence
def test_order_cannot_both_first_ship_and_keep_old_valid_receipt(sb):
    make_ready(sb, "O1")
    make_ready(sb, "O2")
    b1 = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", b1.box_id)
    # O1 now has a valid receipt; any further dispatch on the same case is
    # refused at the BUILD gate...
    with pytest.raises(Conflict):
        sb.build_box("O1", 1)
    # ...but unrelated O2 is entirely unaffected.
    o2 = sb.build_box("O2", 1)
    assert sb.submit_dispatch("O2", o2.box_id).proof is True


# ---------------------------------------------------------------- R12 explicit closure
def test_explicit_close_of_unused_label_allows_new_label(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id, mode="tls_error")  # endpoint never ate it
    r = sb.close_old_label(box.box_id)
    assert r["closed"] is True
    assert sb.boxes[box.box_id].state == B_VOID_UNSHIPPED
    sb.confirm_weigh("O1", "O1-B1", "B", 102)
    rev = sb.build_box("O1", 1, role="revision", replaced_box_id=box.box_id)
    assert rev.label_id != box.label_id
    assert sb.submit_dispatch("O1", rev.box_id).proof is True


def test_explicit_close_refused_when_label_consumed(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id, mode="lose")
    r = sb.close_old_label(box.box_id)
    assert r["closed"] is False
    assert r["reply"] == "label_already_consumed"


# ---------------------------------------------------------------- R8 supplements
def test_supplement_closes_only_with_qualified_replacement_and_receipt(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    sb.accept_correction("O1", "O1-B2", kind="replace", damaged=True)
    need_id = sb.orders["O1"].supplement_need_ids[0]
    sb.confirm_replacement_bag("O1", need_id, "B", 100)
    need = sb.needs[need_id]
    assert need.replacement_qualified is True
    sup = sb.build_supplement_box("O1", need_id, 1)
    assert sup.label_id is not None
    d = sb.submit_dispatch("O1", sup.box_id)
    assert d.proof is True
    assert sb.needs[need_id].state == "closed"
    assert sb.needs[need_id].replacement_receipt is not None
    assert sb.orders["O1"].state == S_CLOSED


def test_damaged_replacement_must_be_reweighed_after_correction(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    sb.accept_correction("O1", "O1-B2", kind="replace", damaged=True)
    need_id = sb.orders["O1"].supplement_need_ids[0]
    # prior qualifying reading predates the correction; no fresh weigh yet
    assert sb.effective_weight_ok(sb.orders["O1"], "O1-B2") is None
    need = sb.needs[need_id]
    assert need.replacement_qualified is False
    with pytest.raises(Conflict):
        sb.build_supplement_box("O1", need_id, 1)
    sb.confirm_replacement_bag("O1", need_id, "A", 103)
    assert sb.needs[need_id].replacement_qualified is True


def test_one_supplemental_label_per_old_parcel_and_per_bag(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    sb.accept_correction("O1", "O1-B2", kind="replace", damaged=True)
    need = sb.needs[sb.orders["O1"].supplement_need_ids[0]]
    assert need.old_parcel_label and need.damaged_bag_label
    assert need.old_parcel_label != need.damaged_bag_label
    with pytest.raises(ValueError):
        sb.supplements.attach_label(need.need_id, "EXTRA", "old_parcel")
    with pytest.raises(ValueError):
        sb.supplements.attach_label(need.need_id, "EXTRA2", "damaged_bag")


# ---------------------------------------------------------------- packing versions
def test_packing_version_capacity_enforced(sb):
    sb.create_order("O1", [("s1", 100), ("s2", 100), ("s3", 100), ("s4", 100),
                           ("s5", 100), ("s6", 100), ("s7", 100)])
    weigh_all(sb, "O1")
    sb.set_packing_version(1, 6)
    with pytest.raises(ValueError):
        sb.build_box("O1", 1)
    sb.set_packing_version(2, 8)
    box = sb.build_box("O1", 2)
    assert box.packing_version == 2


# ---------------------------------------------------------------- reconciliation
def test_ledger_chain_and_reconcile_clean(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    report = sb.report()
    assert report["ok"] is True
    assert report["ledger_chain_problems"] == []


# ---------------------------------------------------------------- determinism
def test_same_script_same_outcome(tmp_path, sb):
    import copy
    outputs = []
    for i in range(2):
        root = tempfile.mkdtemp()
        s = Sandbox(root)
        make_ready(s)
        box = s.build_box("O1", 1)
        s.submit_dispatch("O1", box.box_id, mode="lose")
        s.accept_correction("O1", "O1-B2", kind="replace", damaged=True)
        s.sync_receipt_status(box.box_id)
        nid = s.orders["O1"].supplement_need_ids[0]
        s.confirm_replacement_bag("O1", nid, "A", 100)
        sup = s.build_supplement_box("O1", nid, 1)
        s.submit_dispatch("O1", sup.box_id)
        out = (s.orders["O1"].state, s.needs[nid].state,
               [a["old_state"] for a in s.alerts], s.report()["ok"])
        outputs.append(out)
    assert outputs[0] == outputs[1]


# ---------------------------------------------------------------- R10 duplicate windows
def test_duplicate_first_shipment_blocked_when_old_ack_lost_then_arrives(sb):
    """Old handover unknown -> no revision may first-ship; once the endpoint
    proves the old parcel shipped, no first shipment is possible either."""
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id, mode="lose")
    sb.accept_correction("O1", "O1-B1", kind="weight", new_grams=103)
    sb.confirm_weigh("O1", "O1-B1", "B", 103)
    with pytest.raises(Conflict):
        sb.build_box("O1", 1, role="revision", replaced_box_id=box.box_id)
    sb.receive_late_receipt(box.box_id)   # the lost reply arrives
    assert sb.orders["O1"].state == S_CLOSED
    assert sb.orders["O1"].first_shipment_box_id == box.box_id
    with pytest.raises(Conflict):
        sb.build_box("O1", 1, role="revision", replaced_box_id=box.box_id)


def test_unrelated_order_proceeds_while_one_holds(sb):
    make_ready(sb, "O1")
    make_ready(sb, "O2")
    b1 = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", b1.box_id, mode="lose")
    sb.accept_correction("O1", "O1-B1", kind="weight", new_grams=103)
    assert sb.orders["O1"].state == S_HOLD_VERIFY
    o2 = sb.build_box("O2", 1)
    assert sb.submit_dispatch("O2", o2.box_id).proof is True
    assert sb.orders["O2"].state == S_CLOSED


# ---------------------------------------------------------------- label reuse refusals
def test_cannot_reuse_a_consumed_label_for_another_box(sb):
    """A label the endpoint really ate is single-use: it can never be handed
    to another box, even though the reply was lost."""
    make_ready(sb)
    b1 = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", b1.box_id, mode="lose")
    sb.accept_correction("O1", "O1-B2", kind="weight", new_grams=103)
    sb.confirm_weigh("O1", "O1-B2", "B", 103)
    sb.sync_receipt_status(b1.box_id)   # old parcel established as shipped
    make_ready(sb, "O2")
    b2 = sb.build_box("O2", 1)
    with pytest.raises(Conflict):
        sb.submit_dispatch("O2", b2.box_id, label_id=b1.label_id)


def test_submit_with_foreign_label_refused(sb):
    make_ready(sb)
    other = sb.labels.issue("manual")
    b1 = sb.build_box("O1", 1)
    with pytest.raises(Conflict):
        sb.submit_dispatch("O1", b1.box_id, label_id="NOPE-9999")


# ---------------------------------------------------------------- offline + correction paths
def test_offline_replay_then_correct(sb):
    make_ready(sb)
    sb.station_offline("B")
    sb.weigh("O1", "O1-B1", "B", 101)
    sb.station_online("B")
    assert sb.replay_station("O1", "B")[0]["qualified"] is True
    sb.accept_correction("O1", "O1-B1", kind="weight", new_grams=100)
    assert sb.effective_weight_ok(sb.orders["O1"], "O1-B1") is None


# ---------------------------------------------------------------- endpoint refusal / policy
def test_shared_label_refused_by_endpoint_leaves_box_unshipped(sb):
    make_ready(sb)
    sb.endpoint.refuse_shares = True
    box = sb.build_box("O1", 1)
    d = sb.submit_dispatch("O1", box.box_id)
    assert d.ok is False
    assert sb.boxes[box.box_id].state == B_VOID_UNSHIPPED
    # new distinct label can be issued and used
    rev = sb.build_box("O1", 1, role="revision", label_share="new_label",
                       replaced_box_id=box.box_id)
    assert sb.submit_dispatch("O1", rev.box_id).proof is True


def test_timeout_never_closes_case(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id, mode="lose")
    sb.endpoint.set_responsive(False)
    for _ in range(5):
        r = sb.sync_receipt_status(box.box_id)
        assert r["outcome"] == "timeout"
        assert r["proves_unused"] is False
        assert sb.orders["O1"].state == S_HOLD_VERIFY
    assert sb.report()["ok"] is False or "unknown" in str(sb.report()["findings"])


# ---------------------------------------------------------------- R13 shared parcel label
def test_two_damaged_bags_share_one_old_parcel_label(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    sb.accept_correction("O1", "O1-B1", kind="replace", damaged=True)
    sb.accept_correction("O1", "O1-B2", kind="replace", damaged=True)
    nids = sb.orders["O1"].supplement_need_ids
    needs = [sb.needs[n] for n in nids]
    # exactly one label on the old parcel; one per damaged bag
    assert needs[0].old_parcel_label == needs[1].old_parcel_label
    assert needs[0].damaged_bag_label != needs[1].damaged_bag_label
    for n in needs:
        assert n.old_parcel_label != n.damaged_bag_label


def test_batched_supplement_box_closes_all_covered_needs(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    sb.accept_correction("O1", "O1-B1", kind="replace", damaged=True)
    sb.accept_correction("O1", "O1-B2", kind="replace", damaged=True)
    nids = sb.orders["O1"].supplement_need_ids
    for n in nids:
        sb.confirm_replacement_bag("O1", n, "B", 100)
    sup = sb.build_supplement_box("O1", nids[0], 1, batch_need_ids=[nids[1]])
    assert len(sup.batch_of) == 2
    sb.submit_dispatch("O1", sup.box_id)
    assert all(sb.needs[n].state == "closed" for n in nids)
    assert sb.orders["O1"].state == S_CLOSED


def test_batch_refused_if_a_member_not_qualified(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    sb.accept_correction("O1", "O1-B1", kind="replace", damaged=True)
    sb.accept_correction("O1", "O1-B2", kind="replace", damaged=True)
    nids = sb.orders["O1"].supplement_need_ids
    sb.confirm_replacement_bag("O1", nids[0], "B", 100)
    with pytest.raises(Conflict):
        sb.build_supplement_box("O1", nids[0], 1, batch_need_ids=[nids[1]])


def test_duplicate_replace_on_same_bag_refused(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.accept_correction("O1", "O1-B1", kind="replace", damaged=True)
    with pytest.raises(Conflict):
        sb.accept_correction("O1", "O1-B1", kind="replace", damaged=True)


def test_duplicate_first_dispatch_refused(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    with pytest.raises(Conflict):
        sb.submit_dispatch("O1", box.box_id)


# ---------------------------------------------------------------- tamper detection
def test_reconciler_detects_duplicate_first_shipment_after_tampering(sb):
    make_ready(sb)
    b1 = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", b1.box_id)
    # simulate a forged second "confirmed" first-version box directly in state
    from craftsim.model import BoxVersion
    fake = BoxVersion(box_id="FORGED-1", order_id="O1", version=3, state=B_CONFIRMED,
                      label_id="LBL-FAKE")
    sb.boxes[fake.box_id] = fake
    sb.orders["O1"].box_ids.append(fake.box_id)
    sb.receipts[fake.box_id] = []  # no receipt at all
    report = sb.report()
    assert report["ok"] is False
    assert any("multiple first boxes confirmed" in f for f in report["findings"])
    assert any("without accepted receipt" in f for f in report["findings"])


def test_reconciler_detects_label_placed_twice_on_one_bag(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    sb.accept_correction("O1", "O1-B1", kind="replace", damaged=True)
    nid = sb.orders["O1"].supplement_need_ids[0]
    fake_need = sb.supplements.open_need("O1", "O1-B1", 100, box.box_id, True)
    sb.needs[fake_need.need_id] = fake_need
    fake_nid = fake_need.need_id
    sb.needs[fake_nid].old_parcel_label = sb.needs[nid].old_parcel_label
    sb.needs[fake_nid].damaged_bag_label = sb.needs[nid].damaged_bag_label
    sb.needs[fake_nid].origin_box_id = "BOX-X"
    sb.orders["O1"].supplement_need_ids.append(fake_nid)
    report = sb.report()
    assert report["ok"] is False
    assert any("covers multiple targets" in f for f in report["findings"])


# ---------------------------------------------------------------- restart / recovery
def test_recovery_over_same_disks_converges(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id, mode="lose")
    sb.accept_correction("O1", "O1-B2", kind="replace", damaged=True)
    root = sb.cubby.disk.root.rsplit("/", 1)[0]
    snap = sb.snapshot().to_dict()
    sb2 = Sandbox.from_snapshot(root, snap)
    assert sb2.orders["O1"].state == S_HOLD_VERIFY
    sb2.sync_receipt_status(box.box_id)
    nid = sb2.orders["O1"].supplement_need_ids[0]
    sb2.confirm_replacement_bag("O1", nid, "A", 100)
    sup = sb2.build_supplement_box("O1", nid, 1)
    d = sb2.submit_dispatch("O1", sup.box_id)
    assert d.proof is True
    assert sb2.orders["O1"].state == S_CLOSED
    assert sb2.report()["ok"] is True


def test_recovery_does_not_reissue_used_ids():
    import tempfile as _tf
    root = _tf.mkdtemp()
    sb = Sandbox(root)
    make_ready(sb)
    b1 = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", b1.box_id)
    sb.accept_correction("O1", "O1-B1", kind="replace", damaged=True)
    snap = sb.snapshot().to_dict()
    sb2 = Sandbox.from_snapshot(root, snap)
    new_need = sb2.supplements.open_need("O1", "O1-B2", 100, b1.box_id, False)
    sb2.needs[new_need.need_id] = new_need
    assert new_need.need_id not in snap["needs"]
    new_box = sb2.build_box("O1", 1, role="supplement", replaced_box_id=b1.box_id)
    assert new_box.box_id not in snap["boxes"]


# ---------------------------------------------------------------- superseded layout
def test_correction_voids_unsubmitted_layout_and_requires_revision(sb):
    sb.create_order("O1", [("x1", 100), ("x2", 100)])
    sb.weigh("O1", "x1", "A", 100)
    sb.weigh("O1", "x2", "A", 400)  # fails
    box = sb.build_box("O1", 1)
    with pytest.raises(Conflict):
        sb.submit_dispatch("O1", box.box_id)
    sb.accept_correction("O1", "x2", kind="weight", new_grams=100)
    sb.confirm_weigh("O1", "x2", "B", 100)
    with pytest.raises(Conflict):
        sb.submit_dispatch("O1", box.box_id)     # old layout is void
    rev = sb.build_box("O1", 1, role="revision", replaced_box_id=box.box_id)
    assert sb.submit_dispatch("O1", rev.box_id).proof is True


# ---------------------------------------------------------------- verdict changes
def test_alert_is_reissued_when_verdict_changes(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.adopt_legacy_label(box.label_id, box.box_id)
    sb.old_endpoint.set_responsive(False)
    sb.accept_correction("O1", "O1-B1", kind="weight", new_grams=98)
    assert sb.alerts[-1]["old_state"] == "待核"
    sb.old_endpoint.set_responsive(True)
    sb.close_old_label(box.box_id)
    assert sb.alerts[-1]["old_state"] == "未发"
    assert sb.alerts[-1]["supersedes"] == "old_usage_unknown"


def test_explicit_probe_of_unknown_legacy_label_never_uses_timeout(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.adopt_legacy_label(box.label_id, box.box_id)
    sb.old_endpoint.set_responsive(False)
    r = sb.probe_label(box.box_id)
    assert r["outcome"] == "timeout" and r["proves_unused"] is False
    with pytest.raises(Conflict):
        sb.build_box("O1", 1, role="revision", replaced_box_id=box.box_id)
    sb.old_endpoint.set_responsive(True)
    r = sb.probe_label(box.box_id)      # unknown_label -> explicit unused
    assert r["outcome"] == "unused" and r["proves_unused"] is True


def test_alert_advances_never_silently_holds(sb):
    """Every time the old-parcel verdict moves, the duty officer is told."""
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id, mode="lose")
    sb.accept_correction("O1", "O1-B1", kind="weight", new_grams=101)
    states = [a["old_state"] for a in sb.alerts]
    assert states == ["待核"]
    sb.sync_receipt_status(box.box_id)
    assert [a["old_state"] for a in sb.alerts] == ["待核", "已发"]
    assert sb.alerts[-1]["supersedes"] == "old_usage_unknown"


def test_type_ii_correction_after_endpoint_confirms_keeps_shipped_version(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id, mode="lose")
    sb.sync_receipt_status(box.box_id)          # now proven shipped
    out = sb.accept_correction("O1", "O1-B2", kind="replace", damaged=True)
    assert out["old_box_status"]["status"] == ALERT_OLD_SHIPPED
    assert sb.orders["O1"].first_shipment_box_id == box.box_id
    assert sb.orders["O1"].state == S_REPLACE_PENDING
    assert len(sb.orders["O1"].supplement_need_ids) == 1


# ---------------------------------------------------------------- supplements contain qualified bags
def test_supplement_refused_when_non_damaged_bag_unqualified(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id)
    sb.accept_correction("O1", "O1-B2", kind="replace", damaged=True)
    nid = sb.orders["O1"].supplement_need_ids[0]
    sb.confirm_replacement_bag("O1", nid, "A", 100)
    sb.accept_correction("O1", "O1-B1", kind="weight", new_grams=300)
    sup = sb.build_supplement_box("O1", nid, 1)
    with pytest.raises(Conflict):
        sb.submit_dispatch("O1", sup.box_id)
    sb.confirm_weigh("O1", "O1-B1", "B", 100)
    assert sb.submit_dispatch("O1", sup.box_id).proof is True


def test_recovery_preserves_alerts_as_plain_records(sb):
    make_ready(sb)
    box = sb.build_box("O1", 1)
    sb.submit_dispatch("O1", box.box_id, mode="lose")
    sb.accept_correction("O1", "O1-B1", kind="replace", damaged=True)
    root = sb.cubby.disk.root.rsplit("/", 1)[0]
    snap = sb.snapshot().to_dict()
    sb2 = Sandbox.from_snapshot(root, snap)
    assert sb2.alerts[-1]["old_state"] == "待核"
    assert sb2.orders["O1"].state == S_HOLD_VERIFY
    # a further correction on the recovered case keeps holding, no crash
    sb2.accept_correction("O1", "O1-B3", kind="weight", new_grams=99)
    assert sb2.orders["O1"].state == S_HOLD_VERIFY


def test_ledger_hashes_are_deterministic_across_rebuilds():
    import tempfile as _tf
    hashes = []
    for _ in range(2):
        s = Sandbox(_tf.mkdtemp())
        s.create_order("O", [("b1", 100), ("b2", 100)])
        s.weigh("O", "b1", "A", 100)
        s.weigh("O", "b2", "A", 100)
        box = s.build_box("O", 1)
        s.submit_dispatch("O", box.box_id, mode="lose")
        s.accept_correction("O", "b2", kind="replace", damaged=True)
        s.endpoint.set_responsive(False)
        s.sync_receipt_status(box.box_id)
        s.endpoint.set_responsive(True)
        s.sync_receipt_status(box.box_id)
        nid = s.orders["O"].supplement_need_ids[0]
        s.confirm_replacement_bag("O", nid, "B", 101)
        sup = s.build_supplement_box("O", nid, 3)
        s.submit_dispatch("O", sup.box_id)
        hashes.append([e.hash for e in s.ledger.entries])
    assert hashes[0] == hashes[1]
