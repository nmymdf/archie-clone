"""保護機制：確保來源碟從頭到尾不會被寫入。

三道防線：
1. 程式一開始就把所有未使用中的碟設成核心層級唯讀（blockdev --setro），
   只有在最後確認後才解除「目標碟」的唯讀。
2. 所有寫入動作都必須經過 Guard.check_target()，裝置不屬於目標碟就拒絕。
3. 讀取來源一律用 O_RDONLY 開啟。
"""

from __future__ import annotations

import os
import stat

from .util import log, run


class SafetyError(RuntimeError):
    pass


def _rdev(path: str) -> int:
    st = os.stat(path)
    if not stat.S_ISBLK(st.st_mode):
        raise SafetyError(f"{path} 不是區塊裝置")
    return st.st_rdev


def _parent_name(path: str) -> str:
    """回傳分割區所屬的整顆碟名稱；整顆碟回傳自己。
    以裝置編號（major:minor）查 sysfs，不依賴裝置檔名稱。"""
    rdev = os.stat(os.path.realpath(path)).st_rdev
    sys = f"/sys/dev/block/{os.major(rdev)}:{os.minor(rdev)}"
    if not os.path.exists(sys):
        raise SafetyError(f"{path} 目前不是有效的區塊裝置（系統可能正在重新掃描分割區）")
    real = os.path.realpath(sys)
    if os.path.exists(os.path.join(real, "partition")):
        return os.path.basename(os.path.dirname(real))
    return os.path.basename(real)


def wait_partitions_ready(disk_path: str, numbers: list[int], timeout: float = 20) -> None:
    """重新切割後，等核心與 udev 把所有分割區節點建好且穩定。"""
    import time
    disk = os.path.basename(os.path.realpath(disk_path))
    sep = "p" if disk[-1].isdigit() else ""
    deadline = time.monotonic() + timeout
    stable = 0
    while time.monotonic() < deadline:
        ok = True
        for n in numbers:
            dev = f"/dev/{disk}{sep}{n}"
            try:
                ok = ok and _parent_name(dev) == disk
            except (OSError, SafetyError):
                ok = False
        stable = stable + 1 if ok else 0
        if stable >= 3:
            return
        time.sleep(0.3)
    raise SafetyError(f"{disk_path} 的分割區節點沒有準備好")


def is_ro(path: str) -> bool:
    return run(["blockdev", "--getro", path]).stdout.strip() == "1"


def set_ro(path: str, ro: bool) -> None:
    run(["blockdev", "--setro" if ro else "--setrw", path])


def partitions_of(disk_path: str) -> list[str]:
    name = os.path.basename(os.path.realpath(disk_path))
    base = f"/sys/class/block/{name}"
    out = []
    try:
        for entry in os.listdir(base):
            if entry.startswith(name) and os.path.exists(f"{base}/{entry}/partition"):
                out.append(f"/dev/{entry}")
    except OSError:
        pass
    return sorted(out)


class Guard:
    def __init__(self) -> None:
        self.source: str | None = None
        self.target: str | None = None
        self._locked: dict[str, bool] = {}   # 裝置 → 原本是否唯讀

    # ── 唯讀鎖 ──
    def lock_disks(self, disk_paths: list[str]) -> None:
        """把指定的碟（含所有分割區）設成唯讀，並記住原狀態以便結束時還原。"""
        for disk in disk_paths:
            for dev in [disk, *partitions_of(disk)]:
                if dev in self._locked:
                    continue
                try:
                    was = is_ro(dev)
                    set_ro(dev, True)
                    self._locked[dev] = was
                except Exception as e:  # noqa: BLE001
                    log.warning("無法設定唯讀 %s：%s", dev, e)

    def set_source(self, path: str) -> None:
        self.source = os.path.realpath(path)
        self.lock_disks([self.source])
        self.assert_source_locked()

    def assert_source_locked(self) -> None:
        if not self.source:
            raise SafetyError("尚未選擇來源碟")
        for dev in [self.source, *partitions_of(self.source)]:
            if not is_ro(dev):
                raise SafetyError(f"來源 {dev} 不是唯讀狀態，為安全起見停止")
        log.info("來源已鎖定唯讀：%s", self.source)

    def set_target(self, path: str) -> None:
        real = os.path.realpath(path)
        if self.source and (real == self.source or _rdev(real) == _rdev(self.source)):
            raise SafetyError("目標碟和來源碟是同一顆")
        self.target = real

    def unlock_target(self) -> None:
        """只在使用者完成最後確認後呼叫。"""
        if not self.target:
            raise SafetyError("尚未選擇目標碟")
        self.assert_source_locked()
        for dev in [self.target, *partitions_of(self.target)]:
            set_ro(dev, False)
        log.info("目標已解除唯讀：%s", self.target)

    def refresh_target_partitions(self) -> None:
        """目標重新切割後會出現新的分割區節點，同樣解除唯讀。"""
        for dev in partitions_of(self.target or ""):
            if is_ro(dev):
                set_ro(dev, False)

    def release(self) -> None:
        """程式結束時還原各碟原本的唯讀狀態，但來源碟保持唯讀直到重新開機。"""
        for dev, was in self._locked.items():
            if self.source and _parent_name(dev) == os.path.basename(self.source):
                continue
            if not was and dev != self.target:
                try:
                    set_ro(dev, False)
                except Exception:  # noqa: BLE001
                    pass

    # ── 寫入前檢查 ──
    def check_target(self, path: str) -> str:
        """任何寫入前都要通過這裡。回傳實際路徑。"""
        if not self.target:
            raise SafetyError("尚未選擇目標碟，拒絕寫入")
        real = os.path.realpath(path)
        import time
        for _ in range(20):   # udev 重新掃描時節點會短暫消失，最多等 6 秒
            try:
                _parent_name(real)
                break
            except (OSError, SafetyError):
                time.sleep(0.3)
        rdev = _rdev(real)
        if self.source:
            src_devs = {_rdev(d) for d in [self.source, *partitions_of(self.source)]}
            if rdev in src_devs or _parent_name(real) == os.path.basename(self.source):
                raise SafetyError(f"拒絕寫入來源碟 {real}")
        if _parent_name(real) != os.path.basename(self.target):
            raise SafetyError(f"{real} 不屬於目標碟 {self.target}，拒絕寫入")
        return real

    def check_source(self, path: str) -> str:
        real = os.path.realpath(path)
        if not self.source or _parent_name(real) != os.path.basename(self.source):
            raise SafetyError(f"{real} 不屬於來源碟")
        return real

    def open_source(self, path: str) -> int:
        return os.open(self.check_source(path), os.O_RDONLY | os.O_CLOEXEC)

    def open_target(self, path: str, direct: bool = False) -> int:
        flags = os.O_RDWR | os.O_CLOEXEC
        if direct:
            flags |= os.O_DIRECT
        return os.open(self.check_target(path), flags)
