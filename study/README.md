# LLVM / MLIR 源码学习手册

<p class="lede">把 LLVM 与 MLIR 读成一张地图：21 篇正文按「全景 → IR → 基础设施 → Pass → 后端 → 前端驱动 → 实战排错」推进，每篇都落到可核对的 <code>文件:行号</code> 与 39 张架构图上；读完能把 LLVM 的分层切法、扩展点设计与编译期技巧搬进自己的 C++ 项目。</p>

> 目标读者：**有 1–3 年 C++ 经验、写过业务代码但没读过大型编译器项目**的工程师。
> 目的不是教你写编译器，而是让你**通过读 LLVM/MLIR 学到可迁移的 C++ 框架设计能力**：
> 分层怎么切、抽象怎么立、扩展点怎么设计、编译期元编程怎么用、超大 C++ 工程怎么组织与测试。

---

## 0. 这套文档的基线（先看这里，避免版本错位）

| 项目 | 值 |
|---|---|
| 源码版本 | **LLVM 23.1.7**（`llvm-project-23.1.7.src.tar.xz` 解包导入） |
| 源码位置（WSL） | `/home/admin/llvm`（Windows 侧：`\\wsl.localhost\Ubuntu-26.04\home\admin\llvm`） |
| 构建目录 | `build-dbg`（Ninja，`RelWithDebInfo` + assertions，`X86` target，`clang;clang-tools-extra;mlir`） |
| 本机工具链切换 | `llvm-on` → 自建版 23.1.7；`llvm-off` → 安装版 llvm-21（21.1.8） |
| 文档规模基线 | `llvm/include` 2182 个 `.h` / 55.3 万行；`llvm/lib` 4996 文件 / 352 万行；`mlir/include/mlir/IR` 89 文件 / 3.75 万行；`mlir/lib/Dialect` 795 文件 / 33.6 万行；MLIR 内置 dialect 46 个 |

> 统计口径：文件数用 `find <dir> -type f | wc -l`，行数用 `find <dir> -type f -print0 | xargs -0 cat | wc -l`。
> `llvm/include` 一行只计 `.h`（2182 个）；同目录另有 128 个 `.inc/.def/.td` 生成/声明文件，若一并计入是 2338 个文件 / 66.8 万行。
> `mlir` 两行计入目录下全部文件（如 `mlir/include/mlir/IR` 的 89 个文件里含 `.h/.td/.inc`）。

所有 `文件:行号` 引用都按这个版本核对过。换版本后行号会漂移，**类名与文件名一般不会变**，请以名字为准重新定位。

---

## 0.1 单文件离线阅读版

`dist/llvm-mlir-study.html`（4.60 MB，双击即开）是这套文档的**合订本**：21 篇全文内嵌、39 张架构图用内嵌的 Mermaid 离线渲染、596 个小节可全文搜索、支持深浅色与打印成 PDF，不联网也能用。

排版沿用 `longform-doc` 那套版式语言：暖纸底色 + 点阵、衬线正文 17px/1.86、无衬线标题、青色主调（`#0e7490`）配琥珀色标记（`#b45309`）、章号徽标、卡片化表格与架构图、深色代码块。

改完任何 `.md` 后重新生成：

```bash
python3 scripts/build_html.py     # 在 notes 仓库根目录运行，输出 dist/llvm-mlir-study.html
```

两个已知的坑（构建脚本已处理）：

- 用 PowerShell `Set-Content` 写 `.md` 会留下 UTF-8 BOM，Markdown 解析器会把首行 `# 标题` 当成普通段落（`llvm/04` 曾整篇标题显示成一行带 `#` 的文字）。脚本按 `utf-8-sig` 读并剥离 BOM；新写文件请用编辑器或 `write` 工具保存为无 BOM。
- Mermaid 的 `sequenceDiagram` 不支持 `<>` 泛型，用全角括号（`AnalysisManager＜IRUnitT＞`），否则渲染报词法错误。

### 横向基准（改版式时必须重新量）

三块内容共用一条左基准线，右缘只留一档留白。数值是设计约束，不是巧合：

| 位置 | 值 | 生成方式 |
|---|---|---|
| 顶栏品牌 / 目录分组标题 / 目录条目 | `left = 24px` | `#top{padding-left:24px}`、`#side{padding-left:24px}`、`#side .grp{margin-left:0}`、`#side a.doc{padding-left:0}` |
| 正文左缘 | `288 + 34 = 322px` | 目录栏固定 288，`#main{padding-left:34px}` 作栏间距 |
| 正文右缘 = 主题按钮右缘 | `视口 − 40px` | `#main{margin-right:40px}`，顶栏 `padding-right:40px` |

CSS 的先后顺序会让覆盖失效（后写的规则赢，且特异性相同时不看"哪块更合理"），所以**不能凭截图判断**，要逐栏量：

```bash
# 起一个带调试端口的无头浏览器，再逐栏取左/右缘
node tools/cdp.mjs http://127.0.0.1:9334 "(()=>{const L=s=>Math.round(document.querySelector(s).getBoundingClientRect().left);const R=s=>Math.round(document.querySelector(s).getBoundingClientRect().right);return JSON.stringify({brand:L('.brand'),tocGrp:L('#side .grp'),tocDoc:L('#side a.doc'),artL:L('article'),artR:R('article'),themeR:R('#themebtn')})})()"
```

期望：`brand / tocGrp / tocDoc` 三者相等（24），`artR === themeR`，且 `document.documentElement.scrollWidth <= innerWidth`（无横向溢出）。


---

## 1. 目录清单与阅读顺序

```text
study/
├── README.md                      ← 你正在读的这份（导航 + 规范 + 术语表）
├── llvm/
│   ├── 01-全景架构.md              分层、组件边界、一次编译的完整生命周期
│   ├── 02-核心IR模型.md            Module/Function/BasicBlock/Instruction/Value/Use/Type
│   ├── 03-ADT与基础设施.md         StringRef/SmallVector/DenseMap/APInt/cast/Error/Expected
│   ├── 04-Pass框架与优化流水线.md   New PM、AnalysisManager、PreservedAnalyses、PassBuilder
│   ├── 05-后端代码生成.md          TargetMachine/ISel/SelectionDAG/GlobalISel/MIR/MC/寄存器分配
│   ├── 06-Clang前端与驱动.md       AST/Driver/Diagnostics/CodeGen，以及"前端如何接后端"
│   ├── 07-TableGen与构建系统.md    TableGen DSL、.td 驱动开发、CMake/Monorepo 组织
│   ├── 08-设计思想与可复用模式.md   22 个可抄进自己项目的模式 + 反面教材
│   ├── 09-测试调试与工程实践.md    lit/FileCheck/单元测试/llvm-reduce/调试手段
│   ├── 10-源码阅读路线.md          8 周计划、按能力查表、常见陷阱
│   ├── 11-工作实战：问题、案例与技巧.md  12 个真实排错问答 + 技巧速查（本机实测）
│   ├── 12-阅读执行表：36 次任务与进度.md  12 周 × 36 次 × 90 分钟，可打勾的清单
│   └── 13-工程能力训练：从读实现到搭框架.md  决策卡、五件套、12 条评审清单、三个项目
└── mlir/
    ├── 01-设计哲学与全景.md        MLIR 要解决什么问题、与 LLVM IR 的关系
    ├── 02-Operation为中心的IR模型.md  Op/Region/Block/Value/Attribute/Type 的统一建模
    ├── 03-Dialect与ODS.md          Dialect 定义、ODS/TableGen、生成代码怎么读
    ├── 04-Pass与Rewrite基础设施.md  PassManager、PatternRewriter、GreedyRewrite、Canonicalization
    ├── 05-Interfaces与Traits.md    接口即能力、trait 的编译期约束、扩展点设计
    ├── 06-DialectConversion与Bufferization.md  类型转换框架、部分转换、内存模型落地
    └── 07-MLIR源码阅读路线.md      分层阅读法、按需求索
```

### 三条推荐路线

**路线 A：只想学框架设计（约 6 小时）**
`llvm/01` → `llvm/08` → `llvm/04` → `llvm/03` → `mlir/01` → `mlir/05` → `mlir/02`

> 这条路线刻意跳过语法细节，专门看"为什么这样抽象"。读完能回答：一个 2 万行以上的 C++ 项目，如何在不引入虚函数地狱的前提下做开放扩展。

**路线 B：要动手改 LLVM / 写 Pass（约 3 天）**
`llvm/01` → `llvm/02` → `llvm/03`（查表用）→ `llvm/04` → `llvm/07` → `llvm/09` → `llvm/10` → `llvm/11`（卡住时按症状查）

**路线 C：要做 MLIR 方言 / 编译器前端（约 4 天）**
`llvm/01`（只读第 2、3 节）→ `llvm/02` → `mlir/01` → `mlir/02` → `mlir/03` → `mlir/04` → `mlir/06`

### 怎么用：先选场景，再按 90 分钟走

这套文档不是"从头读到尾的书"，是**四份材料 + 一个进度页**，按场景拆开用：

| 场景 | 打开 | 怎么用 | 结束标志 |
|---|---|---|---|
| 第一次上手 | 本页 §1 的路线 | 选一条路线，只读 01 篇 | 能不看文档画出三层分层图 |
| 每周执行 | `llvm/12` + `notes/plans/llvm-12周-进度.md` | 按当周任务卡读、跑、答 | 三个问题答得出，打卡表打勾 |
| 卡在报错或概念 | `llvm/11`（Q1–Q12 + §8.3 调试技巧） | 按症状倒查，不要按篇顺读 | 得到一条可复现命令 |
| 想练设计与搭框架 | `llvm/13` | 写决策卡，做 P1–P3 | 卡里有"代价"行 / 代码能加第 5 个扩展 |

一次 90 分钟固定五段（`llvm/12 §3`）：

```text
0–10   合上文档复述上次结论，画 2 层图
10–40  只读任务卡给的 文件:行，上下各 150 行，别从文件头读
40–70  跑卡片里的命令，输出原样贴（不要转述）
70–85  三个问题各写一行；答不出就写"卡在 X:行"
85–90  git commit，信息带 W<周>-<次>
```

三种检索方式，按速度从快到慢：

1. **HTML 搜索**（合订本左侧搜索框）：找概念、找"哪篇讲过"。
2. **`文件:行` 锚点**：每篇末尾有「源码锚点」表，直接跳源码，不依赖目录。
3. **notes 仓库**：`git -C ~/llvm/notes log --grep W4-` 找自己当时怎么答的。

五个最常见的误用：

1. 把 21 篇当书从头读到尾——读到第 6 篇就停了。**一次只读一个锚点簇**。
2. 只跑不记——一个月后只记得"跑过"。**输出必须原样进笔记**。
3. 跳过 §0 的基线直接看行号——版本一变锚点全错。**先核对 `opt --version` 是 23.1.7**。
4. 用目录顺序代替能力顺序——01→02→03 是文档顺序，不是你的顺序。
5. 把 13 篇当读物——13 篇是**项目说明**，不动手等于没读。

**今天只做三件事（15 分钟）**：`opt --version` 确认 23.1.7；打开 `llvm/12` §4 看 W1-1 长什么样；在 `notes/plans/llvm-12周-进度.md` 里把 W1-1 标成进行中。

---

## 2. 每篇文档的统一结构（读的时候可以跳）

每篇都按同一骨架写，方便横向对比"LLVM 和 MLIR 在同一个问题上怎么做不同选择"：

1. **一句话定位** + 读完后你能回答的 5 个问题
2. **架构图**（Mermaid，含数据流与依赖方向）
3. **关键抽象**：类/接口清单，每个都给 `文件:行号` 与设计意图
4. **一次真实执行路径**：从入口函数跟到出口，带调用链
5. **为什么这样设计**：候选方案对比、被否决的做法、代价与坑
6. **可迁移到你自己项目的结论** + 源码锚点表

> 第 5 节是重点：LLVM 的每个"怪设计"背后都有具体约束（编译时间、ABI、增量构建、下游兼容）。看不懂设计时，先找约束。

> **骨架例外条款**：第 1–6 节是**必备骨架**，标题与编号不得改动；结论篇/路线篇（`llvm/08`、`llvm/10`）与案例篇（`llvm/11`）可在第 6 节之后追加 7–9 节扩展，但 1–6 的标题与编号不变；第 3–5 节内部可按需拆成 `### 3.x`（与其余各篇一致），`mlir/06` 因覆盖两个基础设施拆得最细。

---

## 3. 阅读这套文档的约定

### 3.1 代码与路径

- 路径一律相对源码根 `/home/admin/llvm`，例如 `llvm/include/llvm/IR/Value.h:1`。
- 代码块语言标注：`cpp` / `td`（TableGen）/ `cmake` / `llvm-ir` / `mlir` / `bash` / `text`。
- `text` 专用于**输出、目录树、命令行转录**等纯文本块（它们不是可执行代码，不该标 `bash`）。
- 只贴**能说明设计**的片段，通常是 5–25 行；完整实现请自己按锚点跳转。

### 3.2 图表

统一用 Mermaid，保证在 VS Code / GitHub / 语雀里都能渲染：

```mermaid
flowchart LR
  A[源码 .c] --> B[Clang 前端]
  B --> C[LLVM IR]
  C --> D[中端 Pass]
  D --> E[后端 ISel]
  E --> F[机器码 .s/.o]
```

- 依赖方向：**箭头指向"被依赖方"**（A --> B 表示 A 依赖 B）。
- 分层图用 `flowchart TB` + `subgraph`；时序用 `sequenceDiagram`；状态机用 `stateDiagram-v2`。
- 图里不塞超过 12 个节点，超过就拆成两张。

### 3.3 术语

首次出现的英文术语保留原文并给中文，之后中英混用不重复解释：

| 英文 | 中文 / 说明 |
|---|---|
| IR (Intermediate Representation) | 中间表示 |
| SSA (Static Single Assignment) | 静态单赋值：每个值只被定义一次 |
| Pass | 一趟变换/分析（有输入有输出的处理单元） |
| Analysis | 只读计算，结果可被多个 Pass 复用 |
| Dialect | 方言：MLIR 中一组 Operation/Type/Attribute 的命名空间 |
| ODS (Operation Definition Specification) | 用 TableGen 声明式定义 Operation 的机制 |
| Lowering | 降低：从高层抽象换到低层抽象 |
| Legalization | 合法化：把目标不支持的指令/类型替换成支持的 |
| DAG | 有向无环图（SelectionDAG 的载体） |

---

## 4. 事实核对规则（这套文档的可信度承诺）

1. **类名、文件名、函数签名**：全部在 23.1.7 源码树里 grep 过。
2. **行号**：写作时用 `grep -n` / `sed -n` 实际定位，不是凭记忆。
3. **"LLVM 这样做是因为……"** 这类因果判断：优先引用 `llvm/docs/*.rst`、`mlir/docs/*.md` 里作者自己的表述；没有官方表述的，明确写成"常见解释/我们的推断"。
4. **性能数字、规模数字**：要么来自本机实测（并注明怎么测的），要么不写。
5. 过期或已废弃的写法（如 legacy PassManager）会标注 **【已废弃】**，并给出替代方案。

---

## 5. 快速自查：读完这套文档你应该能回答

- [ ] 为什么 LLVM IR 是 SSA 的？SSA 让哪些优化变简单、哪些变难（phi 节点）？
- [ ] `Value` / `User` / `Use` 三者为什么用侵入式链表而不是 `shared_ptr`？
- [ ] New PassManager 相比 Legacy 到底改了什么？`PreservedAnalyses` 为什么能提速？
- [ ] 一个 `Analysis` 的结果什么时候失效？`invalidate()` 的默认实现为什么是"全失效"？
- [ ] LLVM 如何在不使用 RTTI 的情况下做 `dyn_cast`？`classof` 的编译期开销在哪？
- [ ] TableGen 为什么值得引入一门 DSL？它把什么工作从运行时挪到了构建期？
- [ ] SelectionDAG 与 GlobalISel 的分工与取舍？
- [ ] MLIR 的 `Operation` 为什么是"万能的"？它如何避免 LLVM IR 那种"加个新指令要改几十处"的问题？
- [ ] MLIR 的 Pattern Rewrite 如何保证改写安全（listener、IR 不变式）？
- [ ] Interface 相比虚基类/模板特化，在"跨方言扩展"上赢在哪？

---

## 6. 学习产出建议（把"读"变成"会"）

读完 `llvm/04` 后，用 `llvm/lib/Transforms/MyResearch/MyResearch.cpp` 这份本仓库已有的骨架 pass 做练习：

> 注：`my-mark` / `my-stats` / `MyResearch` 是本仓库为教学新增的实验 pass，**不在上游 LLVM 23.1.7 中**；拿官方 tarball 对不上是正常的，`llvm/04` 里有同样的标注。

```bash
llvm-on                                  # 切到自建版 23.1.7
cd /home/admin/llvm
./build-dbg/bin/opt -passes=my-stats -disable-output llvm/test/Transforms/MyResearch/stats.ll
./build-dbg/bin/opt -passes=my-mark -my-mark-threshold=2 -S llvm/test/Transforms/MyResearch/mark.ll
```

读完 `mlir/03` 后，照着 `mlir/examples/standalone` 建一个最小 dialect，跑通 `mlir-opt --my-dialect`。

> 只读不写，两周后只剩"好像很厉害"的印象；写一个 50 行的 pass 或一个空 dialect，才是真的学到了。
