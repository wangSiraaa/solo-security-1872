"""救护演练：分片目录、签收链、错箱/缺帧、两种兑付机制与唯一付款的单元测试。

运行：python3 tests/test_relief.py
"""
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))

from relief_delivery import Cabinet, Catalog  # noqa: E402
from relief_payout import (  # noqa: E402
    FACT_DID_NOT_ATTEND,
    FACT_ORIGINAL_COMPENSATED,
    FACT_PAYMENT_DUE,
    Accounting,
    PrimaryScheme,
    SharedLedger,
    cases_readiness,
)

CFG = json.load(open(os.path.join(ROOT, "inputs", "relief_case.json")))


def _cat(key):
    return Catalog.from_dict(CFG["catalogs"][key])


def _cabs():
    return {n: Cabinet(n, dict(s["register"])) for n, s in CFG["cabinets"].items()}


def _all(cabs):
    out = []
    for c in cabs.values():
        out.extend(c.receipts)
    return out


def _invoice(case, **kw):
    return {"case_id": case["case_id"], "signed": True,
            "total_amount": case["amount"], **kw}


def test_fragmented_receipt_and_chain_audit():
    cabs = _cabs()
    cat = _cat("CAT-MASK-01")
    # 一份目录跨多帧：先少收一帧，必须登记缺帧且不签收
    res = cabs["EAST"].receive(cat, slot=2, drop_frames=(1,))
    assert res["status"] == "missing_frames"
    assert cabs["EAST"].receipts == []
    # 补齐后签收，值班员可回看目录并复算摘要
    res = cabs["EAST"].receive(cat, slot=3)
    assert res["status"] == "signed"
    audit = cabs["EAST"].audit_chain()
    assert audit["ok"] and audit["receipt_count"] == 1
    ev = audit["evidence"][0]
    assert ev["catalog_replay_digest"] == ev["catalog_digest"]
    assert ev["catalog_snapshot"]["box_id"] == "BOX-MASK-01"
    print("分片签收与签联链审计测试通过")


def test_wrong_box_and_missing_frames_separate_logs():
    cabs = _cabs()
    east = cabs["EAST"]
    wrong = _cat("CAT-WRONG-09")  # 箱号不在东柜登记簿
    assert east.receive(wrong, slot=1)["status"] == "wrong_box_page"
    assert east.receive(wrong, slot=2, drop_frames=(4, 5))["status"] == "missing_frames"
    assert len(east.wrong_box_log) == 1
    assert len(east.missing_frame_log) == 1
    print("错箱页与缺帧分开登记测试通过")


def test_box_id_carried_on_reconsignment():
    cabs = _cabs()
    cat = _cat("CAT-MASK-01")
    # 重寄仍沿用初始箱号：迟到一个窗口，但箱号不变、签联记录初始箱号
    r = cabs["WEST"].receive(cat, slot=12)
    assert r["status"] == "signed"
    rcpt = cabs["WEST"].receipts[0]
    assert rcpt.box_id == "BOX-MASK-01"
    assert rcpt.on_time is False  # 逾窗仍签收，只是标记非按时
    print("补寄沿用初始箱号测试通过")


def test_two_cabinets_one_case_shared_ledger_single_pay():
    case = CFG["cases"]["CASE-D-AMB-001"]
    cabs = _cabs()
    mask, band = _cat("CAT-MASK-01"), _cat("CAT-BAND-01")
    assert cabs["EAST"].receive(mask, slot=3)["status"] == "signed"
    assert cabs["WEST"].receive(mask, slot=4)["status"] == "signed"
    assert cabs["WEST"].receive(band, slot=5)["status"] == "signed"
    rcpts = _all(cabs)
    ready = cases_readiness(case, rcpts, _invoice(case))
    assert ready.ok

    ledger = SharedLedger()
    claim = ledger.claim(case, cabinet="WEST", receipts=rcpts,
                         expected_version=0, readiness=ready)
    assert claim["status"] == "claimed"
    pay = ledger.pay(case, cabinet="WEST", expected_version=claim["version"],
                     readiness=ready)
    assert pay["status"] == "paid" and pay["payment"]["amount"] == 3
    # 东柜再申报/再付都必须被挡住，付款史恰好一笔
    assert ledger.claim(case, cabinet="EAST", receipts=rcpts,
                        expected_version=claim["version"], readiness=ready)["status"] \
        == "already_paid"
    assert ledger.pay(case, cabinet="EAST", expected_version=claim["version"],
                      readiness=ready)["status"] in ("already_paid", "rejected")
    assert len(ledger.payment_history(case["case_id"])) == 1
    ledger.assert_single_payout()
    print("两柜同案唯一兑付测试通过")


def test_primary_offline_defers_without_race():
    case = CFG["cases"]["CASE-D-AMB-001"]
    cabs = _cabs()
    assert cabs["WEST"].receive(_cat("CAT-MASK-01"), slot=3)["status"] == "signed"
    assert cabs["WEST"].receive(_cat("CAT-BAND-01"), slot=4)["status"] == "signed"
    rcpts = _all(cabs)
    ready = cases_readiness(case, rcpts, _invoice(case))
    scheme = PrimaryScheme(case["case_id"], "WEST")
    scheme.prepare(case, rcpts, set(case["authorized_cabinets"]))
    res = scheme.submit(online=False, readiness=ready)
    assert res["status"] == "deferred" and scheme.history == []
    # 恢复后只落一笔
    assert scheme.submit(online=True, readiness=ready)["status"] == "paid"
    assert scheme.submit(online=True, readiness=ready)["status"] == "already_paid"
    assert len(scheme.history) == 1
    print("主责断联留待办理且不竞付测试通过")


def test_simultaneous_claims_single_winner():
    case = CFG["cases"]["CASE-D-SIM-002"]
    cabs = _cabs()
    assert cabs["EAST"].receive(_cat("CAT-MASK-02"), slot=2)["status"] == "signed"
    assert cabs["WEST"].receive(_cat("CAT-MASK-02"), slot=2)["status"] == "signed"
    rcpts = _all(cabs)
    ready = cases_readiness(case, rcpts, _invoice(case))
    ledger = SharedLedger()
    a = ledger.claim(case, cabinet="EAST", receipts=rcpts,
                     expected_version=0, readiness=ready)
    b = ledger.claim(case, cabinet="WEST", receipts=rcpts,
                     expected_version=0, readiness=ready)
    assert [a["status"], b["status"]].count("claimed") == 1
    # 断联暂存不落付；恢复后幂等重投也只一笔
    winner = a if a["status"] == "claimed" else b
    offline = ledger.pay(case, cabinet=winner["cabinet"],
                         expected_version=winner["version"], readiness=ready, online=False)
    assert offline["status"] == "queued"
    assert ledger.payment_history() == []
    paid = ledger.pay(case, cabinet=winner["cabinet"],
                      expected_version=winner["version"], readiness=ready, online=True)
    assert paid["status"] == "paid"
    again = ledger.pay(case, cabinet=winner["cabinet"],
                       expected_version=winner["version"], readiness=ready, online=True)
    assert again["status"] in ("already_paid", "stale_retry")
    assert len(ledger.payment_history(case["case_id"])) == 1
    ledger.assert_single_payout()
    print("两柜同拍唯一资格与断联暂存测试通过")


def test_late_receipt_merge_after_class_start():
    case = CFG["cases"]["CASE-D-SIM-002"]
    cabs = _cabs()
    assert cabs["EAST"].receive(_cat("CAT-MASK-02"), slot=2)["status"] == "signed"
    rcpts = _all(cabs)
    ready = cases_readiness(case, rcpts, _invoice(case))
    ledger = SharedLedger()
    claim = ledger.claim(case, cabinet="EAST", receipts=rcpts,
                         expected_version=0, readiness=ready)
    # 开课后西柜补到一联合法签收，并入承担柜的资格（并入不改旧签联哈希）
    late = cabs["WEST"].receive(_cat("CAT-MASK-02"), slot=20)
    assert late["status"] == "signed"
    late_rcpt = cabs["WEST"].receipts[-1]
    before = late_rcpt.receipt_sha256
    merged = ledger.merge_late(case, cabinet="EAST", receipts=_all(cabs),
                               expected_version=claim["version"],
                               mark_receipt_late=lambda r: setattr(r, "merged_late", True))
    assert merged["status"] == "merged"
    assert late_rcpt.receipt_id in merged["merged_receipts"]
    assert late_rcpt.receipt_sha256 == before  # 并入不破坏旧签联
    print("开课后晚到合法签联并入测试通过")


def test_uncompleted_delivery_blocks_payment():
    case = dict(CFG["cases"]["CASE-D-ERR-003"])
    case["catalogs"] = ["CAT-MASK-01"]
    case["required_categories"] = ["mask", "bandage"]
    cabs = _cabs()
    assert cabs["EAST"].receive(_cat("CAT-MASK-01"), slot=2)["status"] == "signed"
    rcpts = _all(cabs)
    ready = cases_readiness(case, rcpts, _invoice(case))
    assert not ready.ok and "bandage" in ready.delivery_missing
    ledger = SharedLedger()
    claim = ledger.claim(case, cabinet="EAST", receipts=rcpts,
                         expected_version=0, readiness=ready)
    assert claim["status"] == "blocked"
    scheme = PrimaryScheme(case["case_id"], "EAST")
    scheme.prepare(case, rcpts, set(case["authorized_cabinets"]))
    assert scheme.submit(online=True, readiness=ready)["status"] == "blocked"
    assert ledger.payment_history() == [] and scheme.history == []
    print("未完成收件阻断付款测试通过")


def test_unsigned_invoice_blocks_payment():
    case = CFG["cases"]["CASE-D-AMB-001"]
    cabs = _cabs()
    assert cabs["WEST"].receive(_cat("CAT-MASK-01"), slot=2)["status"] == "signed"
    assert cabs["WEST"].receive(_cat("CAT-BAND-01"), slot=3)["status"] == "signed"
    rcpts = _all(cabs)
    ready = cases_readiness(case, rcpts,
                            {"case_id": case["case_id"], "signed": False,
                             "total_amount": case["amount"]})
    assert not ready.ok and ready.invoice_issues
    ledger = SharedLedger()
    assert ledger.claim(case, cabinet="WEST", receipts=rcpts,
                        expected_version=0, readiness=ready)["status"] == "blocked"
    print("未签核费用单阻断付款测试通过")


def test_revision_accounting_facts():
    by_label = {e["_label"]: Accounting.from_entry(e) for e in CFG["accounting"]}
    assert FACT_PAYMENT_DUE not in by_label["已足额付款"].facts()
    assert FACT_PAYMENT_DUE in by_label["应补差"].facts()
    both = by_label["应补差 + 未到场 + 原件已赔"].facts()
    assert set([FACT_PAYMENT_DUE, FACT_DID_NOT_ATTEND, FACT_ORIGINAL_COMPENSATED]) <= set(both)
    # 原件已赔不计入承担柜付款
    assert by_label["应补差 + 未到场 + 原件已赔"].actually_paid_total == 2.0
    # 只改剩余额、无改到站记录 → 仍待办
    rev = CFG["revision_without_station_change"]
    assert rev["station_change_record"] is None and rev["amount"] != 3
    print("修订费用单账务事实识别测试通过")


if __name__ == "__main__":
    test_fragmented_receipt_and_chain_audit()
    test_wrong_box_and_missing_frames_separate_logs()
    test_box_id_carried_on_reconsignment()
    test_two_cabinets_one_case_shared_ledger_single_pay()
    test_primary_offline_defers_without_race()
    test_simultaneous_claims_single_winner()
    test_late_receipt_merge_after_class_start()
    test_uncompleted_delivery_blocks_payment()
    test_unsigned_invoice_blocks_payment()
    test_revision_accounting_facts()
    print("全部救护演练测试通过")
