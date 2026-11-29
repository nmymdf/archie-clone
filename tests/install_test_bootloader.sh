#!/usr/bin/env bash
# 在模擬 Windows 碟的 EFI 分割區放一個測試用開機程式（GRUB EFI）。
# 它模仿 Windows 開機管理員：用「分割區 GUID」找 Windows 分割區、讀取上面的檔案，
# 成功就在序列埠印出 ARCHIE-BOOT-OK。用來驗證複製後的碟「換上去能開機」。
# 用法：install_test_bootloader.sh 映像檔 [Windows分割區GUID]
set -euo pipefail
IMG=$1
GUID=${2:-aaaaaaaa-0000-0000-0000-000000000003}
WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT
cat > "$WORK/grub.cfg" <<EOF
insmod part_gpt
insmod ntfs
insmod probe
serial --unit=0 --speed=115200
terminal_output serial console
echo "ARCHIE-BOOT-START"
set found=""
for p in (hd0,gpt1) (hd0,gpt2) (hd0,gpt3) (hd0,gpt4) (hd0,gpt5) (hd0,gpt6); do
  probe --set=pu --part-uuid \$p
  if [ "\$pu" = "$GUID" ]; then set found=\$p; fi
done
if [ -n "\$found" ]; then
  set root=\$found
  if [ -f /Windows/System32/ntoskrnl.exe ]; then
    cat /Windows/bootmarker.txt
    echo "ARCHIE-BOOT-OK \$found"
  else
    echo "ARCHIE-BOOT-FAIL 找到分割區但沒有 ntoskrnl.exe"
  fi
else
  echo "ARCHIE-BOOT-FAIL 找不到 GUID $GUID 的分割區"
fi
halt
EOF
grub-mkstandalone -O x86_64-efi -o "$WORK/BOOTX64.EFI" \
  --modules="part_gpt ntfs probe serial test echo cat halt" \
  "boot/grub/grub.cfg=$WORK/grub.cfg"
# EFI 分割區起點（第 1 個分割區）
START=$(sfdisk -J "$IMG" | python3 -c "import json,sys; print(json.load(sys.stdin)['partitiontable']['partitions'][0]['start'])")
OFF=$((START * 512))
export MTOOLS_SKIP_CHECK=1
mmd -i "$IMG@@$OFF" ::/EFI ::/EFI/BOOT 2>/dev/null || true
mcopy -o -i "$IMG@@$OFF" "$WORK/BOOTX64.EFI" ::/EFI/BOOT/BOOTX64.EFI
echo "已安裝測試開機程式到 $IMG"
