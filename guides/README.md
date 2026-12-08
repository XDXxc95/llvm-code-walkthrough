# LLVM 源码工作区（WSL: ~/llvm）

这里是你的 LLVM/MLIR 源码仓库，`main` 是上游原样，`study` 是你自己的学习/科研分支。

## 目录与分支

```
~/llvm/                 ← 就是 git 仓库（179k 文件，.git 打包后约 320 MB）
  llvm/  clang/  mlir/  lld/  ...
  .upstream-version     ← 当前源码对应上游版本（23.1.7）
  notes/                ← 你的笔记与脚本（已 gitignore，不进任何分支）
```

`notes/` 里只有三个目录，根目录没有任何文件（旧路径的兼容软链已删除，命令统一写 `notes/scripts/…`）：

```
notes/
├── README.md                  ← 本文件：目录、分支、换版本、调试配方速查
├── guides/                    ← 给人读的文档
│   ├── 从源码到编译安装.md    完整实录：扩容 → 下源码 → 建仓 → CMake 逐条理由 → OOM 实测 → 验证 → VS Code
│   ├── 操作手册.md            复制即可执行：0 扩容 → 1 依赖 → 2 下源码 → … → 8 收尾
│   ├── 工具使用.md            编出来的工具怎么用：opt / mlir-opt / llc / llvm-mca / FileCheck / 插件 / 10 个坑
│   ├── 快捷指令怎么做.md      env.sh 里 llvm-on / llvm-off / llvm-status / sys 的原理与通用模板
│   ├── 验收记录.md            全量构建后的回归测试基线（check-llvm / check-mlir 均失败 0）
│   └── 科研Pass工位.md        自己加 Pass 的工位：my-stats / my-mark、接入点、测试、日常循环
├── scripts/                   ← 能直接跑的脚本
│   ├── bootstrap.sh           1–8 步一键（幂等）：bash notes/scripts/bootstrap.sh [--no-test|--no-build]
│   ├── build.sh               一键重配并构建：bash notes/scripts/build.sh dbg|rel
│   ├── build-all.sh           补齐全部目标（MLIR 附件 → clang+clangd → unittests → all）
│   ├── env.sh                 source 进来得到 llvm-on / llvm-off / llvm-status / sys
│   ├── verify-opt.sh          opt 自检（版本 / O2 折叠 / print-after-all / 自定义管道）
│   ├── verify-mlir.sh         mlir-opt 自检（版本 / canonicalize / generic 形式 / Pass 数）
│   └── wait-then-build-rest.sh 等当前 ninja 结束再接力编剩余目标
└── refs/                      ← 参考快照
    └── CMakeCache.dbg.txt     构建缓存快照（想知道当时每个 -D 是怎么展开的，看这里）
```

| 文件 | 内容 |
| --- | --- |
| `guides/从源码到编译安装.md` | **完整实录**：WSL 扩容 → 清华镜像下源码 → 建仓库与分支 → CMake 参数逐条理由 → 编译并行度与 OOM 实测 → 验证 → VS Code → 常见问题 |
| `guides/操作手册.md` | **复制即可执行**的步骤化手册：0 扩容 → 8 收尾，每步含耗时/成功判据/急救 |
| `guides/工具使用.md` | **编出来的工具怎么用**：`opt`/`mlir-opt`/`llc`/`llvm-mca`/`FileCheck` 的实际命令、调试开关、插件加载、10 个坑 |
| `guides/快捷指令怎么做.md` | `env.sh` 的写法拆解：alias/函数/脚本的区别、PATH 原理、`llvm-on`/`llvm-off` 逐行讲解、通用模板、7 个坑 |
| `guides/验收记录.md` | **验收基线**：`check-llvm` 65,770 用例、`check-mlir` 3,685 用例，均 0 失败（2026-12-03） |
| `guides/科研Pass工位.md` | **动手改 IR 的工位**：`my-stats` / `my-mark` 两个示例 Pass、6 个接入点、测试写法、日常循环 |
| `scripts/bootstrap.sh` | 上述 1–8 步的一键脚本（幂等）：`bash notes/scripts/bootstrap.sh`、`--no-test`、`--no-build` |
| `scripts/build.sh` | 一键重配并构建：`bash notes/scripts/build.sh dbg` / `rel` |
| `scripts/build-all.sh` | 一次补齐所有工具（clang、clangd、MLIR 附件、单元测试） |
| `scripts/env.sh` | `source ~/llvm/notes/scripts/env.sh` → `llvm-on` / `llvm-off` / `llvm-status` / `sys`（切的是 PATH，不装任何东西） |
| `scripts/verify-opt.sh`、`scripts/verify-mlir.sh` | 编完自检，确认 `opt`/`mlir-opt` 真的能跑 |
| `refs/CMakeCache.dbg.txt` | 上一次配置的完整缓存，排查「某个开关生效了吗」时查它 |

| 分支 | 用途 |
| --- | --- |
| `main` | 上游 LLVM 23.1.7 原样，只做「换版本」提交，别在这里改代码 |
| `study` | 你的科研分支，所有实验、改源码、加 Pass 都提交在这里 |

日常：

```bash
cd ~/llvm
git switch study          # 回去干活
git switch -c exp/mem2reg-debug   # 大实验建议再开子分支
git status --short | head
```

提交时注意：LLVM 的 `git add -A` 会扫 18 万个文件，第一次慢，之后有索引就快了；只改几个文件时用 `git add <path>` 更快。

## 换上游版本（比如 23.1.8 / 24.1.0）

```bash
cd ~/.cache/llvm-dl
VER=23.1.8
curl -fSL -O "https://mirrors.tuna.tsinghua.edu.cn/github-release/llvm/llvm-project/LLVM%20$VER/llvm-project-$VER.src.tar.xz"
mkdir -p /tmp/llvm-new && tar xf llvm-project-$VER.src.tar.xz -C /tmp/llvm-new --strip-components=1

cd ~/llvm
git switch main
rsync -a --delete --exclude .git /tmp/llvm-new/ ~/llvm/
echo "$VER" > .upstream-version
git add -A && git commit -m "import: LLVM $VER upstream source"

git switch study
git rebase main           # 或 git merge main
```

（真·上游历史这台机器拉不到：`github.com:443` 连不上，`git clone` 会失败；走清华镜像的 release 源码包是当前最稳的路。）

## 构建（Debug / RelWithDebInfo）

脚本：`notes/scripts/build.sh`，两种配置：

```bash
bash ~/llvm/notes/scripts/build.sh dbg      # 调试用：RelWithDebInfo + assertions，能 gdb、有 LLVM_DEBUG
bash ~/llvm/notes/scripts/build.sh rel      # 日常用：Release，跑测试快
```

产物在 `~/llvm/build-dbg/`、`~/llvm/build-rel/`（已 gitignore）。

关键参数与其理由：

| 参数 | 为什么 |
| --- | --- |
| `-DLLVM_ENABLE_ASSERTIONS=ON` | `assert` / `llvm_unreachable` 生效，语义违约当场指出源码行 |
| `-DCMAKE_BUILD_TYPE=RelWithDebInfo` | 有 `-g` 符号，比纯 Debug 快 3–5 倍，够 gdb 用 |
| `-DLLVM_ENABLE_PROJECTS="clang;mlir"` | 学 LLVM + MLIR 要的都在；不需要 lldb/flang 就别编，省一半时间 |
| `-DLLVM_TARGETS_TO_BUILD=X86` | 只留本机后端，省 60% 时间；要看别的后端再加 |
| `-DLLVM_USE_LINKER=lld` | 链接快很多 |
| `-DLLVM_PARALLEL_LINK_JOBS=2` | 20 核全开会 OOM（15 GB 内存），链接阶段限 2 个 |
| `ccache` | 改一个 Pass 后重编只编译那一个文件 |

只编你马上要用的目标，别 `ninja` 全量：

```bash
ninja -C ~/llvm/build-dbg opt mlir-opt
```

### 并行度：别按 CPU 核数开，按内存开

经验公式 **`ninja -j (可用内存GB / 2)`**。本机 20 核 / 20 GB（WSL 配额）：

| `-j` | 结果 |
| --- | --- |
| 20 | **OOM 被杀**：`SLPVectorizer.cpp.o` 处 `c++: fatal error: Killed signal terminated program cc1plus`。LLVM 有几个巨型 TU（`SLPVectorizer.cpp`、`SelectionDAG.cpp`、`AttributorAttributes.cpp`），单个 `cc1plus` 峰值 4–6 GB |
| 12 | 能编完，但 19 Gi 内存用满 + 14 Gi swap 在用，速度打折 |
| 8 | 从容，swap 只用了 2.3 GB。**推荐** |

被杀后不用重来：`ninja` 从断点继续，已完成的 `.o` 直接复用。

### 实测记录（LLVM 23.1.7，RelWithDebInfo + assertions，X86 only，clang;mlir）

```bash
ninja -C ~/llvm/build-dbg opt mlir-opt -j 12    # 4047 个目标，约 45 分钟
```

产物：

| 文件 | 大小 | 说明 |
| --- | --- | --- |
| `build-dbg/bin/opt` | 1.8 GB | 静态链接 + `-g` + 断言，所以这么大 |
| `build-dbg/bin/mlir-opt` | 4.9 GB | 注册了全部 MLIR 方言与 Pass |
| `build-dbg/`（整个） | 40 GB（仅 opt+mlir-opt）→ 95 GB（含测试工具）→ 239 GB（跑完 `check-*` 后约 328 GB）（含 clang/clangd/clang-tools-extra） | 换机器时 `rm -rf` 重建，别跟着仓库拷 |

自检脚本（放在 `notes/` 下）：

```bash
bash ~/llvm/notes/scripts/verify-opt.sh     # opt 版本 / O2 折叠 / print-after-all / 自定义 pipeline
bash ~/llvm/notes/scripts/verify-mlir.sh    # mlir-opt 版本 / canonicalize / generic 形式 / pass 数
```

## 调试配方

### 1) 调试某个 Pass 的内部逻辑（gdb）

```bash
cd ~/llvm/build-dbg
gdb --args ./bin/opt -passes=instcombine -S ~/demo.ll
# gdb 里
#   set pagination off
#   break llvm::InstCombinePass::run
#   run
#   bt / p op.getName() / frame 3 / list
```

源码位置：`llvm/lib/Transforms/InstCombine/InstructionCombining.cpp`。

MLIR：

```bash
gdb --args ./bin/mlir-opt --pass-pipeline='builtin.module(func.func(canonicalize))' ~/add.mlir
```

### 2) 看 Pass 内部的 DEBUG 日志（比断点快）

```bash
./bin/opt -passes=instcombine -debug-only=instcombine -S ~/demo.ll
./bin/mlir-opt --mlir-print-ir-after-all ~/add.mlir 2>&1 | less
./bin/mlir-opt --mlir-print-ir-after-change ~/add.mlir
./bin/mlir-opt --mlir-pass-statistics ~/add.mlir
```

源码里的写法：

```cpp
#define DEBUG_TYPE "my-pass"
LLVM_DEBUG(dbgs() << "visiting " << op << "\n");   // -debug-only=my-pass 才打印
```

### 3) 断言/崩溃

assertions 构建下崩溃会直接给源码 + 行号。要查内存/未定义行为，另开一个 ASan 构建（占额外 10 GB）：

```bash
cmake -S ~/llvm/llvm -B ~/llvm/build-asan -G Ninja \
  -DCMAKE_BUILD_TYPE=Debug -DLLVM_USE_SANITIZER=Address \
  -DLLVM_ENABLE_ASSERTIONS=ON -DLLVM_ENABLE_PROJECTS="mlir" \
  -DLLVM_TARGETS_TO_BUILD=X86 -DLLVM_USE_LINKER=lld -DLLVM_PARALLEL_LINK_JOBS=1
```

### 4) 单测

```bash
ninja -C ~/llvm/build-dbg check-mlir           # 全量
~/llvm/build-dbg/bin/llvm-lit -v ~/llvm/mlir/test/Dialect/arith/canonicalize.mlir
```

### 5) 编辑器

VS Code + Remote-WSL 打开 `~/llvm`，`build-dbg/compile_commands.json` 已生成，clangd 直接跳转（第一次索引 18 万文件，约几分钟，之后增量）。

## 常用一次性命令

```bash
sudo apt install -y build-essential cmake ninja-build ccache gdb lldb-21 clang-21 python3-pip
```

（`opt`/`mlir-opt` 也可以先用发行版预编译的 `llvm-21-tools` / `mlir-21-tools`，不必等源码构建完。）

## 注意

- **不要在 `/mnt/d` 上构建**：跨 Windows 文件系统慢 5–10 倍，本仓库整棵树必须在 `~/`。
- WSL 里编出来的 `.so` 插件不能给 Windows 侧 clang 用，反之亦然。
- `git config core.autocrlf` 在这个仓库已设为 `false`：LLVM 有几个测试文件依赖 CRLF，不能让 git 改写行尾。
- 仓库体积：工作树 1.5 GB + `.git` 320 MB（gc 后）；一个 Debug 构建 40 GB 起，编全所有工具后 239 GB（跑完 `check-*` 后约 328 GB）。本机根分区 1007 GB，实测已用 162 GB。
