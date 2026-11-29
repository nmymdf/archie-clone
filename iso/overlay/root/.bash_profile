# 只在第一個主控台自動啟動，其他主控台（Alt+F2）保留一般命令列
if [ "$(tty)" = /dev/tty1 ] && [ -z "$ARCHIE_STARTED" ]; then
  export ARCHIE_STARTED=1
  /usr/local/bin/archie-session
  echo
  echo "已離開「硬碟完全拷貝」。輸入 archie-session 可重新開啟，輸入 poweroff 關機。"
fi
