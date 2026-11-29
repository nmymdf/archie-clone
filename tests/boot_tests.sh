#!/usr/bin/env bash
# 開機測試：複製後只接目標碟開機，確認「換上去就能開機」。需要 root、qemu、ovmf、grub-efi-amd64-bin、mtools。
set -uo pipefail
cd "$(dirname "$0")/.."
export ARCHIE_ALLOW_LOOP=1 ARCHIE_M3_MARGIN_MB=20 PYTHONPATH=$PWD/src
W=${TEST_DIR:-/tmp/archie-boot}; mkdir -p "$W"; rm -f "$W"/*.img
PASS=0; FAIL=0
ok()  { echo "  ✔ $*"; PASS=$((PASS+1)); }
bad() { echo "  ✖ $*"; FAIL=$((FAIL+1)); }
cleanup(){ for l in $(losetup -nO NAME,BACK-FILE | awk -v w="$W" 'index($2,w)==1{print $1}'); do blockdev --setrw "$l" 2>/dev/null; losetup -d "$l"; done; }
trap cleanup EXIT
att(){ local l; l=$(losetup -fP --show "$1"); command -v udevadm >/dev/null && udevadm settle; [ -e "${l}p1" ] || partx -a "$l" 2>/dev/null; sleep 0.3; echo "$l"; }

echo "▶ 建立可開機的模擬 Windows 碟"
bash tests/make_fake_windows.sh "$W/src.img" gpt 1024 120 >/dev/null 2>&1
bash tests/install_test_bootloader.sh "$W/src.img" >/dev/null
sha256sum "$W/src.img" > "$W/src.sha"
bash tests/boot_disk.sh "$W/src.img" nvme >/dev/null && ok "來源碟本身可以開機" || bad "來源碟無法開機（測試環境有問題）"

echo "▶ 對照組：分割區 GUID 被改掉的碟應該開不了機"
cp "$W/src.img" "$W/neg.img"
sfdisk --part-uuid "$W/neg.img" 3 12345678-0000-0000-0000-000000000000 >/dev/null 2>&1
bash tests/boot_disk.sh "$W/neg.img" sata >/dev/null && bad "測試無法分辨（GUID 錯了也開機）" || ok "GUID 不同時開機失敗（測試有效）"

S=$(att "$W/src.img")
for case in "1:1100" "2:1500" "3:700"; do
  m=${case%%:*}; size=${case##*:}
  echo "▶ 方式 $m：複製到 ${size} MB 的碟，拆掉來源，只用新碟開機"
  truncate -s "${size}M" "$W/t$m.img"; T=$(att "$W/t$m.img")
  [ -e "${S}p1" ] || partx -a "$S"
  extra=""; [ "$m" = 3 ] && extra="--accept-method3"
  if python3 -m archieclone clone "$S" "$T" --method "$m" --confirm ERASE $extra > "$W/out$m.txt" 2>&1; then
    ok "複製與驗證成功"
  else
    bad "複製失敗：$(tail -2 "$W/out$m.txt")"
  fi
  blockdev --setrw "$T" 2>/dev/null; losetup -d "$T"
  if out=$(bash tests/boot_disk.sh "$W/t$m.img" sata); then
    ok "新碟單獨開機成功：$(echo "$out" | grep -ao 'ARCHIE-BOOT-OK[^A]*' | head -1)"
  else
    bad "新碟無法開機：$out"
  fi
  sha256sum -c --quiet "$W/src.sha" && ok "來源完全沒有改變" || bad "來源被改動！"
done

echo
echo "結果：通過 $PASS，失敗 $FAIL"
[ "$FAIL" = 0 ]
