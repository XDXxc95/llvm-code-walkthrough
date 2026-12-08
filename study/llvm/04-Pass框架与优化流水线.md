# 04 Pass 框架与优化流水线：把"变换"和"调度"拆成两层

## 1. 一句话定位

LLVM 的 Pass 框架（New PassManager，简称 New PM）是一套**两级解耦**的基础设施：`Pass` 只描述"对某个 IR 单元（IRUnit）做什么"，`PassManager` 负责"在什么顺序、什么嵌套层级上跑，以及跑完哪些缓存还能用"；两者之间唯一的契约是 `PreservedAnalyses` 这个返回值。

读完这一篇，应该能回答五个问题：

1. 为什么"变换"和"调度"必须分开？不分的代价具体是什么（Legacy PassManager 踩了哪些坑）？
2. `PassManager<IRUnitT>` 是怎么用模板 + 类型擦除做到"一套代码管 Module/Function/Loop/CGSCC"的，又是怎么把嵌套压平的？
3. 分析结果（Analysis）存在哪三层容器里，为什么 `getResult<T>()` 之后同一个函数不会重复算两遍？
4. 一个 pass 返回 `PreservedAnalyses::none()` 之后，框架到底做了什么？为什么分析类的 `invalidate()` 默认"全失效"是安全的？
5. 敲 `opt -passes='module(function(mem2reg))'` 时，这个字符串是怎么变成一串真实对象的？想加自己的 pass 要改哪几个文件？

---

## 2. 架构图

### 2.1 PassManager 的嵌套结构（箭头指向被依赖方）

```mermaid
flowchart TB
  subgraph MPM["Module 级 PM"]
    MP1[RequireAnalysisPass / PrintModulePass]
    AD["ModuleToFunctionPassAdaptor"]
  end
  subgraph FPM["Function 级 PM"]
    FP1[MyStatsPass]
    FP2[MyMarkPass]
    ADP["createFunctionToLoopPassAdaptor"]
  end
  subgraph LPM["Loop 级 PM"]
    LP1[LoopSimplifyPass]
  end
  AMM[AnalysisManager<Module>] --> MPM
  AMF[AnalysisManager<Function>] --> FPM
  AML[AnalysisManager<Loop>] --> LPM
  MPM --> AD
  AD --> FPM
  FPM --> ADP
  ADP --> LPM
```

要点：`ModulePassManager` / `FunctionPassManager` / `LoopPassManager` **不是四个类**，而是同一个模板 `PassManager<IRUnitT>` 的四次实例化。跨层不是靠继承，而是靠"适配器 pass"（adaptor）——adaptor 本身也是一个 Module 级 pass，它内部逐个 Function 调 `FPM.run(F, FAM)`。`llvm/include/llvm/IR/PassManager.h:261`、`:270` 给出 typedef，`llvm/lib/IR/PassManager.cpp:107-149` 是 adaptor 的实现。

### 2.2 分析缓存的层次与失效时序

```mermaid
sequenceDiagram
  participant PM as PassManager::run
  participant PI as PassInstrumentation
  participant P as Pass
  participant AM as AnalysisManager＜IRUnitT＞
  PM->>PI: runBeforePass(Pass, IR)（可返回 false 跳过）
  PM->>P: run(IR, AM)
  P->>AM: getResult＜SomeAnalysis＞(IR)
  AM-->>P: 命中缓存或惰性计算后返回
  P-->>PM: PreservedAnalyses PA
  PM->>AM: invalidate(IR, PA)
  AM->>AM: Invalidator 按依赖图 DFS，只丢弃未被保留的分析
  PM->>PI: runAfterPass(Pass, IR, PA)
  PM->>PM: 全局 PA = PA.intersect(本次 PA)
```

这张时序图对应 `llvm/include/llvm/IR/PassManagerImpl.h:56-88`（`run` 的实现体），每一步都能落到具体行号，见第 4 节。

---

## 3. 关键抽象

### 3.1 为什么要有 Pass 框架：先看没有它时的四个坑

编译器优化天然是"几十个互相独立的小变换 + 一个调度顺序"。如果不用框架，每个变换都要自己回答四个问题：我在哪个 IR 层级跑？我要哪些前置分析？我改完之后哪些缓存失效？我能不能被复用/嵌套？把这些问题写进每个 pass 的 `main` 里，就是灾难。框架的价值是把这四个问题收敛成**一次性的协议**。

Legacy PassManager（【已废弃】`llvm/docs/WritingAnLLVMPass.md:1` 标题即 "Writing an LLVM Pass (legacy PM version)"，`:12-16` 直接给出 warning 指向新文档）在 23.1.7 里只保留给后端 codegen 使用（`llvm/docs/NewPassManager.md:488` 起 "Status of the New and Legacy Pass Managers" 明确：优化流水线已全部切到 New PM，Legacy PM 只剩 codegen 与少量遗留用途，且 `TargetMachine::adjustPassManager()` 已被删除，改为 `registerPassBuilderCallbacks()`）。

它的具体问题，每一条都能在源码里指到：

| 问题 | Legacy PM 的做法（file:line） | 后果 |
|---|---|---|
| 按 IR 单元扁平调度 | `llvm/include/llvm/IR/LegacyPassManager.h:34-35` 只有 `PassManagerImpl`/`FunctionPassManagerImpl` 两种实现，没有可组合的 `PassManager<IRUnitT>` 值类型 | 只能"Module 里套 Function"，想表达 loop 级、SCC 级、任意嵌套子流水线，只能靠新增 `*PassManagerImpl` 类 |
| 分析管理靠手工注册 | `llvm/include/llvm/Pass.h:164-168` `virtual void getAnalysisUsage(AnalysisUsage &) const;` | 依赖关系是**运行期覆写函数**声明的，编译期完全不检查；忘记写 `addRequired` 就拿到空指针/断言 |
| 分析身份靠地址 | `llvm/include/llvm/PassAnalysisSupport.h:73-83` `addRequiredID(const void*)`、`:226` `getAnalysisID(&AnalysisType::ID)` | 分析 pass 的身份是 `char &ID` 的**地址**，跨 DSO、跨静态库容易撞车；字符串入口 `addPreserved(StringRef Arg)`（`:128`）更是把名字耦合进 API |
| 无法组合嵌套 pipeline | 同上，`getAnalysisUsage` 只能声明"我要哪个分析"，不能声明"我要在某个子流水线前后插钩子" | 想给所有函数在 peephole 之后统一插一个 pass，只能改中央调度代码 |
| 编译期/运行期开销 | 每个 pass 一个 `char &ID` 静态成员 + 运行期线性查找（`PassAnalysisSupport` 的 ID 列表） | 千 pass 级别流水线的查找与注册成本无法内联优化 |
| 并行受限 | 分析结果挂在 pass 对象成员上（`getAnalysis<T>()` 返回引用），pass 实例是**有状态单例** | 同一个 pass 对象不能被两个线程同时用于两个函数；跨函数并行必须先复制状态 |

New PM 的设计是"用一个模板参数把 IR 单元抽象掉，用一个返回值把失效协议显式化"，于是上述每一行都变成了类型系统里的一次实例化：

| 维度 | Legacy | New PM |
|---|---|---|
| 调度单位 | 每个 IR 单元一条扁平 pass 链表 | `PassManager<IRUnitT>` 值类型，可任意嵌套/组合 |
| 依赖声明 | `getAnalysisUsage()` 运行期覆写 | 模板 `getResult<T>(IR)` 在 `run` 里显式调用 |
| 分析身份 | `char &ID` 地址 | `AnalysisKey` 静态成员（`AnalysisInfoMixin`） |
| 失效协议 | `addPreservedID` + 手工维护 | `PreservedAnalyses` 返回值，框架统一 `invalidate` |
| 跨层 | 固定 Module→Function 两层 | adaptor 任意组合（Module→Function→Loop，SCC 任意层） |
| 名字注册 | `RegisterPass<T>` 静态初始化 + 字符串 | `PassRegistry.def` X-macro + `PassBuilder` 回调 |
| 调试 | `-debug-pass=Structure` 之类 | `PassInstrumentation` 回调，`-debug-pass-manager` / `-time-passes` 都是插件 |
| 现状 | 【已废弃】仅 codegen | 唯一推荐写法 |

### 3.2 类层次：一个模板，四个 typedef

`llvm/include/llvm/IR/PassManager.h`（985 行）是全部核心：

```cpp
// llvm/include/llvm/IR/PassManager.h:187-227（节选，第一支 addPass 重载）
template <typename IRUnitT, typename AnalysisManagerT = AnalysisManager<IRUnitT>,
          typename... ExtraArgTs>
class PassManager : public RequiredPassInfoMixin<PassManager<IRUnitT, ...>> {
public:
  PreservedAnalyses run(IRUnitT &IR, AnalysisManagerT &AM, ExtraArgTs...);

  template <typename PassT>
  LLVM_ATTRIBUTE_MINSIZE std::enable_if_t<!std::is_same_v<PassT, PassManager>>
  addPass(PassT &&Pass) {
    using PassModelT =
        detail::PassModel<IRUnitT, PassT, AnalysisManagerT, ExtraArgTs...>;
    // Do not use make_unique or emplace_back, they cause too many template
    // instantiations, causing terrible compile times.（:222-224 原文注释）
    Passes.push_back(std::unique_ptr<PassConceptT>(
        new PassModelT(std::forward<PassT>(Pass))));
  }
};
```

三个关键设计点：

1. **`PassConceptT` + `PassModel<T>` 手写类型擦除**（`:248` 是 `std::vector<std::unique_ptr<PassConceptT>> Passes`）。LLVM 不用 `std::function`，也不用虚基类让用户继承——用户写普通类 + `PassInfoMixin` 即可，`addPass` 时自动包一层 `PassModel`。`:222-224` 的注释还顺手教了一个 C++ 工程经验：避免 `make_unique`/`emplace_back` 造成模板实例化爆炸。
2. **`addPass` 其实是两个 SFINAE 重载**，不是一个模板函数：上面这支的返回类型是 `enable_if_t<!is_same_v<PassT, PassManager>>`，负责"普通 pass → `PassModel` 包装"；第二支（`:236-242`）用 `enable_if_t<is_same_v<PassT, PassManager>>` 接住同类型 manager，**不新建嵌套节点，而是把对方的 `Passes` 整个搬过来**。这是为了避免"同一个 IR 单元上套两层同类型 manager"带来的失效歧义与额外调度开销。
3. **`extern template` 显式实例化**（`:258`、`:267`）：`PassManager<Module>`、`PassManager<Function>` 只在 `PassManager.cpp` 里实例化一次，其余 TU 只看到声明，直接压掉编译时间。这是超大 C++ 项目的常规手法，值得抄。

### 3.2.1 四个 typedef 与 adaptor

四个"类"的真实身份：

| 名字 | 定义位置 | 真实类型 |
|---|---|---|
| `ModulePassManager` | `PassManager.h:261` | `PassManager<Module>` |
| `FunctionPassManager` | `PassManager.h:270` | `PassManager<Function>` |
| `CGSCCPassManager` | `PassManager.h`（同区域 typedef） | `PassManager<LazyCallGraph::SCC, LazyCallGraph&, CGSCCAnalysisManager&, ...>` |
| `LoopPassManager` | `PassManager.h`（同区域 typedef） | `PassManager<Loop, LoopAnalysisManager, LoopStandardAnalysisResults&, ...>` |

配套的 adaptor / 组合子（都是"普通 pass"，因此可被 `addPass`）：`ModuleToFunctionPassAdaptor`（`:872-895`）与工厂 `createModuleToFunctionPassAdaptor`（`:898-911`）、`RequireAnalysisPass`（`:921-942`）、`InvalidateAnalysisPass`（`:946`）、`InvalidateAllAnalysesPass`（`:976`）。

### 3.3 AnalysisManager：三层缓存 + 类型擦除 + 模板分发

`PassManager.h:277` 起的 `AnalysisManager<IRUnitT, ExtraArgTs...>` 类注释一句话说清职责："A container for analyses that lazily runs them and caches their results."

它的存储是三层容器（`PassManager.h:293-304`）：

```cpp
// 第一层：某个 IR 单元上所有分析结果的有序链表（顺序即失效的逆序）
using AnalysisResultListT =
    std::list<std::pair<AnalysisKey *, std::unique_ptr<ResultConceptT>>>;
// 第二层：IR 单元 → 它那份结果链表
using AnalysisResultListMapT = DenseMap<IRUnitT *, AnalysisResultListT>;
// 第三层：<分析 Key, IR 单元> → 链表中的迭代器（O(1) 命中）
using AnalysisResultMapT =
    DenseMap<std::pair<AnalysisKey *, IRUnitT *>, AnalysisResultListT::iterator>;
```

### 3.3.1 三层容器：list + 两个 DenseMap

为什么要有第三层？因为"按 IR 单元查"和"按分析查"是两个方向的查询：`getResult` 走 `<Key, IR 单元>` 直达迭代器；`invalidate` 走 `IR 单元 → list` 反向遍历依赖。用 `std::list` 而不是 `vector`，是因为失效时要在中间 O(1) 摘除节点，且迭代器在其它节点插入时保持有效。

### 3.3.2 跨层复用：Proxy 也是分析

三个"跨层复用"的机制（这也是 Debug 输出里能看到的那行 `InnerAnalysisManagerProxy<AnalysisManager<Function>, Module>`）：

- `InnerAnalysisManagerProxy<FunctionAnalysisManager, Module>`：让 Module 级 pass 通过 `AM.getResult<FunctionAnalysisManagerModuleProxy>(M).getManager()` 拿到函数级 manager（真实用法见 `llvm/lib/IR/PassManager.cpp:109-110`）。
- `ModuleAnalysisManagerFunctionProxy`：反向，让函数级 pass 访问模块级分析（如 `ProfileSummaryAnalysis`）。
- `LoopAnalysisManagerFunctionProxy` / `CGSCCAnalysisManagerModuleProxy`：同构。

### 3.3.3 getResult：一次哈希 + 一次 static_cast

`getResult` 的两个关键分支（`:433-445`）：

```cpp
// llvm/include/llvm/IR/PassManager.h:433-445（节选）
template <typename PassT> typename PassT::Result &getResult(IRUnitT &IR, ExtraArgTs... ExtraArgs) {
  assert(AnalysisPasses.count(PassT::ID()) &&
         "This analysis pass was not registered prior to being queried");
  ResultConceptT &ResultConcept =
      getResultImpl(PassT::ID(), IR, ExtraArgs...);
  using ResultModelT = detail::AnalysisResultModel<IRUnitT, PassT, typename PassT::Result, ...>;
  return static_cast<ResultModelT &>(ResultConcept).Result;   // 类型擦除的反向还原
}
```

这一行 `static_cast` 是整个设计的心脏：`getResultImpl` 返回的是基类引用 `ResultConceptT&`，而调用方在编译期就知道 `PassT`，所以可以零成本地 static_cast 回 `AnalysisResultModel<...>`。运行时只做一次哈希查找，**没有虚函数调用、没有 RTTI**。

配套 API：`getCachedResult`（`:452-466`，只查不算）、`verifyNotInvalidated`（`:469-476`，debug 断言结果仍在）、`registerPass`（`:494-508`，注释原话是"just register all the analyses you might want and let this class run them lazily"）、`invalidate`（`:514`）、`clearAnalysis`（`:521`）。

### 3.3.4 registerPass 的惰性

`registerPass` 的"惰性"很重要：`PassBuilder` 在构造时把**所有**可能的分析都注册进去（几百个），但只有被 `getResult` 真正点到的才计算。所以 `opt -passes=my-stats -debug-pass-manager` 的输出**不是一行**：每个真正被算的分析各占一行 `Running analysis: <ID> on <IR 名>`（打印点是 `llvm/lib/Passes/StandardInstrumentations.cpp:1158`），失效时还有 `Invalidating analysis: ...`；Module 层额外会先看到一行 `Running analysis: InnerAnalysisManagerProxy<AnalysisManager<Function>, Module> on [module]`（跨层代理本身也是一个分析）。

### 3.4 `PreservedAnalyses`：两个集合 + 几个特殊 Key

`llvm/include/llvm/IR/Analysis.h`（330 行）：

```cpp
// llvm/include/llvm/IR/Analysis.h:115-148（节选）
static PreservedAnalyses none() { return PreservedAnalyses(); }   // :115
static PreservedAnalyses all() {                                 // :118
  PreservedAnalyses PA;
  PA.PreservedIDs.insert(&AllAnalysesKey);
  return PA;
}
PreservedAnalyses &preserve(AnalysisKey *ID) {                   // :139
  NotPreservedAnalysisIDs.erase(ID);   // 显式"不保留"优先，先撤销
  if (!areAllPreserved())
    PreservedIDs.insert(ID);
  return *this;
}
```

真实结构是**两个 `SmallPtrSet`**（`Analysis.h:317`、`:326`）：

```cpp
SmallPtrSet<void *, 2> PreservedIDs;                    // :317 分析 Key + 分析集合 Key
SmallPtrSet<AnalysisKey *, 2> NotPreservedAnalysisIDs;  // :326 显式"不保留"
```

`NotPreservedAnalysisIDs` 的注释（`:319`–`:325`）把优先级写死了：**它永远压过 `PreservedIDs` 里的集合**——某个分析即使被 `preserveSet<CFGAnalyses>()` 覆盖，只要也在 `NotPreservedAnalysisIDs` 里，就仍算失效。所谓 "abandon" 就是往这个集合里塞：

```cpp
// :183
PreservedAnalyses &abandon(AnalysisKey *ID) {
  PreservedIDs.erase(ID);
  NotPreservedAnalysisIDs.insert(ID);
  return *this;
}
```

### 3.4.1 特殊 Key 与判定式

配套的特殊 Key：

- `AllAnalysesKey`（定义在 `llvm/lib/IR/PassManager.cpp:165`）："全部保留"的哨兵，`all()` 只插它一个，`areAllPreserved()`（`:292`）判它。
- `CFGAnalyses::SetKey`（`llvm/lib/IR/PassManager.cpp:163`，类声明在 `Analysis.h:73`）：一组"依赖 CFG 形状"的分析（`DominatorTree`、`LoopInfo`、`PostDominatorTree`…）。一个只改指令、不动 CFG 的 pass 应该 `preserveSet<CFGAnalyses>()`，而不是逐个 `preserve<DominatorTreeAnalysis>()`。

`intersect`（`:193`，右值重载 `:214`）是 adaptor 汇总子 pass 结果用的：**保留集取交集，`NotPreservedAnalysisIDs` 取并集**（先 erase 再 insert），`areAllPreserved()` 时短路。子 pass 越多，保留集只会越来越小——这个单调性就是正确性保证。

判断"某分析还在不在"的标准写法（类注释 `Analysis.h:95-111` 给出判定式）通过 `getChecker`（`:275`）/`PreservedAnalysisChecker`（`:233`）完成：`PAC.preserved() || PAC.preservedSet<AllAnalysesOn<MyIRUnit>>() || PAC.preservedSet<AnalysisSetA>()`。

### 3.5 失效语义：`run` 返回之后框架做了什么

`llvm/include/llvm/IR/PassManagerImpl.h:27-88` 是框架主循环，逐行读：

```cpp
// llvm/include/llvm/IR/PassManagerImpl.h:56-88（节选，含原文注释）
PreservedAnalyses PA = PreservedAnalyses::all();
PassInstrumentation PI = detail::getAnalysisResult<PassInstrumentationAnalysis>(AM, IR, ...);
for (auto &Pass : Passes) {
  StackTraceEntry Entry(PI, IR);            // :66 崩溃时打印 "Running pass X on Y"
  if (!PI.runBeforePass<IRUnitT>(*Pass, IR))
    continue;                               // :73-74 被 instrumentation 跳过
  PreservedAnalyses PassPA = Pass->run(IR, AM, ExtraArgs...);
  AM.invalidate(IR, PassPA);                // :80 唯一的失效入口
  PI.runAfterPass<IRUnitT>(*Pass, IR, PassPA);
  PA.intersect(std::move(PassPA));          // :88
}
```

三件事值得记住：

1. **失效只有一个入口** `AM.invalidate(IR, PA)`，而且发生在 `run` 返回之后、`runAfterPass` 之前。所以 instrumentation 看到的永远是"已失效"状态的分析缓存，不会有 stale 引用。
2. **`invalidate` 不是遍历全部缓存**。它构造一个 `Invalidator`（`PassManager.h:316`），按"分析之间声明的依赖"做 DFS：`invalidate<PassT>()` 拿到 `ResultConceptT`，调用用户的 `Result::invalidate(IR, PA, Inv)`，如果返回 true 就删除，并向依赖它的分析传播。`PassManager.h:326-332` 的注释把语义写死了：第一次调用建立依赖图缓存，之后复用；**形成循环依赖是错误**。
3. **默认实现是全失效**。`AnalysisInfoMixin` 提供的结果类型如果没有自定义 `invalidate`，框架按"最保守"处理——直接丢弃。这不是偷懒，而是安全默认：分析作者忘记实现失效判断时，宁可多算一遍也不能给出过期结果。

真实例子：`DominatorTree`。`llvm/include/llvm/IR/Dominators.h:150` 是结果类型 `class DominatorTree : public DominatorTreeBase<BasicBlock, false>`，`:162-163` 声明了 `bool invalidate(Function &F, const PreservedAnalyses &PA, FunctionAnalysisManager::Invalidator &)`；`:270-282` 是 `DominatorTreeAnalysis : public AnalysisInfoMixin<DominatorTreeAnalysis>`（`static AnalysisKey Key`、`using Result = DominatorTree`）。

保留侧的真实现：`llvm/lib/Transforms/InstCombine/InstructionCombining.cpp:6312` 一行 `PA.preserveSet<CFGAnalyses>();` 意味着"指令变了但 CFG 形状没变"，于是 dominator tree 被留下。丢掉的场景：任何会 `splitBlock` / 删边 / 改 `invoke` 的 pass 只能 `PreservedAnalyses::none()`，dominator tree 当场作废、下次 `getResult` 重算。这套"保守声明 + 精确声明"的分层，是 New PM 比 Legacy 快的主要原因之一。

### 3.6 `PassBuilder`：默认流水线怎么拼，`-passes=` 怎么解析，扩展点在哪

`llvm/lib/Passes/PassBuilder.cpp`（3021 行）负责命令行与流水线拼装，默认优化流水线被拆到 `PassBuilderPipelines.cpp`：

| 函数 | 位置 | 作用 |
|---|---|---|
| `PassBuilder::buildPerModuleDefaultPipeline(OptimizationLevel, ThinOrFullLTOPhase)` | `PassBuilderPipelines.cpp:1767` | `-O1/-O2/-O3` 的模块级主流水线；`Level == O0` 时直接转发（`:1770`） |
| `PassBuilder::buildO0DefaultPipeline(...)` | `PassBuilderPipelines.cpp:2410` | `-O0`：只做 `AlwaysInliner`、`LowerExpect` 这类必须做的清理（`:2413` 有断言"should only be used with O0"） |
| `PassBuilder::buildFunctionSimplificationPipeline(OptimizationLevel, ThinOrFullLTOPhase)` | `PassBuilderPipelines.cpp:627` | 函数级简化流水线（InstCombine/SimplifyCFG/GVN 等），被 inliner 与主流水线反复调用 |
| `PassBuilder::buildInlinerPipeline(...)` | `PassBuilderPipelines.cpp:970` | 内联 + 内联后的函数简化，`buildModuleOptimizationPipeline` 里被调用（`:1328`） |
| `PassBuilder::buildModuleOptimizationPipeline(...)` | `PassBuilderPipelines.cpp:1515` | 向量化 + 循环优化 + 指令调度前的收尾 |

`-passes=` 的语法由 `PassBuilder.cpp` 里的递归下降解析器实现：`parseModulePass`（`:2072`）、`parseFunctionPass`（`:2361`）、`parseFunctionPassPipeline`（`:2654`）、`parseModulePassPipeline`（`:2696`）、`parsePassPipeline`（`:2708 / :2759 / :2782 / :2804 / :2818`）。所以 `module(function(mem2reg))` 的含义是"在 Module 层依次执行：进入 `module(...)` 括号里的内容；其中 `function(...)` 表示用一个 Module→Function adaptor 把括号内的函数级流水线跑在每个函数上"。实测：

```bash
./build-dbg/bin/opt -passes='module(function(mem2reg))' -S \
  llvm/test/Transforms/MyResearch/mark.ll
```

### 3.6.1 扩展点与命令行

**扩展点**：这里必须纠正一个常见过时说法——`PassBuilder::ExtensionPoint` / `EP_*` 枚举在 23.1.7 里**已经不存在**（`grep -rn 'EP_Peephole\|EP_ModuleOptimizerEarly' llvm/` 零命中）。现在是**13 个**逐点注册函数（`grep -c 'register[A-Za-z]*EPCallback' llvm/include/llvm/Passes/PassBuilder.h` = 13），`llvm/include/llvm/Passes/PassBuilder.h`：

| 注册函数 | 行号 | 插入位置语义 |
|---|---|---|
| `registerPeepholeEPCallback` | `:424` | 函数级 peephole 之后（每个简化流水线末尾，`PassBuilderPipelines.cpp:514/608/621/678` 调用） |
| `registerLateLoopOptimizationsEPCallback` | `:438` | 循环优化晚期 |
| `registerLoopOptimizerEndEPCallback` | `:448` | 循环优化器结束 |
| `registerScalarOptimizerLateEPCallback` | `:458` | 标量优化晚期 |
| `registerCGSCCOptimizerLateEPCallback` | `:469` | CGSCC 优化晚期（跨函数分析的最佳插入点） |
| `registerVectorizerStartEPCallback` | `:480` | 向量化之前 |
| `registerVectorizerEndEPCallback` | `:491` | 向量化之后、循环优化收尾之前 |
| `registerPipelineStartEPCallback` | `:501` | 整个流水线最前 |
| `registerPipelineEarlySimplificationEPCallback` | `:510` | 早期简化阶段 |
| `registerOptimizerEarlyEPCallback` | `:520` | 主优化器早期 |
| `registerOptimizerLastEPCallback` | `:530` | 优化器最后（`PassBuilderPipelines.cpp:402-405` 触发） |
| `registerFullLinkTimeOptimizationEarlyEPCallback` | `:540` | Full LTO 早期 |
| `registerFullLinkTimeOptimizationLastEPCallback` | `:549` | Full LTO 最后 |

这 13 个函数覆盖的调用点各不相同：Peephole 在每个简化流水线末尾被调 4 次以上（`:514/608/621/678/799/835/873`），而 OptimizerLast 只在模块流水线收尾（`:1692`、`:1933`、`:2524`）触发。下游按"我要看/改什么"选点，不要一律挂 PipelineStart。

命令行侧每个扩展点都有对应的 `-passes-ep-*` 选项（`llvm/tools/opt/NewPMDriver.cpp:102-153`：`passes-ep-peephole`、`passes-ep-vectorizer-start`、`passes-ep-pipeline-start` …），`registerEPCallbacks`（`:259-320`）先用 `tryParsePipelineText<FunctionPassManager>(PB, PeepholeEPPipeline)` 判空，再注册回调。

这套设计的意义：**下游/插件不改 LLVM 主流水线代码**，只在某个"相"的边界挂自己的 pass。MLIR、Flang、各家 GPU 后端都靠这个挂载。

### 3.7 名字注册：`PassRegistry.def` 与 `PassBuilder.cpp` 的两遍包含

`opt -passes=my-mark` 是怎么找到 `MyMarkPass` 的？答案是一个 X-macro 文件被**包含两遍**。

第一遍在 `llvm/lib/Passes/PassBuilder.cpp` 的解析器里，把每个宏展开成"名字 → 尝试构造 pass 并塞进 manager"的代码；第二遍在 `:588-623`，把同一份清单展开成"类名 → 名字"的映射表：

```cpp
// llvm/lib/Passes/PassBuilder.cpp:588-614（节选）
#define FUNCTION_PASS(NAME, CREATE_PASS)                                       \
  PIC->addClassToPassName(decltype(CREATE_PASS)::name(), NAME);
#include "PassRegistry.def"
```

`PassRegistry.def:16` 开头就写着 `// NOTE: NO INCLUDE GUARD DESIRED!`——故意的，因为它要被反复包含。文件里按种类分段，每段自带 `#ifndef XXX / #define XXX(...) / #endif` 兜底：`MODULE_ANALYSIS`（`:19`）、`MODULE_PASS`（`:55`）、`FUNCTION_ANALYSIS`（`:360`）、`FUNCTION_PASS`（`:417`）、`CGSCC_PASS`（`:329`）、`LOOP_PASS`（`:786`）以及各自的 `_WITH_PARAMS` 变体。

> 注：`my-mark` / `my-stats` / `FunctionStatsAnalysis` 与 `llvm/lib/Transforms/MyResearch/`、`llvm/test/Transforms/MyResearch/` 都是**本仓库为教学新增的实验 pass**，不在上游 LLVM 23.1.7 中；拿官方 tarball 对不上这三行是正常的。

本仓库 `MyResearch` 的三行真实注册（注意位置：分析登记在 FUNCTION_ANALYSIS 段，pass 登记在 FUNCTION_PASS 段）：

```text
llvm/lib/Passes/PassRegistry.def:362:FUNCTION_ANALYSIS("my-stats-analysis", FunctionStatsAnalysis())
llvm/lib/Passes/PassRegistry.def:503:FUNCTION_PASS("my-mark", MyMarkPass())
llvm/lib/Passes/PassRegistry.def:504:FUNCTION_PASS("my-stats", MyStatsPass())
```

这个映射表还有第二个用途：`PassManagerImpl.h:44-47` 用 `PI.getPassNameForClassName(ClassName)` 把 C++ 类名翻译回 `-passes=` 名字，所以 `-debug-pass-manager` 打印的是 `MyStatsPass`、`VerifierPass` 这种可读名字，而不是 mangled name。

### 3.8 `PassInstrumentation`：不改业务代码加能力

`llvm/include/llvm/IR/PassInstrumentation.h` 定义了一套**观察者回调**：`:74 class PassInstrumentationCallbacks`、`:114 registerBeforeNonSkippedPassCallback`、`:119 registerAfterPassCallback(CallableT C, bool ToFront = false)`、`:206 class PassInstrumentation`（真正被传给 pass 的句柄，`:258 runAfterPass`、`:269 runAfterPassInvalidated`）、`:346 class PassInstrumentationAnalysis`（作为"分析"存进 AnalysisManager，于是每个 IR 单元都能取到）。

框架只在 `PassManagerImpl.h:73/84` 两处调用它，但所有横切能力都从这里长出来：

| 能力 | 实现类（`llvm/include/llvm/Passes/StandardInstrumentations.h`） | 开关 |
|---|---|---|
| 打印 pass 执行轨迹 | `PrintPassInstrumentation`（`:134`，构造参数 `(bool Enabled, PrintPassOptions Opts)`） | `-debug-pass-manager`（`NewPMDriver.cpp:78-90`，`enum class DebugLogging { None, Normal, Verbose, Quiet }`） |
| 统计每个 pass 耗时 | `PassTimingInfo`（`llvm/include/llvm/IR/PassTimingInfo.h:51`） | `-time-passes`（`llvm/lib/IR/PassTimingInfo.cpp:41`）、`-time-passes-per-run`（`:45`） |
| 跳过 `optnone` 函数 | `OptNoneInstrumentation`（`:107`） | 默认开 |
| 每步后验 IR | `VerifyInstrumentation`（`:479`） | `-verify-each` |
| 打印 IR 快照 | `PrintIRInstrumentation` 等 | `-print-after-all` / `-print-before` |
| 汇总注册 | `StandardInstrumentations`（`:620`，在 `StandardInstrumentations.cpp:2439-2449` 构造上述对象） | 由 `PassBuilder` 统一注册 |

这就是"横切关注点用回调而不是改主循环"的教科书案例：加一个新的"pass 执行时采集 profile"能力，只需要写一个回调类并 `registerAfterPassCallback`，`PassManagerImpl.h` 一行都不用改。

---

## 4. 一次真实执行路径

### 4.1 `opt -passes=my-stats` 的完整调用链

入口在 `llvm/tools/opt/opt.cpp` → `NewPMDriver.cpp` 的 `runPassPipeline`：解析 `-passes=` 字符串（上一节的 `parsePassPipeline` 家族）→ 构造 `ModulePassManager` → `MPM.run(M, MAM)`。

之后的实际轨迹（用本机实测输出作证，命令与输出都真实跑过）：

```bash
./build-dbg/bin/opt -passes=my-stats -disable-output llvm/test/Transforms/MyResearch/stats.ll
# [my-stats] simple: blocks=1 insts=3 calls=0
# [my-stats] with_call: blocks=2 insts=5 calls=1

./build-dbg/bin/opt -passes=my-stats -disable-output -debug-pass-manager \
  llvm/test/Transforms/MyResearch/stats.ll
# Running analysis: InnerAnalysisManagerProxy<AnalysisManager<Function>, Module> on [module]
# Running pass: MyStatsPass on simple (3 instructions)
# Running analysis: FunctionStatsAnalysis on simple
# [my-stats] simple: blocks=1 insts=3 calls=0
# ...
# Running pass: VerifierPass on [module]
# Running analysis: VerifierAnalysis on [module]
```

调用链：

1. `PassManager<Module>::run`（`PassManagerImpl.h:27`）拿到 `PreservedAnalyses::all()`（`:56`），取出 `PassInstrumentation`（`:62-64`）。
2. 第一个 pass 是 `ModuleToFunctionPassAdaptor`，它的 `run`（`llvm/lib/IR/PassManager.cpp:107`）先 `AM.getResult<FunctionAnalysisManagerModuleProxy>(M).getManager()`（`:109-110`）拿到函数级 manager —— 这正是 debug 输出第一行 `InnerAnalysisManagerProxy<...>` 的来源。
3. 对每个 `Function`：`PI.runBeforePass`（`:117-125`）→ `Pass->run(F, FAM)`（`:127`）→ `FAM.invalidate(F, ...)`（`:132`）→ `PA.intersect`（`:138`），最后 `PA.preserveSet<AllAnalysesOn<Function>>()` 与 `preserve<FunctionAnalysisManagerModuleProxy>()`（`:141-147`）。
4. 我们的 `MyStatsPass::run`（`llvm/lib/Transforms/MyResearch/MyResearch.cpp:51`）内部 `AM.getResult<FunctionStatsAnalysis>(F)` 触发 `FunctionStatsAnalysis::run`（debug 输出的 `Running analysis: FunctionStatsAnalysis on simple`），只算一次；第二个函数到来时缓存已经按 `Function*` 分开存好。
5. 返回 `PreservedAnalyses::all()`（`MyResearch.cpp:55`，只读 pass 的标准返回），框架 `invalidate` 时 `areAllPreserved()` 短路，什么都不丢。
6. 收尾 `VerifierPass`（`opt` 默认加的），debug 输出最后两行。

对比改写型 pass：`MyMarkPass::run`（`MyResearch.cpp:66`）会 `F.addFnAttr(...)`，然后返回 `PreservedAnalyses::none()`（`:78`）——因为改的是函数属性，可能影响内联/属性推导等一堆分析，最省事也最安全。

### 4.2 动手写一个 pass 的 8 步清单（以 `MyResearch` 为真实范例）

1. **声明头文件**：`llvm/include/llvm/Transforms/MyResearch/MyResearch.h`（67 行）。分析用 `AnalysisInfoMixin` + `static AnalysisKey Key`（`:38-43`），pass 用 `PassInfoMixin`（`:49`、`:60`）。头注释 `:8-10` 明确警告：分析必须写在 `namespace llvm` 里，否则 `PassRegistry.def` 引用不到会触发 `assert(AnalysisPasses.count(PassT::ID()))`。
2. **实现 `run`**：`llvm/lib/Transforms/MyResearch/MyResearch.cpp`。`DEBUG_TYPE` 在 `:23`，`STATISTIC(NumMarked, ...)` 在 `:25`，分析 key 定义在 `:31`、`FunctionStatsAnalysis::run` 在 `:33`，只读 pass `MyStatsPass::run` 在 `:51-56`（返回 `all()`），改写 pass `MyMarkPass::run` 在 `:66-79`（返回 `none()`）。`STATISTIC` 宏定义在 `llvm/include/llvm/ADT/Statistic.h:168`。
3. **注册名字**：`PassRegistry.def` 三行（`:362` 分析、`:503`/`:504` 两个 pass）。漏了这一步，`-passes=my-mark` 会报 "unknown pass"。
4. **加 CMake**：`llvm/lib/Transforms/MyResearch/CMakeLists.txt` 用 `add_llvm_component_library(LLVMMyResearch ...)`，`DEPENDS intrinsics_gen`（生成头依赖，TableGen 产物先于本库编译），`LINK_COMPONENTS Analysis Core Support`。同时上一层 `llvm/lib/Transforms/CMakeLists.txt` 要 `add_subdirectory(MyResearch)`。
5. **加 lit 测试**：`llvm/test/Transforms/MyResearch/mark.ll:1` 的 RUN 行是 `opt -passes=my-mark -my-mark-threshold=2 -S < %s | FileCheck %s`，CHECK 在 `:8-10`；`stats.ll:1` 用 `2>&1 | FileCheck` 抓 stderr。
6. **跑 `opt -passes=`**：见 4.1 的实测命令；`-my-mark-threshold=2` 是本仓库给 `MyMarkPass` 加的 `cl::opt`。
7. **看 `-debug-pass-manager`**：确认 pass 真的被调度、`isRequired()` 是否生效（`MyResearch.h:52` 的 `static bool isRequired() { return true; }` 保证 `-O0` 与 `optnone` 函数也跑）。
8. **提交注意点**：`clang-format` 过格式；`llvm/docs/ReleaseNotes.md` 加一行；新分析必须注册到 `PassRegistry.def` 且 `invalidate` 语义写清；assertions 构建下跑 `check-llvm`；不要动别人的 `PassRegistry.def` 段落位置（按字母序插入，减少冲突）。

---

## 5. 为什么这样设计

### 5.1 候选方案对比

**方案 A：每个 pass 继承一个 `Pass` 虚基类，虚函数 `runOnFunction()`（Legacy 的路）**

- 代价：分析与 pass 的身份、依赖、保留集合全部靠运行期字符串/地址，编译期零检查（`PassAnalysisSupport.h:128` 的 `addPreserved(StringRef Arg)` 把名字耦合进 API）；pipeline 结构写死在 `*PassManagerImpl` 里，无法表达任意嵌套；每个 pass 是全局单例，跨函数并行必须先解决状态复制。
- LLVM 的选择：保留给 codegen（那里 pass 之间确实线性、状态重），中端全部换掉。

**方案 B：不引入框架，每个工具自己 `for (Function &F : M) instcombine(F);` 手搓**

- 代价：分析结果无法跨 pass 复用（每个工具都要重算 dominator tree），失效靠人肉约定；`opt` 的 `-passes=` 这种"用户可编排流水线"根本不可能出现；插件无法扩展。对一个要被几十个团队共用的基础设施来说不可接受。
- 但要注意：**小项目里这个方案是对的**。框架的收益随 pass 数量与分析成本超线性增长，5 个 pass 的项目手搓更省事。

**方案 C：pass 自己管缓存（框架只做调度，失效由 pass 手动调用）**

- 代价：N 个 pass × M 个分析 = N·M 处手写失效代码，任何一处漏写就是"用了过期 dominator tree"的静默错误，而这类 bug 在优化器里表现为错误代码生成，极难定位。
- LLVM 的选择：把失效收进 `AnalysisManager::invalidate` 一个入口（`PassManagerImpl.h:80`），并用"返回值声明保留集"把责任显式化。代价是每个 pass 作者必须理解 `PreservedAnalyses` 语义；写错 `all()` 的后果比写错 `none()` 严重得多。

**方案 D：用 RTTI/`typeid` 或 `std::type_index` 做分析键**

- 代价：LLVM 全局关 RTTI（`-fno-rtti`），且 `typeid` 在跨 DSO 场景下比较语义脆弱；更关键的是 `type_index` 无法做"分析集合"（`CFGAnalyses`）这种多对一映射。
- LLVM 的选择：`AnalysisKey` 静态成员地址 + `SmallPtrSet`，零 RTTI、O(1)、可分组。

**方案 E：`-passes=` 用集中式 `switch (name)` 注册，而不是 X-macro `.def`**

- 代价：每加一个 pass 就要改一个 3000 行的 switch，冲突热点；且"类名 → 名字"的映射要再手写一份，容易与解析表不同步。
- LLVM 的选择：`.def` 文件被包含多遍（`PassBuilder.cpp:588-623`），一次声明同时生成解析表、名字表和文档用的清单。代价是宏展开后的报错位置难读（见 5.2）。

### 5.2 这套设计的代价（写文档不吹的好处）

1. **`PreservedAnalyses` 语义容易写错**。`all()` 是"我什么都没改"的强断言，一个只想改 debug info 的 pass 顺手 `all()` 就会让下游拿到过期分析。LLVM 用 `-verify-each` + `verifyNotInvalidated`（`PassManager.h:469-476`）在 assertions 构建里兜底，release 构建没有这层保护。
2. **模板 + 类型擦除导致编译期成本**。`PassManager.h:222-224` 的注释就是这个成本的直接证据；`extern template`（`:258`/`:267`）是它的补丁。
3. **X-macro 的可读性差**。`PassRegistry.def` 里一行 `FUNCTION_PASS("name", FooPass())` 在 IDE 里跳不到定义，报错信息会指向宏展开处。这是用"声明即注册"换来的。
4. **`Invalidator` 的依赖图缓存需要正确性证明**。循环依赖是 UB（`PassManager.h:326-332`），只能靠代码审查。

---

## 6. 可迁移到你自己项目的结论

1. **两级拆分是最值钱的一条**：把"做什么"（策略对象，无状态、可组合）与"按什么顺序做"（调度器，持有缓存与生命周期）分开。调度器暴露 `add(Strategy)`，策略只依赖一个窄接口。
2. **用返回值表达副作用，而不是靠文档约定**。`PreservedAnalyses` 的本质是"每个处理单元必须声明自己对共享缓存的影响"，这比"记得调用 invalidate"可靠一个数量级。你的缓存层可以照抄：`Result process(Input&, Cache&) -> InvalidationSet`。
3. **类型擦除用手写 `Concept/Model` 而不是 `std::function`**：前者能保留 `PassT` 的静态信息（`decltype(CREATE_PASS)::name()` 就靠它），后者会丢。
4. **安全默认 + 精确优化**：`invalidate` 默认全失效、`none()` 是保守选项，让"忘记写"退化为性能问题而不是正确性问题。任何缓存系统都该这么设计。
5. **横切能力走回调注册表**：日志、计时、校验、profile 全部通过 `PassInstrumentation` 挂载，主循环只有两行调用点。你的框架如果开始出现 `if (enableLogging)`，就该抽回调了。
6. **扩展点按"相"划分，而不是一个万能 hook**：`register*EPCallback` 覆盖 13 个相位（逐点注册），比一个 `registerHook("anywhere")` 可维护得多。
7. **声明式注册表（`.def`/X-macro）适合"清单会长到几百条"的场景**；条目少于 20 时直接写 `switch` 更好读。

## 源码锚点

按"读这一篇时会产生的疑问"分组；每行只给一个**关键单行**，区间请用编辑器自行展开。

| 文件:行号 | 看什么 |
|---|---|
| **A. 核心模板与类型擦除** | |
| `llvm/include/llvm/IR/PassManager.h:187` | `class PassManager` 模板定义（三个模板参数） |
| `llvm/include/llvm/IR/PassManager.h:218` | `addPass` 第一支重载：普通 pass → `PassModel` 包装 |
| `llvm/include/llvm/IR/PassManager.h:237` | `addPass` 第二支重载：同类型 manager 被压平 |
| `llvm/include/llvm/IR/PassManager.h:248` | `std::vector<std::unique_ptr<PassConceptT>> Passes`——擦除后的存储 |
| `llvm/include/llvm/IR/PassManager.h:258` | `extern template`，编译期成本的补丁 |
| `llvm/include/llvm/IR/PassManager.h:261` | `using Module 级 PM` |
| `llvm/include/llvm/IR/PassManager.h:270` | `using Function 级 PM` |
| `llvm/include/llvm/IR/PassManager.h:277` | `class AnalysisManager` 起点 |
| **B. 分析缓存与失效协议** | |
| `llvm/include/llvm/IR/Analysis.h:115` | `PreservedAnalyses::none()` |
| `llvm/include/llvm/IR/Analysis.h:139` | `preserve()`：先撤销"不保留"再插入 |
| `llvm/include/llvm/IR/Analysis.h:171` | 模板版 `abandon<AnalysisT>()` |
| `llvm/include/llvm/IR/Analysis.h:183` | `abandon(AnalysisKey*)` 的真实实现 |
| `llvm/include/llvm/IR/Analysis.h:193` | `intersect`：保留集交集 + 不保留集并集 |
| `llvm/include/llvm/IR/Analysis.h:233` | `PreservedAnalysisChecker` |
| `llvm/include/llvm/IR/Analysis.h:275` | `getChecker()` |
| `llvm/include/llvm/IR/Analysis.h:317` | `SmallPtrSet<void*, 2> PreservedIDs` |
| `llvm/include/llvm/IR/Analysis.h:326` | `SmallPtrSet<AnalysisKey*, 2> NotPreservedAnalysisIDs` |
| `llvm/lib/IR/PassManager.cpp:163` | `CFGAnalyses::SetKey` 的定义 |
| `llvm/lib/IR/PassManager.cpp:165` | `AllAnalysesKey` 的定义 |
| **C. 跨层调度与框架主循环** | |
| `llvm/include/llvm/IR/PassManager.h:316` | `Invalidator`：依赖图 DFS 的入口 |
| `llvm/include/llvm/IR/PassManager.h:434` | `getResult`：哈希查找 + `static_cast` 还原 |
| `llvm/include/llvm/IR/PassManager.h:873` | `ModuleToFunctionPassAdaptor` |
| `llvm/lib/IR/PassManager.cpp:107` | adaptor 的真实调度：拿 FAM、逐函数跑、汇总 PA |
| `llvm/include/llvm/IR/PassManagerImpl.h:56` | 主循环：`PreservedAnalyses::all()` 起点 |
| `llvm/include/llvm/IR/PassManagerImpl.h:80` | 唯一的失效入口 `AM.invalidate` |
| `llvm/include/llvm/IR/PassManagerImpl.h:88` | `PA.intersect`：子 pass 结果汇总 |
| `llvm/lib/IR/PassManager.cpp:141` | adaptor 保留 `AllAnalysesOn<Function>` 与 Proxy |
| **D. 默认流水线与名字注册** | |
| `llvm/lib/Passes/PassBuilderPipelines.cpp:627` | `buildFunctionSimplificationPipeline` |
| `llvm/lib/Passes/PassBuilderPipelines.cpp:970` | `buildInlinerPipeline` |
| `llvm/lib/Passes/PassBuilderPipelines.cpp:1515` | `buildModuleOptimizationPipeline` |
| `llvm/lib/Passes/PassBuilderPipelines.cpp:1767` | `-O1/-O2/-O3` 主流水线入口 |
| `llvm/lib/Passes/PassBuilderPipelines.cpp:2410` | `-O0` 流水线入口 |
| `llvm/lib/Passes/PassBuilder.cpp:2072` | `parseModulePass`：`-passes=` 递归下降 |
| `llvm/lib/Passes/PassBuilder.cpp:2654` | `parseFunctionPassPipeline` |
| `llvm/lib/Passes/PassBuilder.cpp:2696` | `parseModulePassPipeline` |
| `llvm/lib/Passes/PassBuilder.cpp:588` | `.def` 第二遍包含的宏定义起点 |
| `llvm/lib/Passes/PassRegistry.def:16` | "NO INCLUDE GUARD DESIRED" 的显式声明 |
| `llvm/lib/Passes/PassRegistry.def:362` | `my-stats-analysis` 注册行 (本机新增) |
| `llvm/lib/Passes/PassRegistry.def:503` | `my-mark` 注册行 (本机新增) |
| `llvm/lib/Passes/PassRegistry.def:504` | `my-stats` 注册行 (本机新增) |
| **E. 扩展点与命令行** | |
| `llvm/include/llvm/Passes/PassBuilder.h:424` | 13 个 `register*EPCallback` 的第一个（Peephole） |
| `llvm/include/llvm/Passes/PassBuilder.h:530` | `registerOptimizerLastEPCallback` |
| `llvm/tools/opt/NewPMDriver.cpp:76` | `enum class DebugLogging` |
| `llvm/tools/opt/NewPMDriver.cpp:102` | `-passes-ep-*` 选项 |
| **F. instrumentation** | |
| `llvm/include/llvm/IR/PassInstrumentation.h:74` | `PassInstrumentationCallbacks` |
| `llvm/include/llvm/IR/PassInstrumentation.h:206` | `PassInstrumentation`（传给 pass 的句柄） |
| `llvm/include/llvm/IR/PassInstrumentation.h:346` | `PassInstrumentationAnalysis` |
| `llvm/include/llvm/Passes/StandardInstrumentations.h:134` | `PrintPassInstrumentation`（`-debug-pass-manager`） |
| `llvm/include/llvm/Passes/StandardInstrumentations.h:479` | `VerifyInstrumentation`（`-verify-each`） |
| `llvm/include/llvm/Passes/StandardInstrumentations.h:620` | `StandardInstrumentations` 汇总构造 |
| **G. 本机实验 pass（上游 23.1.7 无）** | |
| `llvm/include/llvm/Transforms/MyResearch/MyResearch.h:38` | `FunctionStatsAnalysis` 的最小声明骨架 (本机新增) |
| `llvm/include/llvm/Transforms/MyResearch/MyResearch.h:52` | `isRequired()` 的写法 (本机新增) |
| `llvm/include/llvm/Transforms/MyResearch/MyResearch.h:60` | `MyMarkPass` 声明 (本机新增) |
| `llvm/lib/Transforms/MyResearch/MyResearch.cpp:23` | `DEBUG_TYPE` (本机新增) |
| `llvm/lib/Transforms/MyResearch/MyResearch.cpp:33` | 分析的 `run` (本机新增) |
| `llvm/lib/Transforms/MyResearch/MyResearch.cpp:51` | 只读 pass 的 `run` (本机新增) |
| `llvm/lib/Transforms/MyResearch/MyResearch.cpp:66` | 改写 pass 的 `run` (本机新增) |
| `llvm/test/Transforms/MyResearch/mark.ll:1` | 端到端 lit 测试的 RUN 行 (本机新增) |
