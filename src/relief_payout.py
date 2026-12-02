"""救护演练费用兑付：账务事实归一 + 唯一兑付资格 + 付款史（离线教具）。

账务口径（题目“财务点”的三类事实）：
  owed_amount            本应由补偿额度承担的总额（两个合格柜不翻倍）
  actually_paid_total    确已付给承担柜的总额（真付款，不是承诺）
  victim_compensated     原件已赔金额（赔付给受损方，不重复入承担柜付款史）
  did_not_attend         未到场（不构成兑付与付款）
  revision claims        「应补差」/「未到场」/「原件已赔」三种账务事实

兑付资格两种机制（互斥，任选其一）：
  A. primary                                —— 指定一柜承担；其他确签回条供它收集；
     primary 断联则留待办理，各柜无需竞付。
  B. shared_ledger                          —— 实际收到其中一件且具该案兑付权的柜，
     到共享兑付簿以 CAS 领取唯一兑付资格；现场换柜自由；开课后可并入晚到合法签联；
     需访问兑付簿，断联只能暂存（下线队列）。

唯一兑付保证：assert_single_payout() 断言每案实际付款至多一笔。
未完成收件与费用单签核一律不能付款（见 ``Readiness`` 与 ``pay``）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

# 允许出现的账务事实（交修订现场费用单时识别）
FACT_PAYMENT_DUE = "shortfall_due"       # 尚应补差
FACT_DID_NOT_ATTEND = "did_not_attend"   # 未到场
FACT_ORIGINAL_COMPENSATED = "original_compensated"  # 原件已赔


# ---------------------------------------------------------------------------
# 账务事实归一
# ---------------------------------------------------------------------------
def _round2(x: float) -> float:
    return round(float(x) + 1e-9, 2)


@dataclass
class Accounting:
    """由一次财务点输入归纳出的账务事实。"""

    drill_id: str
    owed_amount: float = 0.0
    actually_paid_total: float = 0.0
    victim_compensated: float = 0.0
    did_not_attend: bool = False
    payer: Optional[str] = None
    paid_receipt_ids: List[str] = field(default_factory=list)
    physical_returns: List[dict] = field(default_factory=list)

    @staticmethod
    def from_entry(entry: dict) -> "Accounting":
        obligations = entry.get("obligations", [])
        owed = sum(o["amount"] for o in obligations) if obligations else entry.get("budget", 0.0)
        payments = entry.get("payments", [])
        paid = sum(p["amount"] for p in payments)
        events = entry.get("events", [])
        comp = sum(e["amount"] for e in events if e["type"] == "compensated")
        return Accounting(
            drill_id=entry["drill_id"],
            owed_amount=_round2(owed),
            actually_paid_total=_round2(paid),
            victim_compensated=_round2(comp),
            did_not_attend=any(e["type"] == "did_not_attend" for e in events),
            payer=(payments[0]["cabinet"] if payments else None),
            paid_receipt_ids=[p["receipt_id"] for p in payments],
            physical_returns=list(entry.get("returns", [])),
        )

    def facts(self) -> List[str]:
        """交修订现场费用单时须能识别的账务事实。"""
        facts: List[str] = []
        shortfall = _round2(self.owed_amount - self.actually_paid_total)
        if shortfall > 1e-9:
            facts.append(FACT_PAYMENT_DUE)
        if self.did_not_attend:
            facts.append(FACT_DID_NOT_ATTEND)
        if self.victim_compensated > 1e-9:
            facts.append(FACT_ORIGINAL_COMPENSATED)
        return facts

    def summary(self) -> dict:
        return {
            "drill_id": self.drill_id,
            "owed_amount": self.owed_amount,
            "actually_paid_total": self.actually_paid_total,
            "victim_compensated": self.victim_compensated,
            "shortfall": _round2(self.owed_amount - self.actually_paid_total),
            "did_not_attend": self.did_not_attend,
            "payer": self.payer,
            "paid_receipt_ids": self.paid_receipt_ids,
            "physical_returns": list(self.physical_returns),
            "facts": self.facts(),
        }


# ---------------------------------------------------------------------------
# 兑付启用门禁
# ---------------------------------------------------------------------------
@dataclass
class Readiness:
    """未完成收件与费用单签核都不能付款。"""

    delivery_complete: List[str]
    delivery_missing: List[str]
    invoice_signed: bool
    invoice_issues: List[str]

    @property
    def ok(self) -> bool:
        return not self.delivery_missing and self.invoice_signed and not self.invoice_issues

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "delivery_complete": sorted(self.delivery_complete),
            "delivery_missing": sorted(self.delivery_missing),
            "invoice_signed": self.invoice_signed,
            "invoice_issues": list(self.invoice_issues),
        }


def coverage_map(case: dict, receipts: List["object"]) -> Dict[str, Set[str]]:
    """按回条计算各耗材类别由哪些柜实际收全。

    类别、箱号与可收点一律取回条自身的目录快照（而不是按 catalog_id 重新查
    案件），并逐条核对：
      - 收件柜在该目录声明的 ``receiving_cabinets`` 内；
      - 该目录确实属于本案（``_effective_receipts`` 已按 catalog 归属剔除）；
      - 若案件就其类别声明了 ``authoritative_boxes``（真正拼回后的具名箱），
        回条箱号必须与之相符。
    这样“拼回的目录冒出另一具名箱、且原箱无实收凭单”时，原箱凭据自动失效，
    不会被新箱号悄悄续命。
    """
    authoritative = case.get("authoritative_boxes", {})
    coverage: Dict[str, Set[str]] = {}
    for r in receipts:
        snap = r.catalog_snapshot
        allowed_points = set(snap.get("receiving_cabinets", []))
        if r.cabinet not in allowed_points:
            continue
        for cat in r.categories:
            truth_box = authoritative.get(cat)
            if truth_box is not None and r.box_id != truth_box:
                continue  # 原箱无实收凭单：箱号与真正拼回的具名箱不符
            coverage.setdefault(cat, set()).add(r.cabinet)
    return coverage


def _catalog_id_of(c) -> str:
    """案件目录既可能是 id 字符串，也可能是目录对象/字典。"""
    if isinstance(c, str):
        return c
    if isinstance(c, dict):
        return c["catalog_id"]
    return c.catalog_id


def _effective_receipts(case: dict, receipts: List["object"]) -> List["object"]:
    """剔除不属于本案目录或已被“原箱无实收凭单”判无效的签联。

    判无效有两条途径：
      1. ``invalidated_receipt_ids`` 显式黑名单；
      2. 回条所属目录不在本案当前目录集内（真正拼回的目录替换了旧目录）。
    箱号级校验（``authoritative_boxes``）在 ``coverage_map`` 内按类别执行，
    以便一张回条覆盖多类别时只影响不匹配的类别。
    """
    invalid: Set[str] = set()
    for inv in case.get("invalidated_receipt_ids", []):
        if isinstance(inv, dict):
            invalid.add(inv["receipt_id"])
        else:
            invalid.add(inv)
    valid_catalogs = {_catalog_id_of(c) for c in case["catalogs"]}
    out = []
    for r in receipts:
        if r.receipt_id in invalid:
            continue
        if valid_catalogs and r.catalog_id not in valid_catalogs:
            continue
        out.append(r)
    return out


def cases_readiness(
    case: dict, receipts: List["object"], invoice: dict
) -> Readiness:
    """把收件覆盖 + 费用单签核换算成兑付启用结论。"""
    eff = _effective_receipts(case, receipts)
    coverage = coverage_map(case, eff)
    required: List[str] = sorted(
        {cat for cat in case.get("required_categories", [])}
    )
    complete = [c for c in required if coverage.get(c, set())]
    missing = [c for c in required if not coverage.get(c, set())]

    issues: List[str] = []
    if not invoice.get("signed"):
        issues.append("费用单未签核")
    if invoice.get("case_id") != case.get("case_id"):
        issues.append("费用单与本案不对应")
    total_invoice = invoice.get("total_amount")
    if total_invoice is None and invoice.get("amounts"):
        total_invoice = sum(invoice["amounts"].values())
    if total_invoice is None or abs(float(total_invoice) - float(case.get("amount", 0))) > 1e-9:
        issues.append(
            f"费用单金额 {total_invoice} 与案件额度 {case.get('amount')} 不符"
        )
    return Readiness(complete, missing, bool(invoice.get("signed")), issues)


# ---------------------------------------------------------------------------
# 机制 A：指定主责柜
# ---------------------------------------------------------------------------
@dataclass
class PrimaryScheme:
    """指定承担柜；其他确签回条供其收集；断联留待办理、不竞付。"""

    case_id: str
    primary: str
    drill_id: str = ""
    amount: float = 0.0
    payer: Optional[str] = None
    status: str = "open"          # open / paid
    deferred: bool = False
    defer_reason: Optional[str] = None   # primary_offline / did_not_receive_in_window
    payment: Optional[dict] = None
    collection: List[str] = field(default_factory=list)  # 供主责收集的回条
    history: List[dict] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def prepare(self, case: dict, receipts: List["object"], allowed: Set[str]) -> None:
        self.drill_id = case["drill_id"]
        self.amount = case["amount"]
        eff = _effective_receipts(case, receipts)
        # 谁可实际收款：具兑付权、在线、且确有该案签联之一
        eligible = {r.cabinet for r in eff if r.cabinet in allowed}
        if self.primary not in eligible:
            self.notes.append(
                f"指定承担柜 {self.primary} 无该案有效签联或不具权限：拒绝指定"
            )
            return
        self.collection = [r.receipt_id for r in eff if r.cabinet != self.primary]
        # 错过送达窗口的签联仍可收集，但若主责未按期收到则留待办理
        primary_receipts = [r for r in eff if r.cabinet == self.primary]
        if not any(r.on_time for r in primary_receipts):
            self.deferred = True
            self.defer_reason = "did_not_receive_in_window"
            self.notes.append("承担柜未在送达窗口内收件，留待办理（不触发其他柜竞付）")

    def submit(self, *, online: bool, readiness: Readiness) -> dict:
        """提交付款；断联则留待办理。

        断联只置一个可恢复的 ``primary_offline`` 理由；恢复后即可继续付款。
        “未按期收到”是实质待办，不因重新上线而消失，需先补齐收件。
        """
        if self.status == "paid":
            return {"status": "already_paid", "payment": self.payment}
        if not readiness.ok:
            return {"status": "blocked", "readiness": readiness.as_dict()}
        if not online:
            self.deferred = True
            self.defer_reason = "primary_offline"
            self.notes.append("承担柜断联：付款留待办理")
            return {"status": "deferred", "reason": "primary_offline"}
        if self.defer_reason == "did_not_receive_in_window":
            return {"status": "deferred", "reason": "did_not_receive_in_window"}
        # 恢复上线：解除断联待办
        self.deferred = False
        self.defer_reason = None
        self.payer = self.primary
        self.payment = {
            "case_id": self.case_id,
            "drill_id": self.drill_id,
            "cabinet": self.primary,
            "amount": self.amount,
            "channel": "primary",
            "collected_receipts": list(self.collection),
        }
        self.status = "paid"
        self.history.append(dict(self.payment))
        return {"status": "paid", "payment": self.payment}


# ---------------------------------------------------------------------------
# 机制 B：共享兑付簿（唯一资格）
# ---------------------------------------------------------------------------
@dataclass
class SharedLedger:
    """每案一行：唯一兑付资格。以期望版本号做 CAS，避免两柜同拍申报双兑。"""

    rows: Dict[str, dict] = field(default_factory=dict)
    payments: List[dict] = field(default_factory=list)
    deferred_queue: List[dict] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def _row(self, case: dict) -> dict:
        cid = case["case_id"]
        if cid not in self.rows:
            self.rows[cid] = {
                "case_id": cid,
                "drill_id": case["drill_id"],
                "holder": None,
                "version": 0,
                "paid": False,
                "payment": None,
                "merged_receipts": [],
                "authorized_cabinets": set(case.get("authorized_cabinets", [])),
            }
        return self.rows[cid]

    # ---- 领取资格 ----
    def claim(
        self,
        case: dict,
        *,
        cabinet: str,
        receipts: List["object"],
        expected_version: int,
        readiness: Readiness,
    ) -> dict:
        """柜以实际收到的合法签联 + 兑付权领取唯一资格（CAS）。"""
        row = self._row(case)
        eff = _effective_receipts(case, receipts)
        my = [r for r in eff if r.cabinet == cabinet]
        if not my:
            return {"status": "rejected", "reason": "no_receipt_for_case"}
        if cabinet not in row["authorized_cabinets"]:
            return {"status": "rejected", "reason": "not_authorized"}
        if row["paid"]:
            return {"status": "already_paid", "payment": row["payment"]}
        if row["holder"] is not None and row["holder"] != cabinet:
            return {"status": "rejected", "reason": f"held_by_{row['holder']}"}
        if not readiness.ok:
            return {"status": "blocked", "readiness": readiness.as_dict()}
        if expected_version != row["version"]:
            return {
                "status": "rejected",
                "reason": "cas_version_mismatch",
                "expected": expected_version,
                "actual": row["version"],
            }
        row["holder"] = cabinet
        row["version"] += 1
        row["merged_receipts"] = sorted({r.receipt_id for r in my})
        return {
            "status": "claimed",
            "cabinet": cabinet,
            "version": row["version"],
            "merged_receipts": row["merged_receipts"],
        }

    # ---- 并入晚到合法签联（开课后仍可） ----
    def merge_late(
        self,
        case: dict,
        *,
        cabinet: str,
        receipts: List["object"],
        expected_version: int,
        mark_receipt_late=None,
    ) -> dict:
        row = self._row(case)
        eff = _effective_receipts(case, receipts)
        my = [r for r in eff if r.cabinet == cabinet]
        if row["holder"] != cabinet:
            return {"status": "rejected", "reason": "not_holder"}
        if expected_version != row["version"]:
            return {"status": "rejected", "reason": "cas_version_mismatch"}
        # 承担柜可并入任何柜（含他柜）的晚到合法签联，只要仍在有效凭单内。
        candidate = eff
        new_ids = sorted({r.receipt_id for r in candidate} - set(row["merged_receipts"]))
        row["merged_receipts"] = sorted(
            set(row["merged_receipts"]) | {r.receipt_id for r in candidate})
        row["version"] += 1
        for r in candidate:
            if r.receipt_id in new_ids and mark_receipt_late is not None:
                mark_receipt_late(r)
        return {
            "status": "merged",
            "cabinet": cabinet,
            "version": row["version"],
            "added": new_ids,
            "merged_receipts": row["merged_receipts"],
        }

    # ---- 付款（唯一） ----
    def pay(
        self,
        case: dict,
        *,
        cabinet: str,
        expected_version: int,
        readiness: Readiness,
        online: bool = True,
    ) -> dict:
        row = self._row(case)
        if row["paid"]:
            return {"status": "already_paid", "payment": row["payment"]}
        if not readiness.ok:
            return {"status": "blocked", "readiness": readiness.as_dict()}
        if row["holder"] != cabinet:
            return {"status": "rejected", "reason": f"not_holder:{row['holder']}"}
        if not online:
            # 断联：只能暂存，不落付
            item = {
                "case_id": case["case_id"],
                "cabinet": cabinet,
                "reason": "ledger_unreachable",
                "expected_version": expected_version,
            }
            self.deferred_queue.append(item)
            return {"status": "queued", "queue_item": item}
        # 已落付时无论版本新旧都幂等返回原付款（恢复后重投不得再产生第二笔）。
        if row["paid"]:
            return {"status": "already_paid", "payment": row["payment"]}
        if expected_version != row["version"]:
            return {
                "status": "stale_retry",
                "expected": expected_version,
                "actual": row["version"],
            }
        payment = {
            "case_id": case["case_id"],
            "drill_id": case["drill_id"],
            "cabinet": cabinet,
            "amount": case["amount"],
            "channel": "shared_ledger",
            "merged_receipts": list(row["merged_receipts"]),
            "version": row["version"],
        }
        row["paid"] = True
        row["payment"] = payment
        row["version"] += 1
        self.payments.append(payment)
        return {"status": "paid", "payment": payment}

    # ---- 付款史与唯一性核验 ----
    def payment_history(self, case_id: Optional[str] = None) -> List[dict]:
        items = self.payments
        if case_id is not None:
            items = [p for p in self.payments if p["case_id"] == case_id]
        return [dict(p) for p in items]

    def assert_single_payout(self) -> None:
        seen: Dict[str, int] = {}
        for p in self.payments:
            seen[p["case_id"]] = seen.get(p["case_id"], 0) + 1
        dup = {k: v for k, v in seen.items() if v > 1}
        assert not dup, f"重复兑付违反唯一性: {dup}"

