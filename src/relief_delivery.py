"""救护演练寄达核证：分片目录、柜签收链、错箱/缺帧分级登记（离线教具）。

复用 ``framing`` 的 CRC32 分片、重组与 SHA256 摘要，但把语义换成本地救护演练：

  寄件目录  --规范化 JSON 字节--> 分片 --离线光路--> 柜重组
            --摘要核对--> 登记箱封比对--> 可认签收（签联）

只有同时满足
  1. 柜实际收到完整目录（全帧到齐、末帧在位）；
  2. 重组体 SHA256 与目录清单一致；
  3. 目录上的箱号/箱封与柜的登记簿对上；
才算一次可认签收。错收到另一箱的计划页（箱号/箱封不符）与缺帧
（帧不全）分别登记，互不覆盖；值班员可沿本站签联链回看确凿的目录字节。

实体箱在重寄/补成交付时沿用初始箱号：目录里的 ``box_id`` 是初始箱号，
签收证据始终记录该箱号，不会被时间窗或补寄改写。
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(__file__))

from framing import Frame, ReassemblyBuffer, crc32_hex, fragment, sha256_hex  # noqa: E402

# 目录分片大小刻意取小，使一份目录天然跨多帧，缺帧可被观察。
CATALOG_CHUNK = 24
CATALOG_STREAM = "relief_catalog"


def canonical_json_bytes(obj) -> bytes:
    """稳定、可复算的字节表示（摘要与签联哈希都以它为准）。"""
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def sha256_of(obj) -> str:
    return sha256_hex(canonical_json_bytes(obj))


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Catalog:
    catalog_id: str
    drill_id: str
    classroom: str
    box_id: str
    seal: str
    categories: Tuple[str, ...]
    window: Tuple[int, int]
    receiving_cabinets: Tuple[str, ...]
    allow_two_cabinets: bool
    payout_authorization: Tuple[str, ...]

    @staticmethod
    def from_dict(d: dict) -> "Catalog":
        return Catalog(
            catalog_id=d["catalog_id"],
            drill_id=d["drill_id"],
            classroom=d["classroom"],
            box_id=d["box_id"],
            seal=d["seal"],
            categories=tuple(d["categories"]),
            window=tuple(d["window"]),
            receiving_cabinets=tuple(d["receiving_cabinets"]),
            allow_two_cabinets=bool(d.get("allow_two_cabinets", False)),
            payout_authorization=tuple(d.get("payout_authorization", [])),
        )

    def to_dict(self) -> dict:
        return {
            "catalog_id": self.catalog_id,
            "drill_id": self.drill_id,
            "classroom": self.classroom,
            "box_id": self.box_id,
            "seal": self.seal,
            "categories": list(self.categories),
            "window": list(self.window),
            "receiving_cabinets": list(self.receiving_cabinets),
            "allow_two_cabinets": self.allow_two_cabinets,
            "payout_authorization": list(self.payout_authorization),
        }

    @property
    def digest(self) -> str:
        return sha256_of(self.to_dict())


def catalog_frames(catalog: Catalog, dst: str, chunk: int = CATALOG_CHUNK) -> List[Frame]:
    """把一份目录切成带 CRC 的帧（供离线光路分片接件）。"""
    frames = fragment(CATALOG_STREAM, canonical_json_bytes(catalog.to_dict()),
                      chunk, "DISPATCH", dst)
    for fr in frames:
        fr.crc = crc32_hex(fr.payload)
    return frames


# ---------------------------------------------------------------------------
# 签收联（Receipt）
# ---------------------------------------------------------------------------
def _receipt_core(r: "Receipt") -> dict:
    """参与签联哈希的不可变核心字段。

    ``merged_late`` 是事后并入的行政事实，不进入哈希，避免并入动作破坏旧签联。
    """
    return {
        "receipt_id": r.receipt_id,
        "cabinet": r.cabinet,
        "catalog_id": r.catalog_id,
        "drill_id": r.drill_id,
        "box_id": r.box_id,
        "seal": r.seal,
        "categories": list(r.categories),
        "catalog_digest": r.catalog_digest,
        "slot": r.slot,
        "on_time": r.on_time,
        "prev_receipt_sha256": r.prev_receipt_sha256,
    }


@dataclass
class Receipt:
    receipt_id: str
    cabinet: str
    catalog_id: str
    drill_id: str
    box_id: str
    seal: str
    categories: Tuple[str, ...]
    catalog_digest: str
    catalog_snapshot: dict
    slot: int
    on_time: bool
    merged_late: bool = False
    prev_receipt_sha256: str = ""
    receipt_sha256: str = ""

    def finalize_hash(self) -> None:
        self.receipt_sha256 = sha256_of(_receipt_core(self))

    def as_evidence(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "cabinet": self.cabinet,
            "catalog_id": self.catalog_id,
            "drill_id": self.drill_id,
            "box_id": self.box_id,
            "seal": self.seal,
            "categories": list(self.categories),
            "catalog_digest": self.catalog_digest,
            "slot": self.slot,
            "on_time": self.on_time,
            "merged_late": self.merged_late,
            "receipt_sha256": self.receipt_sha256,
        }


# ---------------------------------------------------------------------------
# 柜
# ---------------------------------------------------------------------------
@dataclass
class Cabinet:
    name: str
    register: Dict[str, str] = field(default_factory=dict)  # 箱号 -> 登记箱封
    receipts: List[Receipt] = field(default_factory=list)
    wrong_box_log: List[dict] = field(default_factory=list)
    missing_frame_log: List[dict] = field(default_factory=list)

    def _tail_hash(self) -> str:
        return self.receipts[-1].receipt_sha256 if self.receipts else ""

    def receive(
        self,
        catalog: Catalog,
        slot: int,
        registered_box: Optional[str] = None,
        drop_frames: Tuple[int, ...] = (),
    ) -> dict:
        """柜接收一份目录（可能缺帧、可能是另一箱的计划页）。"""
        frames = catalog_frames(catalog, self.name)
        drop = set(drop_frames)
        delivered = [fr for fr in frames if fr.seq not in drop]
        buf = ReassemblyBuffer(CATALOG_STREAM)
        for fr in delivered:
            buf.push(fr)

        if not buf.is_complete():
            total = max((fr.seq for fr in frames), default=-1) + 1
            missing = [i for i in range(total) if i not in buf.chunks]
            entry = {
                "cabinet": self.name,
                "catalog_id": catalog.catalog_id,
                "box_id": catalog.box_id,
                "slot": slot,
                "kind": "missing_frames",
                "missing_seqs": missing,
                "arrived": sorted(buf.chunks),
                "expected_total": total,
                "crc_failures": buf.crc_failures,
            }
            self.missing_frame_log.append(entry)
            return {"status": "missing_frames", "log": entry}

        blob = buf.reassemble()
        digest = sha256_hex(blob)
        if digest != catalog.digest:
            # 完整但摘要不符：同样不能作为该箱计划页，按错页登记。
            entry = {
                "cabinet": self.name,
                "catalog_id": catalog.catalog_id,
                "box_id": catalog.box_id,
                "slot": slot,
                "kind": "wrong_box_page",
                "reason": "重组体摘要与目录清单不符",
                "received_digest": digest,
                "expected_digest": catalog.digest,
            }
            self.wrong_box_log.append(entry)
            return {"status": "wrong_box_page", "log": entry}

        lookup_box = registered_box if registered_box is not None else catalog.box_id
        registered_seal = self.register.get(lookup_box)
        box_known = lookup_box in self.register
        if lookup_box != catalog.box_id or registered_seal != catalog.seal:
            if not box_known:
                reason = "本柜登记簿未登记该箱"
            elif registered_seal != catalog.seal:
                reason = "箱号在册但登记箱封与目录不符"
            else:
                reason = "目录箱号与本柜应签收的箱不一致"
            entry = {
                "cabinet": self.name,
                "catalog_id": catalog.catalog_id,
                "box_id": catalog.box_id,
                "slot": slot,
                "kind": "wrong_box_page",
                "reason": reason,
                "received_box_id": catalog.box_id,
                "received_seal": catalog.seal,
                "register_lookup_box": lookup_box,
                "register_box_known": box_known,
                "registered_seal": registered_seal,
                "received_digest": digest,
            }
            self.wrong_box_log.append(entry)
            return {"status": "wrong_box_page", "log": entry}

        receipt = Receipt(
            receipt_id=f"RCPT-{self.name}-{len(self.receipts) + 1:03d}",
            cabinet=self.name,
            catalog_id=catalog.catalog_id,
            drill_id=catalog.drill_id,
            box_id=catalog.box_id,
            seal=catalog.seal,
            categories=catalog.categories,
            catalog_digest=digest,
            catalog_snapshot=catalog.to_dict(),
            slot=slot,
            on_time=slot <= catalog.window[1],
            prev_receipt_sha256=self._tail_hash(),
        )
        receipt.finalize_hash()
        self.receipts.append(receipt)
        return {"status": "signed", "receipt": receipt}

    # ---------- 值班员回看：签联链审计 ----------
    def audit_chain(self) -> dict:
        problems: List[str] = []
        evidence: List[dict] = []
        prev = ""
        for r in self.receipts:
            if r.prev_receipt_sha256 != prev:
                problems.append(f"{r.receipt_id}: 签联前序哈希断链")
            if sha256_of(_receipt_core(r)) != r.receipt_sha256:
                problems.append(f"{r.receipt_id}: 签联自身哈希不符")
            recomputed = sha256_of(r.catalog_snapshot)
            if recomputed != r.catalog_digest:
                problems.append(f"{r.receipt_id}: 回看的目录摘要无法复算")
            evidence.append(
                {
                    **r.as_evidence(),
                    "catalog_replay_digest": recomputed,
                    "catalog_snapshot": r.catalog_snapshot,
                }
            )
            prev = r.receipt_sha256
        return {
            "cabinet": self.name,
            "ok": not problems,
            "problems": problems,
            "receipt_count": len(self.receipts),
            "evidence": evidence,
            "wrong_box_pages": list(self.wrong_box_log),
            "missing_frames": list(self.missing_frame_log),
        }
