#!/usr/bin/env bash
# 打包開機 USB 用的 ISO（Debian Live）。需在 Debian trixie、root 下執行。
# 用法：bash iso/build.sh   → 產生 out/archie-clone-<版本>.iso
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
VER=$(python3 -c "import sys; sys.path.insert(0,'$ROOT/src'); import archieclone; print(archieclone.__version__)")
WORK=$ROOT/build/live
OUT=$ROOT/out
rm -rf "$WORK"; mkdir -p "$WORK" "$OUT"
cd "$WORK"

lb config \
  --mode debian \
  --distribution trixie \
  --architectures amd64 \
  --archive-areas "main contrib non-free-firmware" \
  --binary-images iso-hybrid \
  --bootloaders "grub-efi,syslinux" \
  --uefi-secure-boot enable \
  --debian-installer none \
  --memtest none \
  --apt-recommends false \
  --iso-application "ArchieClone" \
  --iso-publisher "ArchieKUO" \
  --iso-volume "ARCHIE_CLONE_${VER//./_}" \
  --bootappend-live "boot=live components quiet splash noswap locales=C.UTF-8 keyboard-layouts=us"

# 套件清單
cp "$ROOT/iso/packages.list.chroot" config/package-lists/archie.list.chroot

# 系統檔案（自動登入、啟動程式、字型設定）
cp -a "$ROOT/iso/overlay/." config/includes.chroot/

# 程式本體
mkdir -p config/includes.chroot/opt/archie-clone
cp -a "$ROOT/src" config/includes.chroot/opt/archie-clone/
find config/includes.chroot/opt/archie-clone -name __pycache__ -prune -exec rm -rf {} +

# 建置時執行的設定腳本
cp "$ROOT/iso/hooks/"*.hook.chroot config/hooks/normal/
chmod +x config/hooks/normal/*.hook.chroot config/includes.chroot/usr/local/bin/*

lb build 2>&1 | tee "$OUT/build.log"
ISO=$(ls -1 "$WORK"/*.iso | head -1)
mv "$ISO" "$OUT/archie-clone-$VER.iso"
(cd "$OUT" && sha256sum "archie-clone-$VER.iso" > "archie-clone-$VER.iso.sha256")
echo "完成：$OUT/archie-clone-$VER.iso"
