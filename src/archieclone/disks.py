"""偵測系統上的硬碟、分割區、連接方式與各種相容性問題。"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .util import human, run

ALLOW_LOOP = os.environ.get("ARCHIE_ALLOW_LOOP") == "1"  # 只供測試用

# GPT 分割區類型
GPT_EFI = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
GPT_MSR = "e3c9e316-0b5c-4db8-817d-f92df00215ae"
GPT_BASIC = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
GPT_RECOVERY = "de94bba4-06d1-4d40-a16a-bfd50179d6ac"
GPT_LDM_META = "5808c8aa-7e8f-42e0-85d2-e1e90434cfb3"
GPT_LDM_DATA = "af9b60a0-1431-4f62-bc68-3311714a69ad"
GPT_STORAGE_SPACES = "e75caf8f-f680-4cee-afa3-b001e56efc2d"

# 可能有硬體加密的外接盒（WD 的自帶加密款）
_ENCRYPTING_MODELS = re.compile(r"MY ?BOOK|MY ?PASSPORT", re.I)
# 可能是 USB 焊死、無法拆出的一體式外接碟
_INTEGRATED_MODELS = re.compile(
    r"PASSPORT|ELEMENTS|EXPANSION|BACKUP ?(PLUS|\+)|ONE ?TOUCH|PORTABLE|CANVIO|"
    r"\bT[579]\b|EXTREME|SLIM|RUGGED", re.I)


@dataclass
class Partition:
    path: str
    name: str
    number: int
    size: int            # bytes
    start: int           # 以 512 bytes 為單位（sysfs 的單位）
    fstype: str | None
    label: str | None
    parttype: str | None
    partuuid: str | None
    mountpoints: list[str]
    holders: list[str] = field(default_factory=list)

    @property
    def mounted(self) -> bool:
        """使用中：已掛載、swap 啟用中，或被其他裝置佔用。"""
        return bool(self.mountpoints) or bool(self.holders)

    def role(self) -> str:
        t = (self.parttype or "").lower()
        if t == GPT_EFI or t == "0xef":
            return "EFI"
        if t == GPT_MSR:
            return "MSR"
        if t == GPT_RECOVERY or t == "0x27":
            return "復原"
        if self.fstype == "ntfs":
            return self.label or "NTFS"
        return self.fstype or "未知"


@dataclass
class Disk:
    path: str
    name: str
    size: int
    model: str
    serial: str
    vendor: str
    tran: str
    rotational: bool
    log_sec: int
    phy_sec: int
    discard: bool
    pttype: str | None
    ptuuid: str | None
    majmin: str
    partitions: list[Partition] = field(default_factory=list)
    fstype: str | None = None
    is_boot_medium: bool = False
    usb_speed: int | None = None   # Mbps
    holders: list[str] = field(default_factory=list)

    # ── 顯示 ──
    @property
    def serial_tail(self) -> str:
        s = re.sub(r"[^0-9A-Za-z]", "", self.serial or "")
        return s[-4:].upper() if len(s) >= 4 else ""

    @property
    def confirm_token(self) -> str:
        """開始複製前要輸入的確認字。沒有序號時改輸入 ERASE。"""
        return self.serial_tail or "ERASE"

    @property
    def is_usb(self) -> bool:
        return self.tran == "usb"

    @property
    def kind(self) -> str:
        if self.tran == "nvme" or self.name.startswith("nvme"):
            return "NVMe SSD"
        if self.name.startswith("mmcblk"):
            return "eMMC"
        if self.name.startswith("loop"):
            return "虛擬磁碟"
        media = "HDD" if self.rotational else "SSD"
        if self.is_usb:
            return f"USB 外接（{media}）"
        return f"SATA {media}" if self.tran in ("sata", "ata", "") else f"{self.tran.upper()} {media}"

    @property
    def mounted(self) -> bool:
        return bool(self.holders) or any(p.mounted for p in self.partitions)

    def title(self) -> str:
        sn = f"S/N …{self.serial_tail}" if self.serial_tail else "S/N 無"
        model = self.model or "未知型號"
        if self.is_usb and self.vendor:
            model = f"{self.vendor.strip()} {model}"
        return f"{self.path}  {model}  {human(self.size)}  {sn}  [{self.kind}]"

    def usb_label(self) -> str:
        if not self.usb_speed:
            return "USB"
        return {12: "USB 1.1", 480: "USB 2.0", 5000: "USB 3.2 Gen1", 10000: "USB 3.2 Gen2",
                20000: "USB 3.2 Gen2x2"}.get(self.usb_speed, f"USB {self.usb_speed} Mbps")

    def notices(self) -> list[str]:
        """一般提醒（不阻擋）。"""
        out = []
        if self.is_usb:
            if self.usb_speed and self.usb_speed <= 480:
                out.append("⚠ 目前是 USB 2.0 連線，速度很慢，建議改插 USB 3 的孔")
            if _ENCRYPTING_MODELS.search(self.model or ""):
                out.append("⚠ 此型號可能有外接盒硬體加密，硬碟拆出後資料可能讀不到")
            if _INTEGRATED_MODELS.search(self.model or ""):
                out.append("ⓘ 可能是一體式外接碟（USB 焊死），無法拆出裝進電腦，只能當備份")
            out.append("ⓘ 複製完請拆出裝進電腦內部再開機（Windows 不支援從 USB 碟開機）")
        if self.rotational and not self.is_usb:
            out.append("ⓘ 傳統硬碟，速度較慢")
        return out


def _bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip() in ("1", "true")


def _usb_speed(name: str) -> int | None:
    dev = Path(f"/sys/class/block/{name}/device")
    try:
        p = dev.resolve()
    except OSError:
        return None
    for parent in [p, *p.parents]:
        f = parent / "speed"
        if f.exists() and (parent / "idVendor").exists():
            try:
                return int(float(f.read_text().strip()))
            except ValueError:
                return None
    return None


def _trace_disks(dev: str, seen: set[str], depth: int = 0) -> set[str]:
    """往上追溯一個裝置所依賴的實體碟：分割區 → device-mapper → loop 的備份檔所在的碟。"""
    out: set[str] = set()
    if depth > 6 or dev in seen:
        return out
    seen.add(dev)
    q = run(["lsblk", "-s", "-n", "-r", "-o", "NAME,TYPE", dev], check=False)
    for line in q.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        name, typ = parts
        if typ == "disk":
            out.add(name)
        elif typ == "loop":
            out.add(name)  # loop 本身也排除（測試環境中 loop 扮演實體碟）
            # ISO 以檔案形式放在 USB 上（Ventoy、live-boot findiso）
            try:
                backing = Path(f"/sys/block/{name}/loop/backing_file").read_text().strip()
            except OSError:
                continue
            m = run(["findmnt", "-n", "-o", "SOURCE", "-T", backing], check=False)
            for src in m.stdout.split():
                src = src.split("[")[0]
                if src.startswith("/dev/"):
                    out |= _trace_disks(src, seen, depth + 1)
    return out


def _boot_medium_disks(targets=("/run/live/medium", "/run/live/rootfs", "/run/live/findiso", "/")) -> set[str]:
    """開機 USB 和根目錄所在的實體碟（Rufus 寫入、Ventoy、ISO 檔案模式都找得到）。"""
    disks: set[str] = set()
    for target in targets:
        p = run(["findmnt", "-n", "-o", "SOURCE", target], check=False)
        for src in p.stdout.split():
            src = src.split("[")[0]
            if src.startswith("/dev/"):
                disks |= _trace_disks(src, set())
    return disks


def _holders(name: str) -> list[str]:
    """被其他裝置（device-mapper、RAID、loop 等）佔用時，sysfs 的 holders 不是空的。"""
    try:
        return os.listdir(f"/sys/class/block/{name}/holders")
    except OSError:
        return []


def _blkid(path: str) -> dict[str, str]:
    """lsblk 依賴 udev 資料庫；沒有時改用 blkid 直接探測（唯讀）。"""
    p = run(["blkid", "-p", "-o", "export", path], check=False)
    out = {}
    for line in p.stdout.splitlines():
        k, _, v = line.partition("=")
        out[k] = v
    return out


def _fill_missing(dev: dict, is_disk: bool) -> None:
    keys = ("pttype", "ptuuid") if is_disk else ("fstype", "label", "parttype", "partuuid")
    if all(dev.get(k) for k in keys):
        return
    b = _blkid(dev["path"])
    if is_disk:
        dev["pttype"] = dev.get("pttype") or b.get("PTTYPE")
        dev["ptuuid"] = dev.get("ptuuid") or b.get("PTUUID")
        dev["fstype"] = dev.get("fstype") or b.get("TYPE")
    else:
        dev["fstype"] = dev.get("fstype") or b.get("TYPE")
        dev["label"] = dev.get("label") or b.get("LABEL")
        dev["parttype"] = dev.get("parttype") or b.get("PART_ENTRY_TYPE")
        dev["partuuid"] = dev.get("partuuid") or b.get("PART_ENTRY_UUID")


COLS = ("NAME,PATH,TYPE,SIZE,MODEL,SERIAL,VENDOR,TRAN,ROTA,LOG-SEC,PHY-SEC,DISC-GRAN,"
        "DISC-MAX,FSTYPE,LABEL,PARTTYPE,PARTUUID,PTTYPE,PTUUID,MOUNTPOINTS,MAJ:MIN")


def _parse(dev: dict, boot: set[str]) -> Disk:
    name = dev["name"]
    _fill_missing(dev, True)
    for ch in dev.get("children") or []:
        if ch.get("type") == "part":
            _fill_missing(ch, False)
    d = Disk(
        path=dev["path"], name=name, size=int(dev["size"]),
        model=(dev.get("model") or "").strip(), serial=(dev.get("serial") or "").strip(),
        vendor=(dev.get("vendor") or "").strip(), tran=(dev.get("tran") or "").strip(),
        rotational=_bool(dev.get("rota")), log_sec=int(dev.get("log-sec") or 512),
        phy_sec=int(dev.get("phy-sec") or 512),
        discard=int(dev.get("disc-gran") or 0) > 0 and int(dev.get("disc-max") or 0) > 0,
        pttype=dev.get("pttype"), ptuuid=dev.get("ptuuid"), majmin=dev.get("maj:min", ""),
        fstype=dev.get("fstype"),
        is_boot_medium=name in boot,
        holders=_holders(name),
    )
    if d.tran == "usb":
        d.usb_speed = _usb_speed(name)
    for ch in dev.get("children") or []:
        if ch.get("type") != "part":
            continue
        m = re.search(r"(\d+)$", ch["name"])
        try:
            start = int(Path(f"/sys/class/block/{ch['name']}/start").read_text())
        except OSError:
            start = 0
        d.partitions.append(Partition(
            path=ch["path"], name=ch["name"], number=int(m.group(1)) if m else 0,
            size=int(ch["size"]), start=start, fstype=ch.get("fstype"), label=ch.get("label"),
            parttype=(ch.get("parttype") or "").lower() or None,
            partuuid=(ch.get("partuuid") or "").lower() or None,
            mountpoints=[x for x in (ch.get("mountpoints") or []) if x],
            holders=_holders(ch["name"]),
        ))
    if (dev.get("mountpoints") or [None])[0]:
        d.partitions.append(Partition(d.path, name, 0, d.size, 0, d.fstype, None, None, None,
                                      [x for x in dev["mountpoints"] if x]))
    d.partitions.sort(key=lambda p: p.start)
    return d


def _wanted(dev: dict) -> bool:
    name = dev["name"]
    if dev.get("type") == "loop":
        return ALLOW_LOOP
    if dev.get("type") != "disk":
        return False
    if re.match(r"(zram|ram|sr|fd|md|dm-|mtdblock)", name) or re.search(r"boot\d|rpmb", name):
        return False
    return int(dev.get("size") or 0) > 0


def list_disks() -> list[Disk]:
    from shutil import which
    if which("udevadm"):
        run(["udevadm", "settle", "--timeout=10"], check=False)  # 等 udev 處理完再列出
    p = run(["lsblk", "-J", "-b", "-o", COLS])
    data = json.loads(p.stdout)
    boot = _boot_medium_disks()
    return [_parse(dev, boot) for dev in data.get("blockdevices", []) if _wanted(dev)]


def get_disk(path: str) -> Disk:
    real = os.path.realpath(path)
    for d in list_disks():
        if os.path.realpath(d.path) == real:
            return d
    raise ValueError(f"找不到硬碟 {path}")


def read_table(disk_path: str) -> dict:
    """用 sfdisk 讀分割表（GPT 或 MBR），回傳 JSON。只讀。"""
    p = run(["sfdisk", "-J", disk_path])
    return json.loads(p.stdout)["partitiontable"]


def blocking_problems_as_source(d: Disk) -> list[str]:
    """來源碟有這些情況就拒絕複製。"""
    probs = []
    if d.mounted:
        probs.append("此碟有分割區正在掛載使用中，請先卸載")
    if d.is_boot_medium:
        probs.append("這是目前開機用的碟")
    if not d.pttype:
        probs.append("沒有分割表（不是 GPT 或 MBR）")
    if (d.fstype or "").endswith("_raid_member"):
        probs.append("此碟是 RAID 陣列成員（不支援硬體 RAID / Intel RST RAID）")
    for p in d.partitions:
        t = (p.parttype or "").lower()
        if (p.fstype or "").lower() == "bitlocker":
            probs.append(f"{p.path} 使用 BitLocker 加密，請先在 Windows 解密")
        if t in (GPT_LDM_META, GPT_LDM_DATA, "0x42"):
            probs.append("此碟是 Windows 動態磁碟（不支援）")
        if t == GPT_STORAGE_SPACES:
            probs.append("此碟屬於儲存空間 Storage Spaces（不支援）")
        if t in ("0x5", "0xf", "0x85"):
            probs.append("MBR 延伸分割區（不支援）")
    if not any(p.fstype == "ntfs" for p in d.partitions):
        probs.append("找不到 NTFS 分割區（不是 Windows 系統碟）")
    return list(dict.fromkeys(probs))


def blocking_problems_as_target(t: Disk, source: Disk) -> list[str]:
    probs = []
    if os.path.realpath(t.path) == os.path.realpath(source.path) or t.majmin == source.majmin:
        probs.append("這是來源碟")
    if t.is_boot_medium:
        probs.append("這是開機碟")
    if t.mounted:
        probs.append("有分割區正在使用中（已掛載、swap，或被其他裝置佔用）")
    if t.log_sec != source.log_sec:
        probs.append(f"磁區大小不同（來源 {source.log_sec} B，目標 {t.log_sec} B）。"
                     "若是外接盒造成的，請換外接盒或直接裝進電腦內部複製")
    return probs
