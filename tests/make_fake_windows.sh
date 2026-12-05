#!/usr/bin/env bash
# 建立一個模擬 Windows 系統碟的映像檔（GPT 或 MBR），供測試用。
# 用法：make_fake_windows.sh 輸出檔 [gpt|dos] [大小MiB] [C:資料MiB]
set -euo pipefail
OUT=$1; LABEL=${2:-gpt}; SIZE=${3:-1024}; DATA=${4:-150}
WORK=$(mktemp -d)
trap 'losetup -d "$LOOP" 2>/dev/null || true; rm -rf "$WORK"' EXIT

rm -f "$OUT"; truncate -s "${SIZE}M" "$OUT"
LOOP=$(losetup -fP --show "$OUT")

DATA_PART=""
if [ "$LABEL" = gptd ]; then
  # C: 後面還有 D: 資料分割區，再來才是復原分割區
  sfdisk -q "$LOOP" <<EOF
label: gpt
label-id: 22222222-2222-3333-4444-555555555555
unit: sectors
start=2048, size=204800, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B, uuid=BBBBBBBB-0000-0000-0000-000000000001, name="EFI system partition"
size=32768, type=E3C9E316-0B5C-4DB8-817D-F92DF00215AE, uuid=BBBBBBBB-0000-0000-0000-000000000002, name="Microsoft reserved partition"
size=$(( (SIZE - 1 - 100 - 16 - 100 - 200) * 2048 )), type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7, uuid=BBBBBBBB-0000-0000-0000-000000000003, name="Basic data partition"
size=$((200 * 2048)), type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7, uuid=BBBBBBBB-0000-0000-0000-000000000004, name="Data"
size=+, type=DE94BBA4-06D1-4D40-A16A-BFD50179D6AC, uuid=BBBBBBBB-0000-0000-0000-000000000005, name="Basic data partition", attrs="RequiredPartition GUID:63"
EOF
  EFI=${LOOP}p1; WIN=${LOOP}p3; DATA_PART=${LOOP}p4; REC=${LOOP}p5
elif [ "$LABEL" = gpt ]; then
  sfdisk -q "$LOOP" <<EOF
label: gpt
label-id: 11111111-2222-3333-4444-555555555555
unit: sectors
start=2048, size=204800, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B, uuid=AAAAAAAA-0000-0000-0000-000000000001, name="EFI system partition"
size=32768, type=E3C9E316-0B5C-4DB8-817D-F92DF00215AE, uuid=AAAAAAAA-0000-0000-0000-000000000002, name="Microsoft reserved partition"
size=$(( (SIZE - 1 - 100 - 16 - 100) * 2048 )), type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7, uuid=AAAAAAAA-0000-0000-0000-000000000003, name="Basic data partition"
size=+, type=DE94BBA4-06D1-4D40-A16A-BFD50179D6AC, uuid=AAAAAAAA-0000-0000-0000-000000000004, name="Basic data partition", attrs="RequiredPartition GUID:63"
EOF
  EFI=${LOOP}p1; WIN=${LOOP}p3; REC=${LOOP}p4
else
  sfdisk -q "$LOOP" <<EOF
label: dos
label-id: 0x1234abcd
unit: sectors
start=2048, size=102400, type=7, bootable
size=$(( (SIZE - 1 - 50 - 100) * 2048 )), type=7
size=+, type=27
EOF
  EFI=""; WIN=${LOOP}p2; REC=${LOOP}p3
fi
partx -u "$LOOP" 2>/dev/null || true
sleep 0.5

# 檔案內容
SRC=$WORK/c; mkdir -p "$SRC/Windows/System32/drivers" "$SRC/Users/test/Documents" "$SRC/Program Files/App"
head -c 2M /dev/urandom > "$SRC/Windows/System32/ntoskrnl.exe"
head -c 300K /dev/urandom > "$SRC/Windows/System32/drivers/stornvme.sys"
head -c "$((DATA - 10))M" /dev/urandom > "$SRC/Users/test/Documents/big.bin"
for i in $(seq 1 200); do echo "檔案 $i 內容" > "$SRC/Users/test/Documents/小檔案-$i.txt"; done
head -c 5M /dev/urandom > "$SRC/Program Files/App/app.exe"
ln -s ../Windows "$SRC/Users/link-to-windows"
echo "這是來源碟的 Windows（測試標記）" > "$SRC/Windows/bootmarker.txt"
head -c 3M /dev/urandom > "$SRC/pagefile.sys"

mkntfs -Q -F -L Windows "$WIN" >/dev/null
wimlib-imagex capture "$SRC" "$WORK/c.wim" --compress=none >/dev/null
wimlib-imagex apply "$WORK/c.wim" 1 "$WIN" >/dev/null

mkntfs -Q -F -L Recovery "$REC" >/dev/null
if [ -n "$DATA_PART" ]; then
  mkdir -p "$WORK/d/相片"; head -c 30M /dev/urandom > "$WORK/d/相片/假期.bin"; echo "D 槽資料" > "$WORK/d/說明.txt"
  mkntfs -Q -F -L Data "$DATA_PART" >/dev/null
  wimlib-imagex capture "$WORK/d" "$WORK/d.wim" --compress=none >/dev/null
  wimlib-imagex apply "$WORK/d.wim" 1 "$DATA_PART" >/dev/null
fi
if [ -n "$EFI" ]; then
  mkfs.vfat -F 32 -n SYSTEM "$EFI" >/dev/null
  # 寫入一些可辨識的資料到 EFI（不掛載，直接寫在檔案系統後段的空間不影響 FAT）
  printf 'bootmgfw-fake' | dd of="$EFI" bs=1 seek=$((50*1024*1024)) conv=notrunc status=none
fi
# MBR 開機碼
printf 'FAKE-MBR-BOOTCODE' | dd of="$LOOP" bs=1 seek=0 conv=notrunc status=none
sync
echo "建立完成：$OUT"
