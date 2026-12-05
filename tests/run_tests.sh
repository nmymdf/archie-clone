#!/usr/bin/env bash
# 整合測試：用虛擬磁碟（loop device）模擬各種情況。需要 root。
# 最重要的檢查：每個測試結束後，來源映像檔的 SHA-256 必須完全不變。
set -uo pipefail
cd "$(dirname "$0")/.."
export ARCHIE_ALLOW_LOOP=1 ARCHIE_M3_MARGIN_MB=20 PYTHONPATH=$PWD/src
W=${TEST_DIR:-/tmp/archie-test}; rm -rf "$W"; mkdir -p "$W" "$W/a" "$W/b"
PASS=0; FAIL=0
ok()   { echo "  ✔ $*"; PASS=$((PASS+1)); }
bad()  { echo "  ✖ $*"; FAIL=$((FAIL+1)); }
att()  { local l; l=$(losetup -fP --show "$@"); command -v udevadm >/dev/null && udevadm settle; [ -e "${l}p1" ] || partx -a "$l" 2>/dev/null; sleep 0.3; echo "$l"; }
# 本測試容器的核心沒有分割表解析器，任何重新掃描都會讓分割區節點消失；
# 真實 Linux 不會有這問題。每次測試前用 partx 補回（只更新核心的視圖，不寫入硬碟）。
fixparts(){
  for d in "$@"; do case $d in /dev/loop*[0-9]) [ -e "${d}p1" ] || partx -a "$d" 2>/dev/null;; esac; done
  command -v udevadm >/dev/null && udevadm settle; sleep 0.2
}
clone(){ fixparts "$1" "$2"; python3 -m archieclone clone "$@" > "$W/out.txt" 2>&1; local rc=$?; if [ $rc -ne 0 ]; then tail -6 "$W/out.txt"; else tail -1 "$W/out.txt"; fi; return $rc; }
cleanup(){ umount "$W/a" "$W/b" "$W/vmnt" "$W/vusb" 2>/dev/null; dmsetup remove archie-ventoy-test 2>/dev/null; for l in $(losetup -nO NAME,BACK-FILE | awk -v w="$W" 'index($2,w)==1{print $1}'); do blockdev --setrw "$l" 2>/dev/null; losetup -d "$l" 2>/dev/null; done; }
trap cleanup EXIT
same_files(){ # $1 來源分割區 $2 目標分割區
  ntfs-3g -o ro "$1" "$W/a" && ntfs-3g -o ro "$2" "$W/b" || return 1
  diff -r --no-dereference -x pagefile.sys "$W/a" "$W/b" > "$W/diff.txt"; local rc=$?
  umount "$W/a" "$W/b"; return $rc
}
guids(){ sfdisk -d "$1" | grep -oE '(label-id|uuid)[:=] ?[0-9A-Fa-fx-]+' ; }
check_src(){ sha256sum -c --quiet "$W/src.sha" && ok "來源映像檔完全沒有改變" || bad "來源被改動了！"; }

echo "▶ 建立模擬 Windows 碟（GPT 1 GiB、MBR 1 GiB）"
bash tests/make_fake_windows.sh "$W/src.img" gpt 1024 150 >/dev/null 2>&1
bash tests/make_fake_windows.sh "$W/mbr.img" dos 1024 120 >/dev/null 2>&1
sha256sum "$W/src.img" "$W/mbr.img" > "$W/src.sha"
S=$(att "$W/src.img"); M=$(att "$W/mbr.img")

echo "▶ 測試 1：方式 2（目標較大，C: 擴大）"
truncate -s 1200M "$W/t1.img"; T=$(att "$W/t1.img")
clone "$S" "$T" --method 2 --confirm ERASE && ok "複製與驗證成功" || bad "複製失敗"
[ "$(guids "$S")" = "$(guids "$T")" ] && ok "磁碟與分割區 GUID 相同" || bad "GUID 不同"
same_files "${S}p3" "${T}p3" && ok "C: 所有檔案完全相同" || bad "C: 檔案不同"
[ "$(blockdev --getsize64 "${T}p3")" -gt "$(blockdev --getsize64 "${S}p3")" ] && ok "C: 已擴大" || bad "C: 沒有擴大"
check_src

echo "▶ 測試 2：方式 1（整碟磁區複製）"
truncate -s 1100M "$W/t2.img"; T=$(att "$W/t2.img")
clone "$S" "$T" --method 1 --confirm ERASE && ok "複製與驗證成功" || bad "複製失敗"
SZ=$(stat -c %s "$W/src.img")
# 只允許 GPT 主表頭（LBA 1）和保護性 MBR 的大小欄位（446~461）因為碟變大而不同
DIFFB=$(cmp -l -n "$SZ" "$W/src.img" "$T" 2>/dev/null | awk '!($1>=447 && $1<=462) && !($1>512 && $1<=1024)' | wc -l)
[ "$DIFFB" = 0 ] && ok "除了 GPT 表頭和碟大小欄位外，每個位元都相同" || bad "有 $DIFFB 個位元組不同"
sgdisk -v "$T" | grep -q "No problems found" && ok "GPT 結構正確（備份表已移到碟尾）" || bad "GPT 有問題"
check_src

echo "▶ 測試 3：方式 3（目標比 C: 小，檔案層級複製）"
truncate -s 700M "$W/t3.img"; T=$(att "$W/t3.img")
clone "$S" "$T" --method 2 --confirm ERASE && bad "方式 2 不應該可用" || ok "方式 2 正確拒絕（目標太小）"
clone "$S" "$T" --method 3 --confirm ERASE && bad "沒加同意參數不應執行" || ok "方式 3 需要明確同意"
clone "$S" "$T" --method 3 --confirm ERASE --accept-method3 && ok "複製與驗證成功" || bad "複製失敗"
same_files "${S}p3" "${T}p3" && ok "C: 所有檔案相同（不含 pagefile.sys）" || bad "C: 檔案不同"
[ "$(guids "$S")" = "$(guids "$T")" ] && ok "GUID 相同" || bad "GUID 不同"
s1=$(od -An -tx1 -j72 -N8 "${S}p3"); s2=$(od -An -tx1 -j72 -N8 "${T}p3")
[ -n "$s1" ] && [ "$s1" = "$s2" ] && ok "磁碟區序號相同" || bad "磁碟區序號不同"
check_src

echo "▶ 測試 4：目標太小"
truncate -s 300M "$W/t4.img"; T=$(att "$W/t4.img")
clone "$S" "$T" --method 3 --confirm ERASE --accept-method3 && bad "不應該複製" || ok "正確拒絕"
check_src

echo "▶ 測試 5：MBR 碟，方式 2"
truncate -s 1100M "$W/t5.img"; T=$(att "$W/t5.img")
clone "$M" "$T" --method 2 --confirm ERASE && ok "複製與驗證成功" || bad "複製失敗"
[ "$(head -c 440 "$M" | sha1sum)" = "$(head -c 440 "$T" | sha1sum)" ] && ok "MBR 開機碼相同" || bad "MBR 開機碼不同"
[ "$(guids "$M")" = "$(guids "$T")" ] && ok "磁碟簽章相同" || bad "磁碟簽章不同"
same_files "${M}p2" "${T}p2" && ok "C: 所有檔案相同" || bad "C: 檔案不同"
check_src

echo "▶ 測試 6：目標磁區大小不同（4K）"
truncate -s 1200M "$W/t6.img"; T=$(att --sector-size 4096 "$W/t6.img")
clone "$S" "$T" --method 2 --confirm ERASE && bad "不應該複製" || ok "正確拒絕 4K 目標"
check_src

echo "▶ 測試 7：確認碼錯誤、目標選到來源"
truncate -s 1200M "$W/t7.img"; T=$(att "$W/t7.img")
clone "$S" "$T" --method 2 --confirm WRONG && bad "確認碼錯誤也執行了" || ok "確認碼錯誤時拒絕"
clone "$S" "$S" --method 2 --confirm ERASE && bad "竟然可以選來源當目標" || ok "拒絕把來源當目標"
fixparts "$S"; python3 - "$S" "$T" <<'EOF' && ok "Guard 拒絕任何對來源的寫入" || bad "Guard 沒有擋住"
import sys
from archieclone.safety import Guard, SafetyError
g = Guard(); g.set_source(sys.argv[1]); g.set_target(sys.argv[2])
for dev in (sys.argv[1], sys.argv[1] + "p3"):
    try:
        g.check_target(dev); print("未擋住", dev); sys.exit(1)
    except SafetyError:
        pass
import os
try:
    fd = os.open(sys.argv[1] + "p3", os.O_WRONLY)
    os.pwrite(fd, b"x", 0); print("核心未擋住"); sys.exit(1)
except OSError:
    pass  # 核心層級唯讀也擋住
EOF
check_src

echo "▶ 測試 8：Windows 休眠／快速啟動狀態的來源"
cp "$W/src.img" "$W/hib.img"; H=$(att "$W/hib.img")
blockdev --setrw "$H" "${H}p3"
ntfs-3g "${H}p3" "$W/a" && printf 'HIBR' > "$W/a/hiberfil.sys" && head -c 8192 /dev/zero >> "$W/a/hiberfil.sys"; umount "$W/a"
truncate -s 1200M "$W/t8.img"; T=$(att "$W/t8.img")
clone "$H" "$T" --method 2 --confirm ERASE; grep -q "快速啟動" "$W/out.txt" && ok "拒絕休眠中的來源，並提示關閉快速啟動" || bad "沒有偵測到休眠"

echo "▶ 測試 9：開機 USB 偵測（ISO 以檔案放在 USB 上、經 loop 掛載）"
truncate -s 300M "$W/vt.img"; V=$(att "$W/vt.img")
printf 'label: gpt\nsize=200M\n' | sfdisk -q "$V"; [ -e "${V}p1" ] || partx -a "$V"; sleep 0.3
mkfs.ext4 -q "${V}p1"; mkdir -p "$W/vusb" "$W/vmnt"
mount "${V}p1" "$W/vusb" && truncate -s 50M "$W/vusb/live.iso" && mkfs.ext4 -q -F "$W/vusb/live.iso"
IL=$(losetup -f --show -r "$W/vusb/live.iso"); mount -o ro "$IL" "$W/vmnt"
python3 - "$V" "$W/vmnt" <<'PY' && ok "從 ISO 掛載點追溯到實體 USB 碟" || bad "找不到實體 USB 碟"
import os, sys
from archieclone.disks import _boot_medium_disks
found = _boot_medium_disks((sys.argv[2],))
print("  偵測到開機碟：", found)
sys.exit(0 if os.path.basename(sys.argv[1]) in found else 1)
PY
umount "$W/vmnt"; losetup -d "$IL"; umount "$W/vusb"

if dmsetup version >/dev/null 2>&1; then
  echo "▶ 測試 10：模擬 Ventoy（USB 分割區經 device-mapper 映射後掛載）"
  dmsetup create archie-ventoy-test --table "0 $(blockdev --getsz "${V}p1") linear ${V}p1 0"; command -v udevadm >/dev/null && udevadm settle
  mount -o ro /dev/mapper/archie-ventoy-test "$W/vmnt"
  python3 - "$V" "$W/vmnt" <<'PY' && ok "穿過 device-mapper 追溯到實體 USB 碟" || bad "找不到實體 USB 碟"
import os, sys
from archieclone.disks import _boot_medium_disks
found = _boot_medium_disks((sys.argv[2],))
print("  偵測到開機碟：", found)
sys.exit(0 if os.path.basename(sys.argv[1]) in found else 1)
PY
  umount "$W/vmnt"
  fixparts "$S"; python3 -m archieclone plan "$S" "$V" > "$W/out.txt" 2>&1
  grep -q "使用中" "$W/out.txt" && ok "被 device-mapper 佔用（未掛載）的碟不能當目標" || { bad "佔用中的碟竟可當目標"; cat "$W/out.txt"; }
  dmsetup remove archie-ventoy-test
else
  echo "▶ 測試 10：略過（此環境核心沒有 device-mapper；GitHub 上會執行）"
fi
check_src

echo "▶ 測試 11：C: 後面還有 D: 資料分割區（D: 與復原分割區都要搬到碟尾）"
bash tests/make_fake_windows.sh "$W/gd.img" gptd 1024 100 >/dev/null 2>&1
sha256sum "$W/gd.img" > "$W/gd.sha"
G=$(att "$W/gd.img"); truncate -s 1500M "$W/t11.img"; T=$(att "$W/t11.img")
clone "$G" "$T" --method 2 --confirm ERASE && ok "複製與驗證成功" || bad "複製失敗"
[ "$(guids "$G")" = "$(guids "$T")" ] && ok "GUID 相同" || bad "GUID 不同"
same_files "${G}p3" "${T}p3" && ok "C: 檔案相同" || bad "C: 檔案不同"
same_files "${G}p4" "${T}p4" && ok "D: 檔案相同（已搬到後段）" || bad "D: 檔案不同"
[ "$(blockdev --getsize64 "${T}p3")" -gt "$(blockdev --getsize64 "${G}p3")" ] && ok "C: 已擴大" || bad "C: 沒有擴大"
[ "$(blockdev --getsize64 "${T}p4")" = "$(blockdev --getsize64 "${G}p4")" ] && ok "D: 大小不變" || bad "D: 大小改變"
sha256sum -c --quiet "$W/gd.sha" && ok "來源完全沒有改變" || bad "來源被改動了！"

echo
echo "結果：通過 $PASS，失敗 $FAIL"
[ "$FAIL" = 0 ]
