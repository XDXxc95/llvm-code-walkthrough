#!/bin/bash
OPT=$HOME/llvm/build-dbg/bin/opt
echo "== opt --version =="
$OPT --version

cat > /tmp/a.ll <<'IR'
define i32 @f(i32 %x) {
  %a = mul i32 %x, 2
  %b = add i32 %a, 0
  ret i32 %b
}
IR

echo
echo "== input =="
cat /tmp/a.ll

echo
echo "== after default<O2> =="
$OPT -passes='default<O2>' -S /tmp/a.ll -o - 2>&1

echo
echo "== print-after-all (前 12 行) =="
$OPT -passes='default<O2>' -print-after-all -disable-output /tmp/a.ll 2>&1 | head -12

echo
echo "== custom pipeline =="
$OPT -passes='function(mem2reg,instcombine)' -S /tmp/a.ll -o - 2>&1
