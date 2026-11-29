"""規劃複製方式與目標碟的分割配置。"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field

from .disks import GPT_BASIC, Disk, read_table
from .ntfs import NtfsInfo
from .util import align_down, human

MiB = 1024 * 1024
LEVEL_TEXT = {"A": "A 位元相同", "B": "B 檔案系統相同", "C": "C 檔案內容相同"}
METHOD_TEXT = {1: "方式 1  整碟磁區複製", 2: "方式 2  已用區塊複製", 3: "方式 3  檔案層級複製"}
METHOD_LEVEL = {1: "A", 2: "B", 3: "C"}


@dataclass
class PartPlan:
    number: int
    src_path: str
    src_start: int        # 以磁區（邏輯磁區）為單位
    src_size: int
    start: int
    size: int
    type: str
    uuid: str | None
    name: str | None
    attrs: str | None
    bootable: bool
    fstype: str | None
    role: str
    action: str           # ntfsclone | raw | wim
    is_windows: bool = False

    @property
    def moved(self) -> bool:
        return self.start != self.src_start

    @property
    def grows(self) -> bool:
        return self.size > self.src_size


@dataclass
class MethodOption:
    method: int
    ok: bool
    reason: str = ""

    @property
    def level(self) -> str:
        return METHOD_LEVEL[self.method]

    def text(self) -> str:
        return f"{METHOD_TEXT[self.method]}  [{LEVEL_TEXT[self.level]}]"


@dataclass
class Plan:
    method: int
    source: Disk
    target: Disk
    table: dict
    sector: int
    parts: list[PartPlan] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    ntfs_infos: dict = field(default_factory=dict)

    @property
    def label(self) -> str:
        return self.table["label"]

    @property
    def level(self) -> str:
        return METHOD_LEVEL[self.method]

    @property
    def copy_bytes(self) -> int:
        """預估要搬的資料量（給進度和時間估算用）。"""
        if self.method == 1:
            return self.source.size
        return sum(p.src_size * self.sector for p in self.parts)


@dataclass
class Analysis:
    """來源碟分析結果。"""
    source: Disk
    table: dict
    ntfs: dict[str, NtfsInfo]     # 分割區路徑 → NTFS 資訊
    windows_part: str | None
    problems: list[str]

    @property
    def windows_info(self) -> NtfsInfo | None:
        return self.ntfs.get(self.windows_part or "")


def _gpt_tail(sector: int) -> int:
    return 1 + math.ceil(128 * 128 / sector)


def _node_number(node: str) -> int:
    import re
    m = re.search(r"(\d+)$", node)
    return int(m.group(1)) if m else 0


def pick_windows_partition(source: Disk, ntfs: dict[str, NtfsInfo]) -> str | None:
    wins = [p for p in source.partitions if ntfs.get(p.path) and ntfs[p.path].is_windows]
    if wins:
        return max(wins, key=lambda p: p.size).path
    cands = [p for p in source.partitions if p.fstype == "ntfs"
             and (p.parttype in (GPT_BASIC, "0x7") or p.parttype is None)]
    return max(cands, key=lambda p: p.size).path if cands else None


def build_layout(an: Analysis, target: Disk) -> tuple[list[PartPlan], int]:
    """回傳（分割配置, Windows 分割區新的大小）。C: 前面的分割區位置不變，
    C: 後面的分割區搬到碟尾，C: 吃掉中間所有空間。"""
    tab = an.table
    ss = int(tab.get("sectorsize", 512))
    align = MiB // ss
    tsec = target.size // ss
    if tab["label"] == "gpt":
        last_usable = tsec - _gpt_tail(ss) - 1
    else:
        last_usable = min(tsec, 2**32) - 1
    by_path = {p.path: p for p in an.source.partitions}
    entries = sorted(tab.get("partitions", []), key=lambda e: e["start"])
    win = an.windows_part
    win_entry = next(e for e in entries if e["node"] == win)
    after = [e for e in entries if e["start"] > win_entry["start"]]

    new_start: dict[str, int] = {}
    cursor = last_usable + 1
    for e in reversed(after):
        start = align_down(cursor - e["size"], align)
        new_start[e["node"]] = start
        cursor = start
    win_size = cursor - win_entry["start"]
    if win_size % align and win_size > align:
        win_size = align_down(win_size, align)

    out = []
    for e in entries:
        part = by_path.get(e["node"])
        fstype = part.fstype if part else None
        if e["node"] == win:
            start, size = e["start"], win_size
        else:
            start, size = new_start.get(e["node"], e["start"]), e["size"]
        action = "ntfsclone" if fstype == "ntfs" else "raw"
        out.append(PartPlan(
            number=_node_number(e["node"]), src_path=e["node"], src_start=e["start"],
            src_size=e["size"], start=start, size=size, type=str(e.get("type", "")),
            uuid=e.get("uuid"), name=e.get("name"), attrs=e.get("attrs"),
            bootable=bool(e.get("bootable")), fstype=fstype,
            role=part.role() if part else "?", action=action, is_windows=e["node"] == win,
        ))
    return out, win_size


def min_target_bytes(an: Analysis, method: int) -> int:
    """要用某方式複製，目標碟至少要多大。"""
    tab = an.table
    ss = int(tab.get("sectorsize", 512))
    if method == 1:
        return an.source.size
    entries = tab.get("partitions", [])
    win_entry = next(e for e in entries if e["node"] == an.windows_part)
    before_end = win_entry["start"]
    others = sum(e["size"] for e in entries if e["start"] > win_entry["start"])
    tail = _gpt_tail(ss) + 1 if tab["label"] == "gpt" else 1
    if method == 2:
        need_win = win_entry["size"]
    else:
        info = an.windows_info
        need_win = method3_min_win_bytes(info) // ss if info else win_entry["size"]
    align = MiB // ss
    n_after = sum(1 for e in entries if e["start"] > win_entry["start"])
    return (before_end + need_win + others + tail + align * (n_after + 1)) * ss


def method3_min_win_bytes(info: NtfsInfo) -> int:
    """檔案層級複製時 C: 至少要多大：已用空間 ×1.1 再加 1 GiB 餘裕。"""
    margin = int(os.environ.get("ARCHIE_M3_MARGIN_MB", "1024")) * MiB  # 測試時可調小
    return int(max(info.used, info.min_size) * 1.1) + margin


def evaluate(an: Analysis, target: Disk) -> list[MethodOption]:
    opts: list[MethodOption] = []
    tab = an.table
    ss = int(tab.get("sectorsize", 512))
    _, win_size = build_layout(an, target)
    win_entry = next(e for e in tab["partitions"] if e["node"] == an.windows_part)

    # 方式 2（預設）
    ok2 = win_size >= win_entry["size"]
    opts.append(MethodOption(2, ok2, "" if ok2 else
                             f"目標碟太小，至少要 {human(min_target_bytes(an, 2))}"))
    # 方式 1
    ok1 = target.size >= an.source.size
    opts.append(MethodOption(1, ok1, "" if ok1 else
                             f"目標碟必須 ≥ 來源整顆碟（{human(an.source.size)}）"))
    # 方式 3：只有方式 2 不行時才提供
    if not ok2:
        info = an.windows_info
        if tab["label"] != "gpt":
            opts.append(MethodOption(3, False, "檔案層級複製只支援 GPT / UEFI 開機碟"))
        elif info is None:
            opts.append(MethodOption(3, False, "無法分析 Windows 分割區"))
        else:
            ok3 = win_size * ss >= method3_min_win_bytes(info)
            opts.append(MethodOption(3, ok3, "" if ok3 else
                                     f"目標碟太小，至少要 {human(min_target_bytes(an, 3))}"))
    return opts


def make_plan(an: Analysis, target: Disk, method: int) -> Plan:
    tab = an.table
    ss = int(tab.get("sectorsize", 512))
    plan = Plan(method=method, source=an.source, target=target, table=tab, sector=ss,
                ntfs_infos=an.ntfs)
    if method == 1:
        plan.parts, _ = build_layout(an, an.source)  # 只為了顯示；方式 1 位置完全不變
        for p in plan.parts:
            p.start, p.size = p.src_start, p.src_size
    else:
        plan.parts, _ = build_layout(an, target)
        if method == 3:
            for p in plan.parts:
                if p.is_windows:
                    p.action = "wim"
    # 提醒
    win = next((p for p in plan.parts if p.is_windows), None)
    if win and win.src_start % (MiB // ss):
        plan.warnings.append("來源分割區沒有對齊 1 MB（舊系統），SSD 效能可能較差；第一版不自動重新對齊")
    if plan.label == "dos" and any(p.moved for p in plan.parts):
        plan.warnings.append("MBR 碟的復原分割區位置改變，Windows 復原環境可能需要在 Windows 執行 reagentc 重新設定")
    if tab["label"] == "dos" and target.size > 2**32 * ss:
        plan.warnings.append("MBR 分割表最多只能使用 2 TB，超過的空間不會被使用")
    info = an.windows_info
    if info and info.is_windows and target.kind == "NVMe SSD" and not info.has_nvme_driver:
        plan.warnings.append("來源 Windows 沒有 NVMe 驅動（可能是 Windows 7），複製到 NVMe 會無法開機（藍畫面）")
    if method == 2 and win and win.grows:
        plan.warnings.append("C: 擴大後，第一次開機 Windows 可能會先執行一次磁碟檢查，屬正常現象")
    if method == 3:
        plan.warnings.append("檔案層級複製不是完全相同：系統還原點會遺失、搜尋索引會重建、EFS 加密檔可能無法複製")
    return plan


def sfdisk_script(plan: Plan, target_path: str) -> str:
    tab = plan.table
    lines = [f"label: {tab['label']}"]
    if tab.get("id"):
        lines.append(f"label-id: {tab['id']}")
    lines.append("unit: sectors")
    if tab["label"] == "gpt" and tab.get("firstlba"):
        lines.append(f"first-lba: {tab['firstlba']}")
    lines.append(f"sector-size: {plan.sector}")
    lines.append("")
    sep = "p" if target_path[-1].isdigit() else ""
    for p in plan.parts:
        fields = [f"start={p.start}", f"size={p.size}", f"type={p.type}"]
        if tab["label"] == "gpt":
            if p.uuid:
                fields.append(f"uuid={p.uuid}")
            if p.name:
                fields.append('name="' + p.name.replace('"', "'") + '"')
            if p.attrs:
                fields.append(f'attrs="{p.attrs}"')
        elif p.bootable:
            fields.append("bootable")
        lines.append(f"{target_path}{sep}{p.number} : " + ", ".join(fields))
    return "\n".join(lines) + "\n"


def target_part_path(target_path: str, number: int) -> str:
    sep = "p" if target_path[-1].isdigit() else ""
    return f"{target_path}{sep}{number}"


def load_table(source: Disk) -> dict:
    return read_table(source.path)
