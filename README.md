# LLVM / MLIR 学习笔记（独立仓库）

这个目录原来是 `~/llvm` 里的 `notes/`，从 2026-12-08 起拆成独立 git 仓库：
源码仓库（`~/llvm`，分支 `study`）保持“上游源码 + MyResearch 工位”的纯净，
笔记有自己的历史和提交节奏。

## 目录

| 路径 | 内容 |
|---|---|
| `guides/` | 操作手册、验收记录、科研 Pass 工位、从源码到编译安装等长文 |
| `scripts/` | 环境切换（`env.sh`）、构建与验证脚本 |
| `plans/` | 执行计划与打卡（如 `llvm-12周-进度.md`） |
| `study/` | **权威文档源**：21 篇 Markdown（llvm/ 13 篇 + mlir/ 7 篇 + README） |
| `dist/` | 构建产物（HTML 合订本），由 `scripts/build_html.py` 生成，不进版本库 |
| `refs/` | 参考快照（CMake 缓存等），**不进版本库** |

## 约定

- 一篇文档一个文件，文件名用中文短语；改动即提交，提交信息写“为什么”。
- `refs/` 下是机器生成的快照，已在 `.gitignore` 里排除。
- 父仓库 `~/llvm` 的 `.gitignore` 已显式忽略 `notes/`，不会误提交进来。
