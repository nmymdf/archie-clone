#!/usr/bin/env bash
# 只接一顆碟（模擬「舊碟拆掉、換上新碟」），用 UEFI 開機，檢查測試開機程式是否成功。
# 用法：boot_disk.sh 映像檔 [nvme|sata]   → 成功回傳 0
set -uo pipefail
IMG=$1; BUS=${2:-sata}
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
cp /usr/share/OVMF/OVMF_VARS_4M.fd "$W/vars.fd"
ACCEL=tcg; [ -w /dev/kvm ] && ACCEL=kvm
if [ "$BUS" = nvme ]; then DEV="-device nvme,drive=d0,serial=NEW0001"; else DEV="-device ide-hd,drive=d0,bus=ide.0"; fi
timeout 300 qemu-system-x86_64 -machine q35,accel=$ACCEL -m 512 \
  -drive if=pflash,format=raw,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.fd \
  -drive if=pflash,format=raw,file="$W/vars.fd" \
  -drive if=none,id=d0,file="$IMG",format=raw $DEV \
  -display none -serial file:"$W/serial.log" -no-reboot >/dev/null 2>&1
grep -a "ARCHIE-" "$W/serial.log" | tr -d '\r'
grep -aq "ARCHIE-BOOT-OK" "$W/serial.log"
