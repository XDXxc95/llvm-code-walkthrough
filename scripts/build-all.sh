#!/bin/bash
# 把 LLVM 仓库剩下的工具全部编出来：clang / clangd / 单元测试 / 剩余一切
#   bash ~/llvm/notes/scripts/build-all.sh              # 全套（推荐）
#   bash ~/llvm/notes/scripts/build-all.sh --no-clang   # 跳过 clang（只补小工具）
#   bash ~/llvm/notes/scripts/build-all.sh --jobs 8     # 手动指定并行度
set -u -o pipefail

BUILD="$HOME/llvm/build-dbg"
LOG="$HOME/llvm/build-all.log"
DO_CLANG=1
JOBS=""

while [ $# -gt 0 ]; do
  case "$1" in
    --no-clang) DO_CLANG=0; shift ;;
    --jobs) JOBS="$2"; shift 2 ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

[ -d "$BUILD" ] || { echo "找不到 $BUILD"; exit 1; }

# 并行度：按内存算（LLVM 重型 TU 单文件峰值 4–6 GB），绝不按核数
if [ -z "$JOBS" ]; then
  MEM_GB=$(free -g | awk '/^Mem:/{print $2}')
  JOBS=$(( MEM_GB / 2 ))
  [ "$JOBS" -gt 16 ] && JOBS=16
  [ "$JOBS" -lt 2 ] && JOBS=2
fi

ccache -M 25G >/dev/null 2>&1 || true

echo "构建目录: $BUILD"
echo "并行度:   -j $JOBS （内存 $(free -g | awk '/^Mem:/{print $2}') GB）"
echo "日志:     $LOG"
echo "开始时间: $(date '+%F %T')"
echo

start=$(date +%s)
: > "$LOG"

step() {  # step <描述> <ninja 目标...>
  local desc="$1"; shift
  local t0=$(date +%s)
  echo "▶ $desc  →  ninja $*"
  if nice -n 5 ninja -C "$BUILD" "$@" -j "$JOBS" >>"$LOG" 2>&1; then
    echo "  ✔ 完成，用时 $(( $(date +%s) - t0 )) 秒"
  else
    echo "  ✘ 失败（详见 $LOG 末尾）。常见原因：内存不够被 OOM 杀掉 →"
    echo "    重跑：ninja -C $BUILD $* -j $(( JOBS / 2 ))"
    FAILED="$*"
    return 1
  fi
}

FAILED=""

step "1/4 MLIR 附加工具（translate / runner / JIT 运行库）" \
     mlir-translate mlir-runner mlir_runner_utils mlir_c_runner_utils || true

if [ "$DO_CLANG" = "1" ]; then
  step "2/4 clang + clangd（最大的一块）" clang clangd || true
else
  echo "▶ 2/4 跳过 clang（--no-clang）"
fi

step "3/4 单元测试 + google-benchmark" unittests || true

step "4/4 其余全部目标（ninja all）" || true

echo
echo "== 结果 =="
for t in clang clang++ clangd opt llc mlir-opt mlir-translate mlir-runner lli llvm-lit FileCheck; do
  if [ -x "$BUILD/bin/$t" ]; then
    printf "  ✔ %-16s %s\n" "$t" "$(du -h "$BUILD/bin/$t" | cut -f1)"
  else
    printf "  ✘ %-16s 缺失\n" "$t"
  fi
done
echo
echo "可执行文件总数: $(find "$BUILD/bin" -maxdepth 1 -type f -perm -u+x | wc -l)"
echo "构建目录大小:   $(du -sh "$BUILD" | cut -f1)"
echo "磁盘剩余:       $(df -h / | awk 'NR==2{print $4}')"
echo "ccache:         $(ccache -s | awk '/Cache size/{print $3, $4}' | head -1)"
echo "总用时:         $(( ($(date +%s) - start) / 60 )) 分钟"

if [ -n "$FAILED" ]; then
  echo
  echo "有步骤失败：$FAILED —— 日志末尾 30 行："
  tail -30 "$LOG"
  exit 1
fi

echo
echo "全部完成。验证："
echo "  $BUILD/bin/clang --version"
echo "  $BUILD/bin/clangd --version"
