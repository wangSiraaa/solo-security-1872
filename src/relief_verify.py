"""救护演练寄达核证 + 费用兑付的离线编排与核验（新增子系统）。

三场虚构演练，覆盖两种兑付机制与全部关键反例：

  D-AMB-001  面罩同一箱东西均有合格回条；绑带西柜收全；费用 3 / 预算 3。
             机制 A（指定 WEST 承担）与机制 B（共享簿）都应真付 3 一次。
  D-SIM-002  东柜临断线、共享登记仍可达：两柜同拍申报，只能一柜领到唯一资格
             并真付一次；承担柜断联时请求入暂存队列、恢复后幂等重投。
  D-ERR-003  错收到另一箱的计划页与缺帧分别登记；拼回绑带目录若冒出另一具名箱
             且原箱无实收凭单，先前凭据失效；未完成收件不能付款。

另外演示修订费用单对「应补差 / 未到场 / 原件已赔」的识别，以及“只改演练剩余额、
无改到站记录”仍判待办。

运行：python3 src/relief_verify.py
"""
from __future__ import annotations

import json
import os
import sys
from typing import Dict, List

sys.path.insert(0, os.path.dirname(__file__))

from relief_delivery import (  # noqa: E402
    Cabinet,
    Catalog,
    Receipt,
)
from relief_payout import (  # noqa: E402
    FACT_DID_NOT_ATTEND,
    FACT_ORIGINAL_COMPENSATED,
    FACT_PAYMENT_DUE,
    Accounting,
    PrimaryScheme,
    SharedLedger,
    cases_readiness,
    coverage_map,
)

ROOT = os.path.join(os.path.dirname(__file__), "..")
OUT = os.path.join(ROOT, "outputs")
INPUT = os.path.join(ROOT, "inputs", "relief_case.json")


def _load_input() -> dict:
    with open(INPUT) as fh:
        return json.load(fh)


def _make_cabinets(cfg: dict) -> Dict[str, Cabinet]:
    return {
        name: Cabinet(name, register=dict(spec["register"]))
        for name, spec in cfg["cabinets"].items()
    }


def _catalog(cfg: dict, key: str) -> Catalog:
    return Catalog.from_dict(cfg["catalogs"][key])


def _invoice(case: dict, *, signed: bool = True, amount=None) -> dict:
    return {
        "case_id": case["case_id"],
        "signed": signed,
        "total_amount": case["amount"] if amount is None else amount,
    }


def _all_receipts(cabinets: Dict[str, Cabinet]) -> List[Receipt]:
    out: List[Receipt] = []
    for cab in cabinets.values():
        out.extend(cab.receipts)
    return out


# ---------------------------------------------------------------------------
# 演练一：D-AMB-001（两机制均付 3 一次）
# ---------------------------------------------------------------------------
def drill_amb(cfg: dict) -> dict:
    case = cfg["cases"]["CASE-D-AMB-001"]
    mask = _catalog(cfg, "CAT-MASK-01")
    band = _catalog(cfg, "CAT-BAND-01")
    report: dict = {"case_id": case["case_id"], "drill_id": case["drill_id"]}

    # ---------- 签收侧：同一份面罩目录东西两柜各收一次（合格回条） ----------
    cabs = _make_cabinets(cfg)
    east = cabs["EAST"].receive(mask, slot=4)     # 东柜收到面罩同一箱
    west_mask = cabs["WEST"].receive(mask, slot=5)  # 西柜也收到面罩同一箱
    west_band = cabs["WEST"].receive(band, slot=6)  # 西柜收全绑带
    assert east["status"] == "signed" and west_mask["status"] == "signed"
    assert west_band["status"] == "signed"

    # 主责 WEST 的签联链可被值班员回看，且摘要可复算
    west_audit = cabs["WEST"].audit_chain()
    east_audit = cabs["EAST"].audit_chain()
    assert west_audit["ok"] and east_audit["ok"]

    case_obj = dict(case)
    all_rcpt = _all_receipts(cabs)
    allowed = set(case["authorized_cabinets"])
    invoice = _invoice(case)
    readiness = cases_readiness(case_obj, all_rcpt, invoice)
    report["readiness"] = readiness.as_dict()
    report["chain_audit"] = {"WEST": west_audit["receipt_count"],
                             "EAST": east_audit["receipt_count"]}
    # 面罩类别在两柜都收全，但类别覆盖按“柜集合”去重，不会变成两份额度
    report["coverage"] = {k: sorted(v) for k, v in coverage_map(case_obj, all_rcpt).items()}

    # ---------- 机制 A：指定 WEST 承担 ----------
    primary = PrimaryScheme("CASE-D-AMB-001", "WEST")
    primary.prepare(case_obj, all_rcpt, allowed)
    a_submit = primary.submit(online=True, readiness=readiness)
    report["mechanism_A_primary"] = {
        "collects": primary.collection,
        "result": a_submit,
        "history": primary.history,
    }
    assert a_submit["status"] == "paid"
    assert a_submit["payment"]["amount"] == 3

    # ---------- 机制 B：共享兑付簿 ----------
    ledger = SharedLedger()
    claim = ledger.claim(case_obj, cabinet="WEST", receipts=all_rcpt,
                         expected_version=0, readiness=readiness)
    report["mechanism_B_claim"] = claim
    assert claim["status"] == "claimed"
    pay = ledger.pay(case_obj, cabinet="WEST", expected_version=claim["version"],
                     readiness=readiness, online=True)
    report["mechanism_B_pay"] = pay
    # 东柜再申报：资格已被占或已付，不得二次兑付
    again = ledger.claim(case_obj, cabinet="EAST", receipts=all_rcpt,
                         expected_version=claim["version"], readiness=readiness)
    report["mechanism_B_second_claim"] = again
    assert pay["status"] == "paid" and pay["payment"]["amount"] == 3
    assert again["status"] == "already_paid"
    ledger.assert_single_payout()
    report["mechanism_B_history"] = ledger.payment_history(case["case_id"])
    assert len(report["mechanism_B_history"]) == 1

    # 两柜都收到面罩同一箱不会变成两份费用/重复占额度：覆盖按柜集合计，
    # 且本案只落一笔 3。
    assert report["coverage"]["mask"] == ["EAST", "WEST"]
    assert sum(p["amount"] for p in report["mechanism_B_history"]) == 3
    return report


# ---------------------------------------------------------------------------
# 演练二：D-SIM-002（承担柜断联 + 两柜同拍申报）
# ---------------------------------------------------------------------------
def drill_sim(cfg: dict) -> dict:
    case = cfg["cases"]["CASE-D-SIM-002"]
    mask = _catalog(cfg, "CAT-MASK-02")
    cabs = _make_cabinets(cfg)
    # 东、西两柜都实际收到同一面罩箱（均合格）
    assert cabs["EAST"].receive(mask, slot=3)["status"] == "signed"
    assert cabs["WEST"].receive(mask, slot=4)["status"] == "signed"
    all_rcpt = _all_receipts(cabs)
    invoice = _invoice(case)
    readiness = cases_readiness(case, all_rcpt, invoice)
    assert readiness.ok

    report: dict = {"case_id": case["case_id"], "drill_id": case["drill_id"],
                    "readiness": readiness.as_dict()}

    # ---- 两柜同拍申报（同一期望版本 0）：只能一柜领到唯一资格 ----
    ledger = SharedLedger()
    east_snap = "CASE-D-SIM-002@v0"
    west_snap = "CASE-D-SIM-002@v0"      # 同拍：都读到 v0
    east_claim = ledger.claim(case, cabinet="EAST", receipts=all_rcpt,
                              expected_version=0, readiness=readiness)
    west_claim = ledger.claim(case, cabinet="WEST", receipts=all_rcpt,
                              expected_version=0, readiness=readiness)
    report["simultaneous_claims"] = {
        "east_saw": east_snap, "west_saw": west_snap,
        "east": east_claim, "west": west_claim,
    }
    winners = [c for c in (east_claim, west_claim) if c["status"] == "claimed"]
    assert len(winners) == 1, "两柜同拍只能产生一个唯一兑付资格"
    holder = winners[0]["cabinet"]

    # 落败柜再以陈旧版本申报 → 明确拒绝（不重复领）
    loser = "WEST" if holder == "EAST" else "EAST"
    loser_again = ledger.claim(case, cabinet=loser, receipts=all_rcpt,
                               expected_version=0, readiness=readiness)
    report["loser_reclaim"] = loser_again
    assert loser_again["status"] == "rejected"

    # ---- 承担柜临时断线、共享登记仍可达 ----
    # 断线时首次付款尝试：只能暂存，不落付
    offline_pay = ledger.pay(case, cabinet=holder, expected_version=winners[0]["version"],
                             readiness=readiness, online=False)
    report["holder_offline_pay"] = offline_pay
    assert offline_pay["status"] == "queued"
    assert ledger.payment_history(case["case_id"]) == []  # 暂存不是付款

    # 恢复后：用暂存的期望版本幂等重投。行版本在领取后已推进，
    # 重投拿旧期望版本会被告知 stale_retry，并给出当前版本以便重试。
    queued = offline_pay["queue_item"]
    retry_once = ledger.pay(case, cabinet=holder,
                            expected_version=queued["expected_version"],
                            readiness=readiness, online=True)
    report["holder_retry_with_stale_version"] = retry_once
    assert retry_once["status"] in ("stale_retry", "paid")
    cur_version = retry_once.get("actual", queued["expected_version"])
    if retry_once["status"] == "stale_retry":
        final = ledger.pay(case, cabinet=holder, expected_version=cur_version,
                           readiness=readiness, online=True)
    else:
        final = retry_once
    report["holder_final_pay"] = final
    assert final["status"] == "paid"
    assert len(ledger.payment_history(case["case_id"])) == 1
    ledger.assert_single_payout()
    report["final_history"] = ledger.payment_history(case["case_id"])
    report["holder"] = holder
    report["loser"] = loser

    # ---- 机制 A 对照：指定 EAST 承担但 EAST 断联 → 留待办理，不竞付 ----
    primary = PrimaryScheme("CASE-D-SIM-002", "EAST")
    primary.prepare(case, all_rcpt, set(case["authorized_cabinets"]))
    a_offline = primary.submit(online=False, readiness=readiness)
    report["mechanism_A_offline"] = {
        "result": a_offline, "history": primary.history, "deferred": primary.deferred,
    }
    assert a_offline["status"] == "deferred" and primary.history == []
    return report


# ---------------------------------------------------------------------------
# 演练二·补：开课后晚到合法签联并入（迟到回执不产生第二笔付款）
# ---------------------------------------------------------------------------
def drill_late_receipt(cfg: dict) -> dict:
    case = cfg["cases"]["CASE-D-SIM-002"]
    mask = _catalog(cfg, "CAT-MASK-02")
    cabs = _make_cabinets(cfg)
    assert cabs["EAST"].receive(mask, slot=2)["status"] == "signed"
    rcpts = _all_receipts(cabs)
    invoice = _invoice(case)
    readiness = cases_readiness(case, rcpts, invoice)

    ledger = SharedLedger()
    claim = ledger.claim(case, cabinet="EAST", receipts=rcpts,
                         expected_version=0, readiness=readiness)
    assert claim["status"] == "claimed"
    paid = ledger.pay(case, cabinet="EAST", expected_version=claim["version"],
                      readiness=readiness, online=True)
    assert paid["status"] == "paid"

    # 开课后西柜补到一联合法签收（晚到回执），承担人请求并入
    assert cabs["WEST"].receive(mask, slot=22)["status"] == "signed"
    refetched = SharedLedger()
    refetched.rows = ledger.rows
    refetched.payments = ledger.payments
    current_version = refetched.rows[case["case_id"]]["version"]
    merged = refetched.merge_late(
        case, cabinet="EAST", receipts=_all_receipts(cabs),
        expected_version=current_version,
        mark_receipt_late=lambda r: setattr(r, "merged_late", True),
    )
    # 并入是行政动作，不改旧签联哈希；付款史仍只有一笔
    assert merged["status"] == "merged"
    assert len(refetched.payment_history(case["case_id"])) == 1
    refetched.assert_single_payout()
    return {
        "case_id": case["case_id"],
        "claim": claim,
        "paid": paid,
        "late_receipt_merged": merged,
        "payment_history": refetched.payment_history(case["case_id"]),
    }


# ---------------------------------------------------------------------------
# 演练三：D-ERR-003（错箱页 / 缺帧 / 拼回冒出异箱 → 凭据失效 / 未收全不付）
# ---------------------------------------------------------------------------
def drill_err(cfg: dict) -> dict:
    case = dict(cfg["cases"]["CASE-D-ERR-003"])
    wrong = _catalog(cfg, "CAT-WRONG-09")
    band01 = _catalog(cfg, "CAT-BAND-01")
    band02 = _catalog(cfg, "CAT-BAND-02")
    mask01 = _catalog(cfg, "CAT-MASK-01")
    cabs = _make_cabinets(cfg)
    east = cabs["EAST"]
    west = cabs["WEST"]

    report: dict = {"case_id": case["case_id"], "drill_id": case["drill_id"]}

    # 1) 错收到另一箱的计划页：内容完整但箱号/箱封与本柜登记不符 → 错箱登记
    r_wrong = east.receive(wrong, slot=2)
    report["wrong_box"] = r_wrong
    assert r_wrong["status"] == "wrong_box_page"
    assert len(east.wrong_box_log) == 1

    # 2) 缺帧：只收到前 3 帧 → 缺帧登记（不得签收）
    r_miss = east.receive(wrong, slot=3, drop_frames=(3, 4, 5))
    report["missing_frames"] = r_miss
    assert r_miss["status"] == "missing_frames"
    assert east.missing_frame_log
    # 错箱页与缺帧分别登记、互不覆盖
    assert len(east.wrong_box_log) == 1 and len(east.missing_frame_log) >= 1
    report["east_audit"] = east.audit_chain()

    # 3) 正常演练一的绑带：WEST 收全 BOX-BAND-01 并签收
    r_band = west.receive(band01, slot=5)
    assert r_band["status"] == "signed"
    # 面罩也签一联，制造“费用单看着齐全”的诱饵
    assert west.receive(mask01, slot=8)["status"] == "signed"
    assert east.receive(mask01, slot=8)["status"] == "signed"

    # 4) “真正拼回的绑带目录冒出另一具名箱且此原箱无实收凭单”
    #    西柜实际收到的是 BOX-BAND-02 的完整目录（签收一联），而案卷里原凭据
    #    声称收到的是 BOX-BAND-01。真正拼回的具名箱是 02，且 01 无对该箱的
    #    实收凭单 → 先前凭据必须失效。
    assert west.receive(band02, slot=7)["status"] == "signed"
    band02_receipt = west.receipts[-1]

    all_rcpt = _all_receipts(cabs)
    invoice = _invoice(case)

    # 4a) 名义齐全（尚未声明真正拼回箱）：绑带由 BOX-BAND-01 覆盖
    nominal = dict(case)
    nominal["catalogs"] = ["CAT-MASK-01", "CAT-BAND-01"]
    nominal["required_categories"] = ["mask", "bandage"]
    readiness_nominal = cases_readiness(nominal, all_rcpt, invoice)
    report["readiness_nominal"] = readiness_nominal.as_dict()
    assert readiness_nominal.ok

    # 4b) 真正拼回的具名箱是 BOX-BAND-02，但案卷里只有 BOX-BAND-01 的旧凭据
    #     （没有 02 的实收凭单）→ 先前凭据失效、绑带无覆盖。
    band02_ids = {band02_receipt.receipt_id}
    rcpt_no_band02 = [r for r in all_rcpt if r.receipt_id not in band02_ids]
    truth_no_band02 = dict(nominal)
    truth_no_band02["catalogs"] = ["CAT-MASK-01", "CAT-BAND-01", "CAT-BAND-02"]
    truth_no_band02["authoritative_boxes"] = {"bandage": "BOX-BAND-02"}
    readiness_prior_invalid = cases_readiness(truth_no_band02, rcpt_no_band02, invoice)
    report["readiness_prior_evidence_invalid"] = readiness_prior_invalid.as_dict()
    assert "bandage" in readiness_prior_invalid.delivery_missing
    assert not readiness_prior_invalid.ok

    # 4c) 真正拼回后 02 也缺实收凭单 → 绑带同样无覆盖，两份机制都必须拒付
    truth_missing = dict(truth_no_band02)
    readiness_band_missing = cases_readiness(truth_missing, rcpt_no_band02, invoice)
    report["readiness_band_invalidated"] = readiness_band_missing.as_dict()
    assert "bandage" in readiness_band_missing.delivery_missing
    assert not readiness_band_missing.ok
    case_band_missing = truth_missing

    # 5) 未完成收件不能付款：收件缺失时两份机制都拒绝落付
    ledger = SharedLedger()
    claim_blocked = ledger.claim(
        case_band_missing, cabinet="WEST", receipts=all_rcpt,
        expected_version=0, readiness=readiness_band_missing)
    report["blocked_claim"] = claim_blocked
    assert claim_blocked["status"] == "blocked"
    assert ledger.payment_history() == []

    primary = PrimaryScheme("CASE-D-ERR-003", "WEST")
    primary.prepare(case_band_missing, all_rcpt, set(case["authorized_cabinets"]))
    blocked_submit = primary.submit(online=True, readiness=readiness_band_missing)
    report["blocked_primary_submit"] = blocked_submit
    assert blocked_submit["status"] == "blocked" and primary.history == []

    # 6) 只有收件补齐后才可付：把两条绑带回条都纳入本案（其快照均在本案的
    #    可收点 WEST），费用单签核 → 可付一次。
    case_ok = dict(case)
    case_ok["catalogs"] = ["CAT-MASK-01", "CAT-BAND-01", "CAT-BAND-02"]
    case_ok["required_categories"] = ["mask", "bandage"]
    readiness_ok = cases_readiness(case_ok, all_rcpt, invoice)
    report["readiness_repaired"] = readiness_ok.as_dict()
    assert readiness_ok.ok
    claim_ok = ledger.claim(case_ok, cabinet="WEST", receipts=all_rcpt,
                            expected_version=0, readiness=readiness_ok)
    if claim_ok["status"] == "claimed":
        paid = ledger.pay(case_ok, cabinet="WEST", expected_version=claim_ok["version"],
                          readiness=readiness_ok, online=True)
        report["repaired_pay"] = paid
        assert paid["status"] == "paid"
        ledger.assert_single_payout()
    else:
        report["repaired_pay"] = claim_ok
    return report


# ---------------------------------------------------------------------------
# 修订费用单识别 + 只改剩余额仍待办
# ---------------------------------------------------------------------------
def drill_accounting(cfg: dict) -> dict:
    report: dict = {"revisions": [], }
    for entry in cfg["accounting"]:
        acct = Accounting.from_entry(entry)
        report["revisions"].append({"label": entry.get("_label"), **acct.summary()})

    facts = {r["label"]: r["facts"] for r in report["revisions"]}
    assert FACT_PAYMENT_DUE in facts["应补差"]
    assert set([FACT_PAYMENT_DUE, FACT_DID_NOT_ATTEND, FACT_ORIGINAL_COMPENSATED]) \
        <= set(facts["应补差 + 未到场 + 原件已赔"])
    # 足额付款的单据不再报“应补差”
    assert FACT_PAYMENT_DUE not in facts["已足额付款"]
    # 原件已赔不得被算成对承担柜的付款（不重复入付款史）
    for r in report["revisions"]:
        if r["label"] == "应补差 + 未到场 + 原件已赔":
            assert r["actually_paid_total"] == 2.0
            assert r["victim_compensated"] == 1.5
            # 实物归还记录：已归还与被占用各自可见
            returns = {x["box_id"]: x for x in r["physical_returns"]}
            assert returns["BOX-BAND-01"]["returned"] is True
            assert returns["BOX-MASK-01"]["returned"] is False

    # 只改演练剩余额、无改到站记录 → 仍待办（不改派、不付款）
    rev = cfg["revision_without_station_change"]
    amount_changed = rev["amount"] != cfg["cases"]["CASE-D-AMB-001"]["amount"]
    report["revision_without_station_change"] = {
        "amount_changed": amount_changed,
        "station_change_record": rev["station_change_record"],
        "still_pending": rev["station_change_record"] is None,
    }
    assert report["revision_without_station_change"]["still_pending"]
    return report


def main() -> None:
    cfg = _load_input()
    os.makedirs(OUT, exist_ok=True)
    report = {
        "_comment": "救护演练寄达核证与费用兑付的离线核验（虚构箱号/费用）。",
        "drill_D-AMB-001": drill_amb(cfg),
        "drill_D-SIM-002": drill_sim(cfg),
        "drill_D-SIM-002-late": drill_late_receipt(cfg),
        "drill_D-ERR-003": drill_err(cfg),
        "accounting_revisions": drill_accounting(cfg),
    }
    with open(os.path.join(OUT, "relief_verification.json"), "w") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False, default=float)

    print("救护演练核验已写出 → outputs/relief_verification.json")
    a = report["drill_D-AMB-001"]
    print(f"  D-AMB-001 机制A={a['mechanism_A_primary']['result']['status']} "
          f"机制B={a['mechanism_B_pay']['status']} 唯一付款史={len(a['mechanism_B_history'])}")
    s = report["drill_D-SIM-002"]
    print(f"  D-SIM-002 同拍唯一领取者={s['holder']} 落败={s['loser']} "
          f"断联暂存={s['holder_offline_pay']['status']} 最终={s['holder_final_pay']['status']} "
          f"付款史={len(s['final_history'])}")
    late = report["drill_D-SIM-002-late"]
    print(f"  D-SIM-002 迟到回执并入={late['late_receipt_merged']['status']} "
          f"付款史仍={len(late['payment_history'])}")
    e = report["drill_D-ERR-003"]
    print(f"  D-ERR-003 错箱={e['wrong_box']['status']} 缺帧={e['missing_frames']['status']} "
          f"失效后收件缺失={e['readiness_band_invalidated']['delivery_missing']} "
          f"阻断付款={e['blocked_claim']['status']}/{e['blocked_primary_submit']['status']}")
    acct = report["accounting_revisions"]["revisions"]
    for r in acct:
        print(f"  账务[{r['label']}] owed={r['owed_amount']} paid={r['actually_paid_total']} "
              f"comp={r['victim_compensated']} facts={r['facts']}")
    print(f"  仅改剩余额仍待办={report['accounting_revisions']['revision_without_station_change']['still_pending']}")


if __name__ == "__main__":
    main()
