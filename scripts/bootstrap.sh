#!/usr/bin/env bash
# LLVM / MLIR 一键搭建：装依赖 → 下源码 → 建仓 → 配置 → 编译 → 验证 → 测试
# 用法：
#   bash bootstrap.sh               完整流程（含测试）
#   bash bootstrap.sh --no-test     跳过测试套件
#   bash bootstrap.sh --no-build    只准备源码与仓库
# 幂等：已完成的步骤会自动跳过。
set -euo pipefail

VER="${LLVM_VER:-23.1.7}"
ROOT="${LLVM_ROOT:-$HOME/llvm}"
BUILD="$ROOT/build-dbg"
CACHE="$HOME/.cache/llvm-dl"
MIRROR="https://mirrors.tuna.tsinghua.edu.cn/github-release/llvm/llvm-project"
JOBS=$(( $(free -g | awk '/^Mem:/{print $2}') / 2 ))
[ "$JOBS" -lt 1 ] && JOBS=1

DO_BUILD=1; DO_TEST=1
for a in "$@"; do
  case "$a" in
    --no-test)  DO_TEST=0 ;;
    --no-build) DO_BUILD=0; DO_TEST=0 ;;
    *) echo "未知参数: $a"; exit 2 ;;
  esac
done

step() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
ok()   { printf '\033[0;32m    ✓ %s\033[0m\n' "$*"; }

step "0) 检查 WSL 资源"
free -h | sed -n '2,3p'
MEM_GB=$(free -g | awk '/^Mem:/{print $2}')
echo "    内存 ${MEM_GB} GB → 并行度 -j $JOBS"
[ "$MEM_GB" -lt 10 ] && echo "    ⚠ 内存偏小，建议先在 Windows 侧调大 .wslconfig（见操作手册步骤 0）"

step "1) 安装依赖"
sudo apt update -qq
sudo apt install -y -qq cmake ninja-build ccache lld gdb git curl xz-utils
# ccache 默认上限 5 GB，装不下 LLVM 全量对象，会导致二次编译仍然全部 miss
ccache -M 25G >/dev/null
ok "cmake $(cmake --version | head -1 | awk '{print $3}') / ninja $(ninja --version) / $(ld.lld --version | awk '{print $1, $2}')"

step "2) 下载源码 LLVM $VER"
mkdir -p "$CACHE"
TAR="$CACHE/llvm-project-$VER.src.tar.xz"
if [ -s "$TAR" ] && [ "$(stat -c%s "$TAR")" -gt 100000000 ]; then
  ok "已存在：$(du -h "$TAR" | cut -f1)"
else
  curl -fL --retry 3 -o "$TAR" "$MIRROR/LLVM%20$VER/llvm-project-$VER.src.tar.xz"
  ok "下载完成：$(du -h "$TAR" | cut -f1)"
fi

step "3) 建立仓库 $ROOT"
if [ -d "$ROOT/.git" ]; then
  ok "仓库已存在，跳过导入"
else
  mkdir -p "$ROOT"
  tar -xJf "$TAR" -C "$ROOT" --strip-components=1
  cd "$ROOT"
  echo "$VER" > .upstream-version
  git init -q
  git config core.autocrlf false
  git add -A
  git commit -q -m "import: LLVM $VER upstream source (llvm-project-$VER.src.tar.xz)"
  git branch -m main
  git checkout -q -b study
  cat >> .git/info/exclude <<'EOF'
build*/
notes/
*.o
*.so
.DS_Store
.vscode/
EOF
  ok "已建仓：main=上游原样，study=学习分支"
fi
cd "$ROOT"
git config core.autocrlf false
ok "分支 $(git branch --show-current)，工作树 $(git status --porcelain | wc -l) 处改动"

step "4) CMake 配置（断言版 RelWithDebInfo，X86，clang+mlir）"
if [ -f "$BUILD/build.ninja" ]; then
  ok "已有配置，跳过（要重配请先 rm -rf $BUILD）"
else
  cmake -S "$ROOT/llvm" -B "$BUILD" -G Ninja \
    -DCMAKE_BUILD_TYPE=RelWithDebInfo \
    -DLLVM_ENABLE_ASSERTIONS=ON \
    -DLLVM_ENABLE_PROJECTS="clang;mlir" \
    -DLLVM_TARGETS_TO_BUILD="X86" \
    -DLLVM_USE_LINKER=lld \
    -DLLVM_PARALLEL_LINK_JOBS=2 \
    -DCMAKE_C_COMPILER_LAUNCHER=ccache \
    -DCMAKE_CXX_COMPILER_LAUNCHER=ccache \
    -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
  ln -sfn "$BUILD/compile_commands.json" "$ROOT/compile_commands.json"
fi

if [ "$DO_BUILD" -eq 1 ]; then
  step "5) 编译 opt + mlir-opt（-j $JOBS，约 45 分钟）"
  if [ -x "$BUILD/bin/opt" ] && [ -x "$BUILD/bin/mlir-opt" ]; then
    ok "已存在，跳过"
  else
    ninja -C "$BUILD" opt mlir-opt -j "$JOBS" || {
      echo "    ✗ 编译失败：若为 OOM（Killed signal ... cc1plus），降并行度续跑："
      echo "      ninja -C $BUILD opt mlir-opt -j $((JOBS/2>1?JOBS/2:1))"
      exit 1
    }
  fi
fi

step "6) 验证"
"$BUILD/bin/opt" --version | sed 's/^/    /'
"$BUILD/bin/mlir-opt" --version | sed 's/^/    /'

cat > /tmp/_bs_a.ll <<'IR'
define i32 @f(i32 %x) {
  %a = mul i32 %x, 2
  %b = add i32 %a, 0
  ret i32 %b
}
IR
OUT=$("$BUILD/bin/opt" -passes='default<O2>' -S /tmp/_bs_a.ll -o -)
echo "$OUT" | grep -q 'shl i32 %x, 1' && ok "opt 把 *2 折叠成 shl" || { echo "    ✗ opt 输出异常："; echo "$OUT"; exit 1; }

NPASS=$("$BUILD/bin/mlir-opt" --list-passes | wc -l)
ok "mlir-opt 可用 Pass 数：$NPASS"

if [ "$DO_TEST" -eq 1 ]; then
  step "7) 编测试工具并跑 InstCombine 套件（首次约 12 分钟）"
  ninja -C "$BUILD" check-llvm-transforms-instcombine -j "$JOBS"
  ok "InstCombine 测试通过（Failed Tests 未出现）"
fi

step "8) 收尾"
grep -q 'alias optdbg=' "$HOME/.bashrc" 2>/dev/null || cat >> "$HOME/.bashrc" <<EOF

# LLVM 自建版
alias optdbg="$BUILD/bin/opt"
alias mlirdbg="$BUILD/bin/mlir-opt"
EOF
du -sh "$BUILD" | sed 's/^/    build 目录：/'
ccache -s 2>/dev/null | head -4 | sed 's/^/    /' || true

printf '\n\033[1;32m全部完成。\033[0m\n'
echo "  opt      : $BUILD/bin/opt"
echo "  mlir-opt : $BUILD/bin/mlir-opt"
echo "  笔记     : $ROOT/notes/"
