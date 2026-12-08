#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 TEMPLATE-llvm.md 生成 notes/llvm/ 下 10 个骨架文件。

用法（在工作区根目录）：python llvm-mlir-study/notes/_tools/make_note_skeletons.py
已存在的文件不会被覆盖（保证笔记不丢）。
"""
from pathlib import Path

HERE = Path(__file__).resolve().parent           # notes/_tools
NOTES = HERE.parent                              # notes
TEMPLATE = NOTES / "TEMPLATE-llvm.md"
OUT = NOTES / "llvm"

DOCS = [
    ("01", "全景架构"),
    ("02", "核心IR模型"),
    ("03", "ADT与基础设施"),
    ("04", "Pass框架与优化流水线"),
    ("05", "后端代码生成"),
    ("06", "Clang前端与驱动"),
    ("07", "TableGen与构建系统"),
    ("08", "设计思想与可复用模式"),
    ("09", "测试调试与工程实践"),
    ("10", "源码阅读路线"),
]


def main() -> None:
    tpl = TEMPLATE.read_text(encoding="utf-8")
    OUT.mkdir(parents=True, exist_ok=True)
    made, skipped = [], []
    for num, name in DOCS:
        stem = f"{num}-{name}"
        target = OUT / f"{stem}.md"
        if target.exists():
            skipped.append(target.name)
            continue
        body = (tpl
                .replace("{{TITLE}}", f"LLVM {num} · {name}")
                .replace("{{DOC}}", f"[{stem}.md](../../llvm/{stem}.md)"))
        target.write_text(body, encoding="utf-8")
        made.append(target.name)
    print(f"created {len(made)}: {', '.join(made) if made else '-'}")
    if skipped:
        print(f"skipped {len(skipped)} (already exists): {', '.join(skipped)}")


if __name__ == "__main__":
    main()
