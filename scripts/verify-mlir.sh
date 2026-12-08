#!/bin/bash
M=$HOME/llvm/build-dbg/bin/mlir-opt
echo "== mlir-opt --version =="
$M --version

cat > /tmp/add.mlir <<'MLIR'
func.func @add(%a: i32, %b: i32) -> i32 {
  %c2 = arith.constant 2 : i32
  %m  = arith.muli %a, %c2 : i32
  %s  = arith.addi %m, %b : i32
  return %s : i32
}
MLIR

echo
echo "== input =="
cat /tmp/add.mlir

echo
echo "== canonicalize + cse =="
$M --pass-pipeline='builtin.module(func.func(canonicalize,cse))' /tmp/add.mlir 2>&1

echo
echo "== print-ir-after-all (前 10 行) =="
$M --mlir-print-ir-after-all /tmp/add.mlir 2>&1 | head -10

echo
echo "== generic 形式 =="
$M --mlir-print-op-generic /tmp/add.mlir 2>&1 | head -6

echo
echo "== 注册的 pass 数量 =="
$M --list-passes 2>&1 | wc -l
