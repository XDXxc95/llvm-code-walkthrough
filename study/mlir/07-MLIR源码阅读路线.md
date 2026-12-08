# 07 MLIR 源码阅读路线：分层地图与按需倒查

> 版本基线：LLVM 23.1.7。行号在 `/home/admin/llvm` 下实取；命令在 `build-dbg/bin/` 下实跑。

## 1. 一句话定位

MLIR 源码有 100 万行量级，直接通读必然迷路。可行的路线只有一条：**先建立"层"的概念，再按"我要做什么"倒查**。这一篇给的是分层地图、6 周排期、按需求的索引表，以及一份把坑先踩完的清单。

读完你应该能回答：

1. 打开 `mlir/` 目录，怎么在 5 分钟内判断"我要找的东西在哪一层"？
2. 为什么读 MLIR 要先读 TableGen 生成的 `.inc`，而不是先读 C++ 实现？
3. `mlir-opt` 从 `main` 到某个 pass 的 `runOnOperation`，中间有哪几个必经文件？
4. 加一个 op / 加一个 pass / 接 LLVM 后端，三条路径的第一站分别是哪个文件？
5. 哪些错误是"编译能过但运行期静默错"的？这类错误怎么在写代码时就避开？

## 2. 架构图：知识依赖关系

```mermaid
flowchart TB
  subgraph L0["L0 容器层"]
    A1["Operation / Block / Region / Value"]
    A2["MLIRContext / Dialect 注册 / Parser / AsmPrinter / Verifier"]
  end
  subgraph L1["L1 定义层"]
    B1["BuiltinOps.td / ArithOps.td / ..."] --- B2["mlir-tblgen 生成 .h.inc / .cpp.inc"]
    B2 --- B3["OpDefinition.h 的 trait 与 op 包装"]
  end
  subgraph L2["L2 变换层"]
    C1["PassManager / OpPassManager"] --- C2["PatternRewriter / greedy driver"]
    C2 --- C3["Canonicalizer / CSE / Linalg transforms"]
  end
  subgraph L3["L3 跨界层"]
    D1["ConversionTarget / TypeConverter"] --- D2["DialectConversion 引擎<br/>OneShot Bufferize / BufferizableOpInterface"]
  end
  subgraph L4["L4 驱动层"]
    E1["mlir-opt / mlir-translate<br/>mlir-tblgen / mlir-pdll / C API / Python"]
  end
  A1 --- A2
  L0 --> L1
  L1 --> L2
  L2 --> L3
  L3 --> L4
```

箭头是**依赖方向**：L1 的 op 定义依赖 L0 的 `Operation`；L2 的 pass 依赖 L1 的 op；L3 的 conversion 依赖 L2 的 rewriter；L4 的工具把前四层串起来。

阅读顺序的建议与依赖方向**相反**：从 L0 往上读是"打地基"，从 L4 往下读是"带着问题找答案"。两种都行，但不要横着读（比如"我把所有 dialect 都读一遍"）——那是纯浪费。

## 3. 关键抽象：分层阅读法

### 3.0 开工前：三分钟定位一个符号

读源码 80% 的时间花在"这个东西在哪"。MLIR 的命名高度规律，用三条 grep 就能定位绝大多数符号。**不要**用 IDE 的全局符号搜索（会命中几万个 `get`），用带上下文的定向 grep：

```bash
# 1. 找类的定义（不是使用点）
grep -rn "^class Operation" mlir/include/mlir/IR/
# 2. 找虚函数/钩子的实现点
grep -rn "void .*::runOnOperation" mlir/lib/Transforms/ | head
# 3. 找某个 flag/pass 名的注册点（名字是字符串，定义处一定有引号）
grep -rn '"one-shot-bufferize"' mlir/include/ mlir/lib/ | head
```

三条经验：

- **类定义在 `include/`，实现在 `lib/`，注册在 `tools/` 或 `lib/*/IR/*.cpp` 的 `initialize()`**。这条对应关系在 MLIR 里几乎无例外。
- **op 的名字字符串只出现在 `.td` 里**。想找 `linalg.matmul` 的定义，grep `"matmul"` 且限定 `*.td`，一次命中。
- **生成物不要 grep**（`build-dbg/` 下），除非你在排查"生成器到底产出了什么"。生成物里的符号名和源码里的一一对应，但行号没有意义。

### 3.1 L0 容器层（IR core）

| 入口文件 | 行数 | 读什么 |
|---|---|---|
| `mlir/include/mlir/IR/Operation.h` | 1232 | op 的四个"槽"：operands `:371`、results、attributes、regions；`getBlock()` `:230`、`getParentRegion()` `:247` |
| `mlir/include/mlir/IR/OperationSupport.h` | — | `OperationName` / `RegisteredOperationName`，即"op 的类对象" |
| `mlir/include/mlir/IR/OpDefinition.h` | 2188 | `Op<>` CRTP 包装、`OpTrait` 体系（`:325` namespace，`:379` `TraitBase`） |
| `mlir/include/mlir/IR/MLIRContext.h` | 335 | dialect 的加载与缓存：`getOrLoadDialect<T>()` `:100`、`loadDialect<T>()` `:110` |
| `mlir/lib/IR/Verifier.cpp` | 569 | 校验到底查了什么（对照 `mlir/include/mlir/IR/Verifier.h:23`） |

**读完能干什么**：能自己用 `OperationState` + `OpBuilder` 拼出任意 IR，能解释"为什么 op 是值类型（8 字节）而 region 是树"，能在 debugger 里从一个 `Operation*` 走到它的 dialect。

L0 里最容易混的是四个容器的**所有权关系**，先把这张表记住再读代码：

| 对象 | 持有谁 | 生命周期 |
|---|---|---|
| `Operation` | 自己的 operands/results/attributes/successors，以及 0..N 个 `Region` | 由 `Block` 持有；`erase()` 即销毁 |
| `Block` | 一串 `Operation`（双向链表），以及 block arguments | 由 `Region` 持有；无 use-list，删前要自己查前驱 |
| `Region` | 一串 `Block` | 由 `Operation` 持有（region 是 op 的成员） |
| `Value` | 不持有任何东西，只是 `(OpResult 或 BlockArgument)` 的句柄 | 弱引用；`use_empty()` 才有意义 |

这个"op 有 region、region 有 block、block 有 op"的递归结构就是 MLIR 唯一的结构模型。`func.func` 之所以能装函数体，只是因为它有一个 region；`scf.for` 之所以能装循环体，同理。理解了这一点，`RegionBranchOpInterface`（第 05 篇）为什么存在也就顺理成章了。

一个必读的小文件：`mlir/lib/IR/BuiltinDialect.cpp`（238 行）。`BuiltinDialect::initialize()` 在 `:105`，它注册的类型/属性/op 就是"所有 dialect 都能用的公共词汇"。读懂它，你就知道 `builtin.module`、`builtin.unrealized_conversion_cast` 这些东西的归属。

### 3.2 L1 定义层（ODS + 内置 dialect）

| 入口文件 | 读什么 |
|---|---|
| `mlir/include/mlir/IR/BuiltinOps.td` | 148 行，最小的完整 ODS 文件，适合当第一个样本 |
| `mlir/tools/mlir-tblgen/OpDefinitionsGen.cpp` | 4924 行，`OpEmitter` 在 `:590`，`-gen-op-decls` 在 `:4915`、`-gen-op-defs` 在 `:4920` |
| `mlir/include/mlir/IR/OpBase.td` | ODS 的"标准库"：`Op`、`Trait`、`InterfaceMethod` 都在这里定义 |
| `mlir/include/mlir/Dialect/Arith/IR/ArithOps.td` | 小、全、惯用写法标准 |
| `mlir/lib/Dialect/Arith/IR/ArithOps.cpp` | 3099 行，看 `fold` 与手写 parser 的真实形态 |

**读完能干什么**：能写一个带 `assemblyFormat`、带 trait、带 `fold` 的 op；能读懂 `build-dbg/tools/mlir/include/mlir/Dialect/*/IR/*.h.inc` 这类生成文件（这些 `.inc` 才是编译器真正看到的接口）。

强烈建议的读法：**先看 `.td`，再看生成的 `.h.inc`，最后才看手写 `.cpp`**。顺序反了会陷入"这个 `getODSOperands` 是哪来的"的无尽追问。

### 3.3 L2 变换层（pass + rewrite）

| 文件:行号 | 看什么 |
|---|---|
| `mlir/include/mlir/Pass/Pass.h:52` | Pass 基类只有 5 个虚函数 |
| `mlir/include/mlir/Pass/PassManager.h:46` | `OpPassManager` 的 nest 语义 |
| `mlir/lib/Pass/Pass.cpp:913` | 同层 op 并行的真实实现 |
| `mlir/include/mlir/IR/PatternMatch.h:238` | `RewritePattern::matchAndRewrite` 的契约 |
| `mlir/lib/Transforms/Utils/GreedyPatternRewriteDriver.cpp:464` | worklist 主循环 |

**读完能干什么**：能写一个正确注册、正确声明依赖 dialect、能在并行 pipeline 里安全运行的 pass；能写一个不震荡的 canonicalize pattern。

### 3.4 L3 跨界层（conversion + bufferization）

| 文件:行号 | 看什么 |
|---|---|
| `mlir/include/mlir/Transforms/DialectConversion.h:1078` | `ConversionTarget` 三分法 |
| `mlir/include/mlir/Transforms/DialectConversion.h:1517` | 三种 `apply*` 的签名与语义 |
| `mlir/lib/Conversion/LLVMCommon/TypeConverter.cpp:146` | 1:N 类型转换的真实写法 |
| `mlir/lib/Dialect/Bufferization/Transforms/OneShotAnalysis.cpp:9` | 三阶段流程的官方注释（先读它，再读代码） |
| `mlir/include/mlir/Dialect/Bufferization/IR/BufferizableOpInterface.td:14` | op 如何"回答"读写行为 |

**读完能干什么**：能把任意 dialect 降到 LLVM；能给自己写的 op 接上 bufferization；能看懂 `unrealized_conversion_cast` 残留时该查哪里。

### 3.5 L4 驱动层（工具）

| 文件:行号 | 看什么 |
|---|---|
| `mlir/tools/mlir-opt/mlir-opt.cpp:325` | `int main` 只有 20 行，`:347` 调 `MlirOptMain` |
| `mlir/include/mlir/Tools/mlir-opt/MlirOptMain.h` | 参数解析与 pipeline 组装的总入口 |
| `mlir/include/mlir/InitAllDialects.h:22` | `registerAllDialects`，所有内置 dialect 的清单（29 行，一眼看完） |
| `mlir/include/mlir/InitAllPasses.h:26` | `registerAllPasses`，所有内置 pass 的清单（30 行） |
| `mlir/tools/mlir-tblgen/*.cpp` | 每个 `-gen-*` flag 对应一个生成器类 |

`InitAllDialects.h` 和 `InitAllPasses.h` 加起来不到 60 行，但它们是"MLIR 到底有什么"的最短答案。想快速了解一个陌生的 MLIR 分支，先读这两个文件。

### 3.5.1 工具的公共骨架：`MlirOptMain` 做了五件事

`mlir-opt.cpp:347` 把控制权交给 `MlirOptMain` 之后，后面所有工具走的都是同一条路：

1. **解析命令行**：`registerAsmPrinterCLOptions` / `registerMLIRContextCLOptions` / `registerPassManagerCLOptions` 三类注册（`MlirOptMain.h` 里对应三个函数）。
2. **建 context**：按 `--allow-unregistered-dialect` 决定是否允许未知 dialect。
3. **注册 dialect 与 pass**：调 `registry.append` 与 `registerAllPasses()`（`InitAllPasses.h:26`）。
4. **解析 pipeline**：`--pass-pipeline` 或隐式的 `--<pass-name>` 都走 `parsePassPipeline`。
5. **驱动**：读文件 → 解析 → 跑 pipeline → 打印（或 `mlir-translate` 的转换） → 返回。

所以"写一个新工具"的真实成本很低：copy `mlir-opt.cpp`，改两行（注册哪个 dialect、输出用什么）。`mlir/examples/standalone/standalone-opt/standalone-opt.cpp` 就是这么来的，全部内容不到 40 行。这也解释了为什么 MLIR 生态里有几十个 `*-opt`——它们共享同一个骨架，差异只在注册的 dialect 集合。

### 3.6 六周计划

| 周 | 主题 | 必读（file:line） | 动手产出 | 验收问题 |
|---|---|---|---|---|
| 1 | L0 容器 | `Operation.h:371`、`Operation.h:230`、`MLIRContext.h:100`、`BuiltinDialect.cpp:105` | 用 C++ 拼一个 `func.func` + `arith.addi`，打印出来 | op、block、region 三者的所有权关系是什么？谁析构谁？ |
| 2 | ODS 与生成 | `BuiltinOps.td:102`、`OpDefinitionsGen.cpp:590`、`Interfaces.td:186`、`AddMLIR.cmake:175` | 手写一个 `mydialect.add` op，跑通 `mlir-tblgen -gen-op-decls` | 为什么 `.td` 改了必须重新生成 `.inc`？漏了会怎样？ |
| 3 | Pass 与 rewrite | `Pass.h:52`、`PassManager.h:46`、`PatternMatch.h:518`、`GreedyPatternRewriteDriver.cpp:464` | 写一个 canonicalize pattern 把 `addi x, 0` 消掉 | 不收敛时是谁报错？`maxIterations` 默认多少？ |
| 4 | Interface 与 Trait | `InterfaceSupport.h:69`、`SideEffectInterfaces.td:27`、`OpDefinition.h:379`、`CSE.cpp:179` | 给第 2 周的 op 加一个外部模型接口实现 | `dyn_cast<Iface>` 失败时返回什么？为什么不是异常？ |
| 5 | Conversion | `DialectConversion.h:1078`、`DialectConversion.h:1517`、`TypeConverter.cpp:146`、`ArithToLLVM.cpp:744` | 把第 2 周的 op 降到 LLVM 方言 | partial 与 full 的差别在哪一行代码上体现？ |
| 6 | Bufferization 与后端 | `OneShotAnalysis.cpp:9`、`OneShotAnalysis.cpp:221`、`BufferizationOps.td:398`、`Passes.td:389` | 跑通第 06 篇那条全链，用 `--mlir-to-llvmir` 出 IR | 函数参数为什么变成 `strided<[?, ?]>` 而不是静态 stride？ |

每周的"动手产出"必须能跑。读 MLIR 最忌讳"看懂了但没跑过"——很多设计只有在报错信息里才显出理由。

### 3.6.1 六周之后：三个进阶方向

六周计划覆盖的是"能写、能跑"。再往下有三个方向，按需选一个深入：

| 方向 | 入口 | 学到什么 |
|---|---|---|
| 并行与性能 | `mlir/lib/Pass/Pass.cpp:913` 的 `runOnOperationAsyncImpl`、`--mlir-timing` | 并行 pipeline 的正确性边界；为什么 pass 只能碰自己的子树 |
| 分析与验证 | `mlir/lib/Analysis/`、`Verifier.cpp`、`DataFlowFramework` | 怎么写一个"被多个 pass 复用"的分析，以及 `PreservedAnalyses` 的失效协议 |
| 多面体与调度 | `mlir/include/mlir/Dialect/Affine/`、`mlir/lib/Dialect/Linalg/Transforms/` | affine 分析、tiling/fusion 的实现，以及 `TilingInterface` 的实际消费方式 |

三条都不轻松，但有一条共同的前提：**L0–L2 要熟**。跳过基础直接读 affine 分析，会得到"每个函数都懂、连起来不懂"的状态。

### 3.6.2 两周速成版

如果只有两周（或者只是想先判断值不值得投入），砍掉一切"理解设计"的部分，只保留能跑通的最小路径：

| 天 | 做什么 | 交付 |
|---|---|---|
| 1–2 | 读 `standalone` 的 4 个 `.td` + 2 个 `.cpp`，跑通 `standalone-opt` | 能说出一个 op 从上到下的生成链路 |
| 3–4 | 照着 `standalone` 加一个新 op，含 `assemblyFormat` 和一条 fold | 新 op 能被 parse/print/verify |
| 5–6 | 加一个 `OperationPass<FuncOp>`，用 `OpBuilder` 改 IR | pass 能被 `--pass-pipeline` 调到 |
| 7–8 | 加一个 `OpRewritePattern` + `applyPatternsGreedily`，跑 `-canonicalize` 看它生效 | pattern 被 greedy driver 触发 |
| 9–10 | 读 `DialectConversion.h` 的三个 apply 入口，跑 `-convert-arith-to-llvm` | 能解释 legal/illegal/materialization |
| 11–12 | 跑通第 06 篇的 bufferize 全链，观察 `strided<[?, ?]>` | 能解释 tensor→memref 的布局退化 |
| 13–14 | 选一个第 4 节的需求索引行，独立做一遍 | 一个能跑的最小特性 |

两周版放弃的是 L0/L1 的深度和六周版的"验收问题"，换来的是"两周后能自己写代码"。风险是容易形成"会调用 API 但不懂为什么"的状态——如果这是要长期维护的项目，六周版更划算。

### 3.6.3 自检清单

读完六周，用下面五个问题检验（都答得上就说明路线走通了）：

1. 给你一个新的 `Operation*`，怎么在不知道类型的情况下查它有没有某个能力？（答：`dyn_cast<Iface>`，见第 05 篇）
2. 一个 pass 在并行 pipeline 里崩了，最可能是越过了哪条边界？（答：改了兄弟子树的 IR）
3. 为什么 canonicalize 跑两遍和跑一遍结果必须一样？（答：幂等是下游 pass 的隐含假设）
4. `unrealized_conversion_cast` 残留说明什么？（答：某条类型路径缺 materialization）
5. bufferize 之后函数参数为什么是 `strided<[?, ?]>`？（答：`bufferize-function-boundaries` 不知道调用方的实际布局）

### 3.7 按需求索引表

| 我要…… | 第一站 | 配套 |
|---|---|---|
| 加一个 op | 自己 dialect 的 `*Ops.td` + `*Ops.cpp` | 抄 `ArithOps.td` 里最简单的 `AddIOp` |
| 加一个 dialect | `mlir/examples/standalone/`（完整骨架） | `StandaloneDialect.td` + `InitAllDialects.h` 加一行 |
| 加一个 pass | `Passes.td` 声明 + `Pass.h:367` 的 `OperationPass<OpT>` | `PassManagement.md:763` 声明式 pass 规范 |
| 加一个 rewrite pattern | `PatternMatch.h:313` 的 `OpRewritePattern` | `ToyCombine.cpp`（Ch3）是最小样本 |
| 加一个接口 | `mlir/include/mlir/Interfaces/*.td` + `OpInterfacesGen.cpp` | 第 05 篇的六步 |
| 写类型转换 | `DialectConversion.h:41` 的 `TypeConverter` | `LLVMCommon/TypeConverter.cpp:123-146` |
| 做 bufferize | `BufferizableOpInterface.td:14` | `Bufferization.md:344` 的 Extending 一节 |
| 接 LLVM 后端 | `mlir/include/mlir/Conversion/Passes.td` | `--convert-to-llvm` + DialectInterface 机制 |
| 写自己的前端 | `mlir/examples/toy/Ch1`（parser）→ `Ch2`（MLIRGen） | `Parser.h` + `OpBuilder` |
| 调试 pass 崩溃 | `-mlir-pass-pipeline-crash-reproducer` | 生成的 `.mlir` 可以直接重放 |
| 看某个 pass 做了什么 | `--mlir-print-ir-after-change` | `PassManagerOptions.cpp:47` |
| 新增 tblgen 生成物 | `mlir/cmake/modules/AddMLIR.cmake` | `add_mlir_dialect` / `add_mlir_interface` |
| 写 lit 测试 | `mlir/test/` 下任取一个 `.mlir` | `--split-input-file` + `--verify-diagnostics` |

### 3.8 常见陷阱（按踩坑频率排序）

1. **直接 `op->erase()`**。绕过 `PatternRewriter` 等于让 listener 失明，greedy driver 的 worklist 立刻留悬空指针，dialect conversion 的 undo log 也会错位。永远是 `rewriter.eraseOp(op)`。
2. **改写后 use 悬空**。`replaceOp` 内部先 RAUW 再删；如果你自己先把 op 删了再想去替换它的结果，就只能拿到野指针。顺序不能反。
3. **在 `ConversionPatternRewriter` 里用普通 `rewriter` 语义**。conversion 的 rewriter 有更严的限制：不能在 `matchAndRewrite` 之外改 IR，不能跨 root 改，且所有修改都进 undo log 以便回滚。把 `RewritePattern` 直接塞进 conversion 的 `RewritePatternSet` 里通常能编译，但行为未定义。
4. **pattern 不终止**。两个 pattern 互相把对方的输出改回输入形态，表现是 `canonicalize` 跑满 `maxIterations=10` 后静默放弃（`Canonicalizer.cpp:86` 的注释：不收敛默认不算失败），于是 bug 在几百行之后才爆。写完 pattern 一定用 `-test-convergence` 跑一遍。
5. **`getDependentDialects` 漏注册**。pass 里 `builder.create<SomeOp>()` 但没声明依赖，运行期报 "unregistered dialect" 或 "dialect not loaded"。这个错误在单线程下可能不出现（前一个 pass 恰好加载了），一开并行就随机挂——最典型的"环境相关 bug"。
6. **`assemblyFormat` 与手写 parser/printer 冲突**。两者只能有一个。ODS 里写了 `assemblyFormat` 又手写 `parse`/`print`，会得到重复定义或行为不一致。
7. **`MLIRContext` 的线程安全边界**。op 的创建、dialect 的加载都要在 context 上加锁的临界区内；pass 并行时只能改自己 op 的子树。跨子树改 IR 是数据竞争，而且往往不崩、只是结果随机。
8. **`OpBuilder` 插入点失效**。builder 持有 `Block*` + iterator；如果你把那个 block 或它前面的 op 删了，插入点就悬空。正确做法是每次插入前重新 `setInsertionPoint`，或者用 `OpBuilder::InsertionGuard` 做作用域保护。
9. **在 region 里删 block**。`Block` 不像 `Value` 有 use-list，删之前必须自己确认没有前驱分支指向它（`RegionBranchOpInterface`/CFG 分析）。删错了是 UB，不是断言。
10. **类型转换忘 materialization**。`convertType` 成功但没注册 materialization，结果是 `unrealized_conversion_cast` 残留，`applyFullConversion` 判失败；如果是 partial，则可能带着占位符跑到 `mlir-translate` 才炸。
11. **在 `walk` 里边遍历边改 IR**。迭代器会失效。标准做法是先收集到 `SmallVector`，再统一改。
12. **pass 里出错只是 `return`**。`runOnOperation` 返回 `void`，出错必须 `signalPassFailure()`，否则 pipeline 会继续在坏 IR 上跑，错误位置被推后。
13. **忘了 `attachInterface`，或者注册顺序不对**。`dyn_cast<Iface>` 永远返回空，代码静默走保守分支，表现为"优化没生效"而不是报错。
14. **自定义 op 没加 `MLIR_DEFINE_EXPLICIT_INTERNAL_INLINE_TYPE_ID`**。同一个 op 在多个 TU 里得到不同的 `TypeID`，于是 `isa`/`dyn_cast` 随机失败——这是最阴的一个，因为它取决于链接顺序。
15. **改了 `.td` 只重编 `.cpp`**。`.inc` 是构建产物，必须让 `ninja` 重新跑 tablegen（target 名形如 `MLIRMyDialectIncGen`）。表现是"代码明明改了，行为没变"。
16. **在 `matchAndRewrite` 里 `return success()` 却没改 IR**。违反 `PatternMatch.h:246` 的契约（"must modify the IR if and only if the function returns success"），greedy driver 会把同一个 op 反复入队，直到 `maxNumRewrites` 或 `maxIterations` 兜不住，表现为编译时间暴涨而不是报错。
17. **把 `FrozenRewritePatternSet` 跨 context 复用**。pattern 里持有 `MLIRContext*` 和 op 名，换 context 就是错的。多 context 场景（比如并行编译多个 module）必须每个 context 一套 pattern set。
18. **用 `getBody()->getOps()` 的迭代器边遍历边删**。`Block::getOps()` 返回的是侵入式链表范围，删当前元素后迭代器失效。用 `llvm::make_early_inc_range` 或者先收集。
19. **在 `initialize()` 之外注册操作**。`Dialect::initialize()` 只在 context 首次加载该 dialect 时调一次；把 `addOperations` 挪到别处会导致 op 名查不到，`--verify-diagnostics` 会报 "unregistered operation"。
20. **以为 `MLIRContext` 可以被多线程随意共享**。它可以被多线程读，但 `getOrLoadDialect`/`attachInterface` 这类写操作有锁且不可并发调用；正确做法是启动时一次性加载完所有 dialect，之后再开线程。

## 4. 一次真实执行路径：命令清单

### 4.1 本机真实存在的可执行文件

```bash
ls build-dbg/bin | grep mlir
```

实测结果（节选，这些名字都真实存在）：

```text
mlir-cat          mlir-irdl-to-cpp   mlir-minimal-opt   mlir-opt
mlir-pdll         mlir-query         mlir-reduce        mlir-rewrite
mlir-runner       mlir-tblgen        mlir-transform-opt mlir-translate
mlir-lsp-server
```

### 4.2 `mlir-opt` 的常用 flag（全部实测存在）

| flag | 用途 |
|---|---|
| `--pass-pipeline='builtin.module(func.func(cse,canonicalize))'` | 文本 pipeline，嵌套即执行顺序 |
| `--mlir-print-ir-after-all` | 每个 pass 后打印 IR |
| `--mlir-print-ir-after-change` | 只在 IR 真变了时打印（最省输出） |
| `--print-op-generic` | 关掉自定义 assembly，统一打印通用形式 |
| `--verify-diagnostics` | 校验 `expected-error` 之类的注释与真实诊断是否匹配 |
| `--split-input-file` | 按 `// -----` 切块分别处理，lit 测试标配 |
| `--allow-unregistered-dialect` | 允许未知 dialect 通过（调试用） |
| `--dump-pass-pipeline` | 打印"将要跑什么"，排查 pipeline 拼错 |
| `--mlir-pass-pipeline-crash-reproducer=<path>` | 崩溃时落一个可重放的 `.mlir` |

典型组合（一次看清"哪个 pass 改了什么"）：

```bash
./build-dbg/bin/mlir-opt in.mlir \
  --pass-pipeline='builtin.module(func.func(canonicalize,cse))' \
  -mlir-print-ir-after-change
```

### 4.3 `mlir-translate`

```bash
./build-dbg/bin/mlir-translate --mlir-to-llvmir ll.mlir   # 最常用
./build-dbg/bin/mlir-translate --import-llvm ll.ll         # LLVM IR -> MLIR
./build-dbg/bin/mlir-translate --mlir-to-cpp x.mlir        # 生成 C++ 骨架
```

`--mlir-to-llvmir` 的输出第一行固定是 `; ModuleID = 'LLVMDialectModule'`，用它确认没走错分支。

### 4.4 `mlir-tblgen`

| flag | 生成器位置 | 产出 |
|---|---|---|
| `-gen-op-decls` | `OpDefinitionsGen.cpp:4915` | `*Ops.h.inc` |
| `-gen-op-defs` | `OpDefinitionsGen.cpp:4920` | `*Ops.cpp.inc` |
| `-gen-pass-decls` | `PassGen.cpp:416` | `*Passes.h.inc` |
| `-gen-rewriters` | `RewriterGen.cpp:2105` | DRR 声明的 pattern |
| `-gen-typedef-defs` | `AttrOrTypeDefGen.cpp:1367` | type/attr 的 `.cpp.inc` |

手跑一次（排查生成物到底是什么）：

```bash
./build-dbg/bin/mlir-tblgen -gen-op-decls \
  -I mlir/include mlir/include/mlir/IR/BuiltinOps.td -o /tmp/builtin.h.inc
```

### 4.5 与 examples 的对应关系

`mlir/examples/standalone/` 是最小可编译的完整 dialect 骨架（实测目录）：

```text
standalone/
├── include/Standalone/{StandaloneDialect,StandaloneOps,StandaloneTypes,StandalonePasses}.td
├── lib/Standalone/{StandaloneDialect,StandaloneOps,StandalonePasses}.cpp
├── standalone-opt/standalone-opt.cpp
├── standalone-translate/standalone-translate.cpp
├── standalone-plugin/standalone-plugin.cpp
└── test/
```

对应关系：`StandaloneOps.td` ↔ 第 2 周；`StandalonePasses.td` + `StandalonePasses.cpp` ↔ 第 3 周；`standalone-opt.cpp` ↔ L4；`standalone-plugin.cpp` ↔ `attachInterface` 的注册时机。

`mlir/examples/toy/` 是渐进式的，按章对应不同层次：

| 章 | 目录内容 | 对应本手册 |
|---|---|---|
| Ch1 | `parser/`、`toyc.cpp` | 前端 lexer/parser，不涉及 MLIR |
| Ch2 | `mlir/MLIRGen.cpp` | `OpBuilder` 用法、`OperationState` |
| Ch3 | `mlir/ToyCombine.cpp`、`ToyCombine.td` | 第 04 篇的 pattern（DRR 与 C++ 两种写法对照） |
| Ch4 | 接口与通用 op | 第 05 篇 |
| Ch5 | `mlir/LowerToAffineLoops.cpp` | 第 06 篇的 conversion |
| Ch6 | `mlir/LowerToLLVM.cpp` + `ShapeInferencePass.cpp` | 完整后端 |
| Ch7 | 结构化类型（struct） | 类型系统扩展 |

"照着改"的建议：**以 `standalone` 为骨架起步，用 `toy` 的 Ch3/Ch5 当 pattern 与 conversion 的范本**。standalone 结构干净但内容太少；toy 内容全但掺了教学用的简化（比如它的 `ShapeInferencePass` 用了 `ModuleOp` 全局 walk，不是现代写法）。

### 4.6 一次真实的调试演练：从报错到源码

这是读源码最有效的场景，值得单独走一遍。假设你跑自己写的 pass，得到：

```text
error: 'my.add' op operand #0 must be signless-integer-like, but got 'tensor<4xf32>'
```

**第一步：定位错误是谁报的。** 这行文字来自 ODS 生成的类型约束检查，grep 它的固定前缀：

```bash
grep -rn "must be signless-integer-like" mlir/ build-dbg/ 2>/dev/null | head
```

如果只在 `build-dbg/**/*.inc` 里命中，说明是 `mlir-tblgen` 从 `.td` 生成的——那就回 `.td` 找 `SignlessIntegerLike` 这个约束：

```bash
grep -rn "SignlessIntegerLike" mlir/include/mlir/IR/OpBase.td
```

**第二步：确认是我写错了还是约束写错了。** 如果 `my.add` 的 `.td` 里 operand 约束写成 `SignlessIntegerLike`，但你的意图是"任意数值"，那约束该换成 `AnyTypeOf<[AnySignlessInteger, AnyFloat]>`（同样在 `OpBase.td`）。

**第三步：验证。** 改完 `.td` 后必须重跑 tablegen——`ninja MLIRMyDialectIncGen`（target 名来自 `add_mlir_dialect` 展开，具体名字可以 `ninja -t targets | grep MyDialect` 查）。**只重编 .cpp 不重新生成 .inc 是初学者的第一大坑**，表现是"改了没效果"。

这个三步法（grep 报错文本 → 回 `.td` 改约束 → 重新生成）能解决 ODS 相关的一大半问题。它之所以有效，是因为 MLIR 的错误信息几乎都是"从 `.td` 的字符串直接拼出来的"，grep 一次就能反查回声明处。

### 4.7 三个被低估的工具

除了 `mlir-opt`/`mlir-translate`，`build-dbg/bin/` 下还有几个名字看着陌生但非常好用的：

| 工具 | 用途 | 典型用法 |
|---|---|---|
| `mlir-reduce` | 把一个触发 bug 的 `.mlir` 自动缩减到最小复现 | `mlir-reduce in.mlir --test=test.sh -o small.mlir` |
| `mlir-query` | 用 matcher 表达式在 IR 里找 op，不用写 C++（命令前缀是 `m`，parser 在 `mlir/lib/Query/QueryParser.cpp`） | `mlir-query in.mlir -c 'm hasOpName("func.func")'`，实测输出 `Match #1: ... 1 match.` |
| `mlir-transform-opt` | 跑 Transform dialect 的脚本（`.mtr`），免去写 pass 就能试 tiling/fusion 参数 | 把脚本和输入 IR 一起喂进去 |

`mlir-reduce` 值得特别提：MLIR 的 IR 动辄几百行，手工缩减一个复现要半小时；它按"每步删一部分，只要能复现就保留"的策略自动缩，通常能把 300 行缩到 15 行。写 pass 的人应该把它当标准流程的一部分。

`mlir-query` 要提醒一句：它的 matcher 语法和 C++ 里的 `m_*` matcher **不是一套**。它有自己的 parser（`mlir/lib/Query/QueryParser.cpp`）和一套注册过的 matcher 名（`hasOpName`、`isConstantOp`、`getDefinitions` 等，见 `mlir/tools/mlir-query/mlir-query.cpp:43-72`）。想学语法不要猜，直接读 `mlir/test/mlir-query/` 下那 6 个 `.mlir` 用例的 `// RUN:` 行——每一行都是能跑的命令，覆盖了 `isConstantOp`、`hasOpName`、`allOf`、`getDefinitions`、切片提取等用法。

## 5. 为什么这样设计（候选方案对比）

### 5.1 候选方案 A：先读 TableGen 生成物，跳过 `.td`

**做法**：直接读 `build-dbg/tools/mlir/include/.../*.h.inc`，因为"那才是编译器看到的"。

**否决理由与代价**：生成物是机械展开的，一个 30 行的 `.td` 能生成 800 行的 `.inc`。先读生成物会看到大量 `getODSOperands(0)`、`getOperandSegmentSizeAttr()`、`operandSegmentSizes` 这类样板，却不知道它们对应 ODS 的哪一行。正确顺序是 `.td` → 生成的 `.h.inc`（只看自己关心的那个函数）→ 手写 `.cpp`。跳过 `.td` 的代价是"每个 API 都要重新猜它从哪来"。

### 5.2 候选方案 B：自底向上，把 L0 读透再往上

**做法**：先把 `Operation.h`/`OpDefinition.h`/`MLIRContext.cpp` 全部读完，再进 L1。

**否决理由与代价**：`OpDefinition.h` 有 2188 行，`AsmPrinter.cpp` 有 4312 行。没有具体问题驱动，读到 300 行就会失去焦点，而且记不住——因为这些代码的价值只在"你正好在写一个 op"的时候才显现。

推荐的是**"双向夹击"**：先用 L4 的一个具体命令（比如 `--canonicalize`）建立"输入输出"的直觉，再顺着调用栈往下读三层，遇到不懂的容器概念才回 L0 查。这样每次读 L0 都是带着问题读的，记忆留存率高得多。

### 5.3 候选方案 C：只读 `mlir/docs/`

**做法**：官方 docs 有 40+ 篇，先全部读完。

**否决理由与代价**：docs 描述的是**设计意图**，不是**实现现状**。本手册写作过程中就撞到四次 docs/常识与代码不一致（`OpTrait::Pure` 不存在、`applyPatternsAndFoldGreedily` 已被移除、`InterfaceMap` 不是懒加载、`InterfaceSupport.h` 不在 `IR/` 目录）。只读 docs 的代价是"以为自己懂了，一写代码全是编译错误"。

正确用法：docs 用来**建立词汇表和意图**（比如 `DialectConversion.md:16` 的三种模式，十分钟读完就有全局观），代码用来**确认边界条件**。两者缺一不可，但顺序是 docs 先、代码后、然后再回 docs 对照。

### 5.4 候选方案 D：从 examples 开始，完全不碰 core

**做法**：把 `standalone` 和 `toy` 改一遍，就能写自己的 dialect。

**否决理由与代价**：examples 能覆盖"顺利路径"，但覆盖不到 90% 的真实问题：并行 pass 的数据竞争、`TypeID` 跨 TU 不一致、bufferize 的别名分析、conversion 的 1:N 类型。这些都必须回到 core 才能理解。examples 的正确定位是**模板**（照抄结构），不是**教材**（理解原理）。

### 5.5 候选方案 E：按目录顺序通读

**做法**：从 `mlir/lib/IR/` 开始，一个文件一个文件读完，再进 `mlir/lib/Dialect/`。

**否决理由与代价**：`mlir/lib/IR/` 有 20 多个文件、数万行，其中 `AsmPrinter.cpp`（4312 行）和 `Parser.cpp` 占据了绝大部分篇幅，而它们对"写一个 pass"几乎没有帮助。按目录读的问题在于：**目录组织反映的是模块划分，不是知识依赖**。`AsmPrinter.cpp` 在 L0，但它依赖的 `Type`/`Attribute` 打印接口在 L1 才用得着；先读完它，你只能记住一堆 `printType` 的重载。

替代方案是"**任务切片**"：每次只读能支撑一个具体任务的最小集合。比如"我要写一个 op"，需要的切片是 `BuiltinOps.td`（样本）+ `OpDefinitionsGen.cpp` 的 `OpEmitter`（生成逻辑）+ `OpDefinition.h` 的 `Op<>`（运行期包装），三个文件、共约 300 行，一天能读完，读完立刻能写代码。6 周计划表就是按这个原则切的。

## 6. 可迁移到你自己项目的结论

1. **分层是唯一可行的入口**。任何超过 10 万行的代码库，先画层再读，比按目录顺序读快一个数量级。
2. **从"能跑的命令"倒推**，比从"最底层的类型"正推有效。人脑对输入输出敏感，对抽象定义不敏感。
3. **优先读生成器的输入，而不是生成物**。这条对 protobuf、thrift、ANTLR、任何 DSL 工具链都成立。
4. **把"陷阱"当成设计说明读**。每一条陷阱背后都是一个被权衡掉的性质，读懂权衡比记住规则有用。
5. **给自己定"能跑出来"的验收标准**。读源码的产出不该是笔记，而该是一条能跑通的命令或一个能编译的最小 dialect。

## 源码锚点

| 文件:行号 | 看什么 |
|---|---|
| **IR 容器与 op 定义** | |
| `mlir/include/mlir/IR/Operation.h:371` | op 的 operand 存储与访问 |
| `mlir/include/mlir/IR/Operation.h:230` | `getBlock()`：op 如何定位自己在树里的位置 |
| `mlir/include/mlir/IR/MLIRContext.h:100` | `getOrLoadDialect<T>()` 的懒加载 |
| `mlir/lib/IR/BuiltinDialect.cpp:105` | 内置类型/属性/op 的注册清单 |
| `mlir/include/mlir/IR/BuiltinOps.td:102` | 最小的完整 ODS op 样本 |
| `mlir/tools/mlir-tblgen/OpDefinitionsGen.cpp:590` | `OpEmitter` 如何把 ODS 翻成 C++ |
| `mlir/include/mlir/IR/OpDefinition.h:379` | `TraitBase`：trait 的根 |
| **注册清单与工具入口** | |
| `mlir/include/mlir/InitAllDialects.h:22` | 所有内置 dialect 的最短清单（29 行） |
| `mlir/include/mlir/InitAllPasses.h:26` | 所有内置 pass 的最短清单（30 行） |
| `mlir/tools/mlir-opt/mlir-opt.cpp:325` | `main` 只有 20 行，逻辑全在 `MlirOptMain` |
| `mlir/cmake/modules/AddMLIR.cmake:175` | `add_mlir_interface`：`.td` 到 `.inc` 的构建连接点 |
| **Pass 与 rewrite** | |
| `mlir/include/mlir/Pass/PassManager.h:46` | `OpPassManager` 与 `nest` |
| `mlir/include/mlir/IR/PatternMatch.h:518` | `replaceOp`/`eraseOp` 的安全 API |
| **接口与跨界转换** | |
| `mlir/include/mlir/Support/InterfaceSupport.h:69` | `Interface` 模板，接口机制的根 |
| `mlir/include/mlir/Transforms/DialectConversion.h:1517` | 三种 conversion 入口 |
| `mlir/lib/Dialect/Bufferization/Transforms/OneShotAnalysis.cpp:9` | bufferize 三阶段的官方注释 |
| **examples 与官方文档** | |
| `mlir/examples/standalone/include/Standalone/StandaloneOps.td` | 最小 dialect 骨架的 op 定义 |
| `mlir/examples/toy/Ch3/mlir/ToyCombine.cpp` | 最小 `RewritePattern` 样本 |
| `mlir/examples/toy/Ch7/mlir/LowerToLLVM.cpp` | 端到端 lowering 的完整样本 |
| `mlir/docs/PassManagement.md:706` | 文本 pipeline 语法的官方说明 |
| `mlir/docs/PassManagement.md:763` | 声明式 pass 规范（`Passes.td` 写法） |
