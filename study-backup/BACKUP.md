# 学习文档备份

- 来源：`D:\XC_workspace\DSH_agent_workspace\llvm-mlir-study`
- 备份时间：2026-12-08 10:23:56 +0800
- 文档：19 个 `.md`（README + llvm/ + mlir/），共 9122 行
- 产物：`llvm-mlir-study.html`，4743248 字节
  - SHA256：`71ef29a816a94d93d7f58111887bc8cd5767a96062f26c21e8e5f11ccc7f681f`
- 文档集整体 SHA256（所有 .md 排序后合并再哈希）：`4007607528a0c567eabf9df9920dce67a43b485d4fd0892745b056022de09e8a`

## 用途

给"读文档"这件事留一份可回溯的快照：笔记仓库的提交与文档版本一一对应。
重新同步用：

```bash
rsync -a --delete /mnt/d/XC_workspace/DSH_agent_workspace/llvm-mlir-study/ \
  --exclude '_scratch' ~/llvm/notes/study-backup/
```

注意：本目录是**镜像**，不是工作副本；要改文档请改源目录再同步过来。
