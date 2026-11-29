"""NTFS 相關：狀態檢查、使用量、開機磁區欄位。全部以唯讀方式讀取來源。"""

from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass

from .util import run

PROBE_MEANING = {
    0: None,
    12: "不是有效的 NTFS",
    13: "NTFS 結構不一致（可能是硬碟或 RAID 問題），請在 Windows 執行 chkdsk /f",
    14: "Windows 處於休眠或「快速啟動」狀態。請回到 Windows，按住 Shift 再按「關機」，"
        "或在電源選項關閉快速啟動",
    15: "Windows 沒有正常關機（磁碟未乾淨卸載）。請回到 Windows 完整關機一次",
    16: "此磁碟區正被其他程式使用中",
    17: "偵測到未設定的軟體 RAID",
}


@dataclass
class NtfsInfo:
    ok: bool
    problem: str | None
    volume_size: int = 0       # bytes
    used: int = 0              # bytes（約略）
    min_size: int = 0          # ntfsresize 估算可縮小到的最小值
    cluster_size: int = 4096
    sector_size: int = 512
    serial: str = ""           # 16 位十六進位
    label: str = ""
    is_windows: bool = False
    has_nvme_driver: bool = False


def boot_sector(fd: int) -> dict:
    data = os.pread(fd, 512, 0)
    if data[3:11] != b"NTFS    ":
        raise ValueError("不是 NTFS 開機磁區")
    bps = struct.unpack_from("<H", data, 0x0B)[0]
    spc_raw = data[0x0D]
    spc = spc_raw if spc_raw <= 0x80 else 1 << (256 - spc_raw)
    total = struct.unpack_from("<Q", data, 0x28)[0]
    serial = struct.unpack_from("<Q", data, 0x48)[0]
    hidden = struct.unpack_from("<I", data, 0x1C)[0]
    return {"bps": bps, "cluster": bps * spc, "total_sectors": total,
            "serial": f"{serial:016X}", "hidden": hidden}


def probe(dev: str) -> tuple[int, str | None]:
    p = run(["ntfs-3g.probe", "--readonly", dev], check=False)
    return p.returncode, PROBE_MEANING.get(p.returncode, f"無法讀取 NTFS（代碼 {p.returncode}）")


def is_hibernated(dev: str) -> bool:
    """hiberfil.sys 開頭是 'hibr' 代表 Windows 休眠或「快速啟動」狀態。
    （唯讀的 ntfs-3g.probe 不會擋這種情況，所以自己檢查。）"""
    import subprocess
    p = subprocess.Popen(["ntfscat", dev, "/hiberfil.sys"], stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL)
    try:
        head = p.stdout.read(4) if p.stdout else b""
    finally:
        p.kill()
        p.wait()
    return head.lower() in (b"hibr", b"rstr")


def path_exists(dev: str, path: str) -> bool:
    # ntfsinfo 找不到檔案時仍回傳 0，所以要看輸出內容
    p = run(["ntfsinfo", "-F", path, dev], check=False)
    return p.returncode == 0 and "Dumping Inode" in p.stdout and "Error loading" not in p.stderr


def inspect(dev: str) -> NtfsInfo:
    """檢查一個 NTFS 分割區（唯讀）。"""
    rc, why = probe(dev)
    if rc != 0:
        return NtfsInfo(ok=False, problem=why)
    if is_hibernated(dev):
        return NtfsInfo(ok=False, problem=PROBE_MEANING[14])
    p = run(["ntfsresize", "--info", "--no-action", dev], check=False)
    out = p.stdout + p.stderr
    if p.returncode != 0:
        if re.search(r"scheduled for check|chkdsk", out, re.I):
            return NtfsInfo(ok=False, problem="磁碟被標記需要檢查。請在 Windows 執行 chkdsk /f 後完整關機")
        return NtfsInfo(ok=False, problem="無法分析此 NTFS：" + out.strip().splitlines()[-1:][0]
                        if out.strip() else "無法分析此 NTFS")
    info = NtfsInfo(ok=True, problem=None)
    m = re.search(r"Current volume size\s*:\s*(\d+)", out)
    info.volume_size = int(m.group(1)) if m else 0
    m = re.search(r"Cluster size\s*:\s*(\d+)", out)
    info.cluster_size = int(m.group(1)) if m else 4096
    m = re.search(r"You might resize at (\d+) bytes", out)
    info.min_size = int(m.group(1)) if m else info.volume_size
    m = re.search(r"Space in use\s*:\s*\d+ MB \(([\d.]+)%\)", out)
    info.used = int(info.volume_size * float(m.group(1)) / 100) if m else info.min_size
    fd = os.open(dev, os.O_RDONLY)
    try:
        bs = boot_sector(fd)
    finally:
        os.close(fd)
    info.serial, info.sector_size = bs["serial"], bs["bps"]
    lab = run(["ntfslabel", "--no-action", dev], check=False)  # 不帶新名稱 = 只顯示
    info.label = lab.stdout.strip()
    info.is_windows = path_exists(dev, "/Windows/System32/ntoskrnl.exe")
    if info.is_windows:
        info.has_nvme_driver = path_exists(dev, "/Windows/System32/drivers/stornvme.sys")
    return info


def hidden_field_offsets(fd: int, fs: str) -> list[int]:
    """開機磁區（含備份）裡「隱藏磁區」欄位的位置。"""
    data = os.pread(fd, 512, 0)
    bps = struct.unpack_from("<H", data, 0x0B)[0] or 512
    offs = [0x1C]
    if fs == "ntfs":
        total = struct.unpack_from("<Q", data, 0x28)[0]
        if os.pread(fd, 11, total * bps)[3:11] == b"NTFS    ":
            offs.append(total * bps + 0x1C)
    elif fs == "vfat":
        backup_sec = struct.unpack_from("<H", data, 0x32)[0]
        if 0 < backup_sec < 32 and os.pread(fd, 512, backup_sec * bps)[510:512] == b"\x55\xaa":
            offs.append(backup_sec * bps + 0x1C)
    return offs


def write_hidden_sectors(fd: int, start_lba: int, fs: str) -> None:
    """分割區搬移位置後，更新開機磁區的「隱藏磁區」欄位（只對目標寫入）。"""
    data = bytearray(os.pread(fd, 512, 0))
    struct.pack_into("<I", data, 0x1C, start_lba & 0xFFFFFFFF)
    os.pwrite(fd, bytes(data), 0)
    if fs == "ntfs":
        bps = struct.unpack_from("<H", data, 0x0B)[0]
        total = struct.unpack_from("<Q", data, 0x28)[0]
        off = total * bps
        backup = bytearray(os.pread(fd, 512, off))
        if backup[3:11] == b"NTFS    ":
            struct.pack_into("<I", backup, 0x1C, start_lba & 0xFFFFFFFF)
            os.pwrite(fd, bytes(backup), off)
    elif fs == "vfat":
        bps = struct.unpack_from("<H", data, 0x0B)[0]
        backup_sec = struct.unpack_from("<H", data, 0x32)[0]  # FAT32 備份開機磁區
        if 0 < backup_sec < 32:
            off = backup_sec * bps
            b = bytearray(os.pread(fd, 512, off))
            if b[510:512] == b"\x55\xaa":
                struct.pack_into("<I", b, 0x1C, start_lba & 0xFFFFFFFF)
                os.pwrite(fd, bytes(b), off)
    os.fsync(fd)


def used_cluster_runs(bitmap: bytes, total_clusters: int):
    """把 $Bitmap 轉成（起始叢集, 數量）的連續區段。"""
    run_start = None
    n = min(len(bitmap), (total_clusters + 7) // 8)
    for m in re.finditer(rb"[^\x00]+", bitmap[:n]):
        seg = m.group(0)
        base = m.start() * 8
        for j, b in enumerate(seg):
            if b == 0xFF:
                if run_start is None:
                    run_start = base + j * 8
                continue
            for bit in range(8):
                c = base + j * 8 + bit
                if b >> bit & 1:
                    if run_start is None:
                        run_start = c
                elif run_start is not None:
                    yield run_start, c - run_start
                    run_start = None
        end = base + len(seg) * 8
        if run_start is not None:
            # 區段結束（下一個位元組是 0）
            yield run_start, min(end, total_clusters) - run_start
            run_start = None
    if run_start is not None:
        yield run_start, total_clusters - run_start
