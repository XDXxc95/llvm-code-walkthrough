#!/bin/bash
# 用法：source ~/llvm/notes/scripts/env.sh
# 本文件只定义函数，不改你现有的 PATH；用 llvm-on / llvm-off 显式切换。
#
# 两个可切换的工具链：
#   【自建版】$LLVM_BIN      = ~/llvm/build-dbg/bin（LLVM 23.1.7，断言构建）
#   【安装版】$LLVM_SYS_BIN  = 系统包安装的 /usr/lib/llvm-<ver>/bin（apt install llvm-21）
# 两者都进 PATH 会互相遮蔽，所以 llvm-on 会先把系统目录摘掉，llvm-off 再换回来。

LLVM_SRC="$HOME/llvm"
LLVM_BIN="$LLVM_SRC/build-dbg/bin"

# 自动找系统装的最新一版 llvm（没有就留空）
LLVM_SYS_BIN=$(ls -d /usr/lib/llvm-*/bin 2>/dev/null | sort -V | tail -1)
export LLVM_SRC LLVM_BIN LLVM_SYS_BIN

# --- 内部：把某个目录从 PATH 里摘掉 ---
_llvm_path_drop() {
  local dir="$1"
  [ -n "$dir" ] || return 0
  PATH=$(printf '%s' "$PATH" | tr ':' '\n' | grep -vxF "$dir" | paste -sd:)
  export PATH
}

# --- 内部：逐个工具报告「谁在生效」 ---
_llvm_report() {
  local title="$1" t p v
  printf '%s\n' "$title"
  printf '  %-16s %-46s %s\n' "工具" "解析到的路径" "版本/来源"
  printf '  %-16s %-46s %s\n' "----------------" "----------------------------------------------" "---------"
  for t in opt llc clang clang++ mlir-opt mlir-translate llvm-lit; do
    p=$(command -v "$t" 2>/dev/null)
    # 安装版把 lit 叫 lit（llvm-21-tools），自建版叫 llvm-lit，这里互相兜底
    [ -z "$p" ] && [ "$t" = "llvm-lit" ] && p=$(command -v lit 2>/dev/null)
    if [ -z "$p" ]; then
      v="未安装 / 未编出"
      p="-"
    else
      v=$("$p" --version 2>/dev/null | sed -n 's/.*version \([0-9][0-9.]*\).*/\1/p' | head -1)
      [ -z "$v" ] && v=$("$p" --version 2>/dev/null | head -1 | cut -c1-24)
      [ -z "$v" ] && v="?"
      case "$p" in
        "$LLVM_BIN"/*)     v="$v  自建" ;;
        "$LLVM_SYS_BIN"/*) v="$v  安装" ;;
        *)                 v="$v  系统" ;;
      esac
    fi
    printf '  %-16s %-46s %s\n' "$t" "$p" "$v"
  done
}

# --- 切到自建版 ---
llvm-on() {
  case ":$PATH:" in
    *":$LLVM_BIN:"*) _llvm_report "已经在用【自建版】（PATH 已包含 $LLVM_BIN）" ; return 0 ;;
  esac
  if [ ! -x "$LLVM_BIN/opt" ]; then
    echo "找不到可执行的 $LLVM_BIN/opt（构建目录还没生成？先跑 notes/scripts/build.sh dbg）" >&2
    return 1
  fi
  _llvm_path_drop "$LLVM_SYS_BIN"     # 摘掉安装版，免得它挡在前面
  export PATH="$LLVM_BIN:$PATH"
  _llvm_report "✔ 已切换到【自建版】LLVM 23.1.7（断言构建）：$LLVM_BIN"
}

# --- 切回安装版（apt 装的 llvm-21） ---
llvm-off() {
  local before
  before=$(command -v opt 2>/dev/null)
  case ":$PATH:" in
    *":$LLVM_BIN:"*) ;;
    *) _llvm_report "本来就不在用【自建版】（PATH 里没有 $LLVM_BIN）"; return 0 ;;
  esac
  _llvm_path_drop "$LLVM_BIN"
  if [ -n "$LLVM_SYS_BIN" ] && [ -x "$LLVM_SYS_BIN/opt" ]; then
    _llvm_path_drop "$LLVM_SYS_BIN"
    export PATH="$LLVM_SYS_BIN:$PATH"
    _llvm_report "✔ 已切换到【安装版】$(basename "$(dirname "$LLVM_SYS_BIN")")：$LLVM_SYS_BIN"
  else
    local after
    after=$(command -v opt 2>/dev/null)
    _llvm_report "✔ 已摘掉【自建版】：裸名 opt 从 ${before:-无} 变为 ${after:-（无，先 apt install llvm-21 装个安装版）}"
  fi
}

# --- 只看不改 ---
llvm-status() { _llvm_report "当前生效的工具："; }

# --- 用干净系统 PATH 跑一条命令，不动当前 shell ---
sys() { env PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" "$@"; }

# 从 ~/.bashrc 自动 source 时设 LLVM_ENV_QUIET=1，避免每次开终端都刷两行提示。
if [ -z "$LLVM_ENV_QUIET" ]; then
  echo "已加载 llvm 工具切换函数：llvm-on / llvm-off / llvm-status / sys <cmd>"
  echo "当前状态：$(case ":$PATH:" in *":$LLVM_BIN:"*) echo "自建版（$LLVM_BIN）";; *) echo "安装/系统默认（未使用自建版）";; esac)"
fi
