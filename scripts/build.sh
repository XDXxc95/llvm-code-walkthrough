#!/bin/bash
# 用法: bash ~/llvm/notes/scripts/build.sh dbg|rel [额外的 cmake 参数...]
set -euo pipefail

MODE="${1:-dbg}"; shift || true
SRC="$HOME/llvm/llvm"
NPROC=$(nproc)

case "$MODE" in
  dbg) DIR="$HOME/llvm/build-dbg"; TYPE="RelWithDebInfo" ;;
  rel) DIR="$HOME/llvm/build-rel"; TYPE="Release" ;;
  *) echo "用法: build.sh dbg|rel"; exit 1 ;;
esac

cmake -S "$SRC" -B "$DIR" -G Ninja \
  -DCMAKE_BUILD_TYPE="$TYPE" \
  -DLLVM_ENABLE_ASSERTIONS=ON \
  -DLLVM_ENABLE_PROJECTS="clang;mlir" \
  -DLLVM_TARGETS_TO_BUILD="X86" \
  -DLLVM_USE_LINKER=lld \
  -DLLVM_PARALLEL_LINK_JOBS=2 \
  -DCMAKE_C_COMPILER_LAUNCHER=ccache \
  -DCMAKE_CXX_COMPILER_LAUNCHER=ccache \
  -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
  "$@"

ln -sf "$DIR/compile_commands.json" "$HOME/llvm/compile_commands.json" 2>/dev/null || true

echo
echo "配置完成：$DIR （$TYPE, assertions=ON, 目标 X86, 项目 clang+mlir）"
echo "建议先只编常用工具，省时间："
echo "  ninja -C $DIR opt mlir-opt  -j $NPROC"
echo "全量（约 40–90 分钟）："
echo "  ninja -C $DIR -j $NPROC"
