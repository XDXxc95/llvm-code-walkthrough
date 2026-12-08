#!/bin/bash
# 等当前 ninja（用户手跑的 clang+clangd）结束，然后把剩下的目标全部编完
B="$HOME/llvm/build-dbg"
while pgrep -x ninja >/dev/null; do sleep 30; done
echo "[$(date '+%F %T')] 前一轮 ninja 结束，开始补编剩余目标"
nice -n 5 ninja -C "$B" -j 8
rc=$?
echo "[$(date '+%F %T')] 结束，exit=$rc，bin 里可执行文件 $(find "$B/bin" -maxdepth 1 -type f -perm -u+x | wc -l) 个，构建目录 $(du -sh "$B" | cut -f1)"
exit $rc
