#!/usr/bin/env bash
# 用 QEMU 開機測試 ISO（UEFI + Secure Boot，以 USB 隨身碟方式接上）。
# 來源接成 NVMe（序號 SRC0004A7F），目標接成 SATA（序號 WD-WX91C2）。
# 用法：qemu_boot.sh ISO 來源映像 目標映像 工作資料夾
set -euo pipefail
ISO=$1; SRC=$2; TGT=$3; Q=$4
mkdir -p "$Q"
cp /usr/share/OVMF/OVMF_VARS_4M.ms.fd "$Q/vars.fd"
ACCEL=tcg; [ -e /dev/kvm ] && ACCEL=kvm
exec qemu-system-x86_64 \
  -machine q35,smm=on,accel=$ACCEL -m 3072 -smp 4 \
  -global driver=cfi.pflash01,property=secure,value=on \
  -drive if=pflash,format=raw,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.secboot.fd \
  -drive if=pflash,format=raw,file="$Q/vars.fd" \
  -device qemu-xhci \
  -drive if=none,id=usb,file="$ISO",format=raw,readonly=on \
  -device usb-storage,drive=usb,bootindex=0 \
  -drive if=none,id=src,file="$SRC",format=raw \
  -device nvme,drive=src,serial=SRC0004A7F \
  -drive if=none,id=tgt,file="$TGT",format=raw \
  -device ide-hd,drive=tgt,bus=ide.1,serial=WD-WX91C2,model="WDC WD10EZEX" \
  -vga std -display none \
  -monitor unix:"$Q/mon",server,nowait \
  -serial file:"$Q/serial.log"
