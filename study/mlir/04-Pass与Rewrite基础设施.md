# 04 Pass 与 Rewrite 基础设施：调度、分析缓存与 pattern 驱动

> 版本基线：LLVM 23.1.7。所有 `文件:行号` 都在 `/home/admin/llvm` 下核对过。

## 1. 一句话定位

MLIR 把"变换 IR"这件事拆成两个互不耦合的层次：**Pass 层**负责"什么时候、在哪个 op 上、按什么顺序跑"，**Rewrite 层**负责"这一次改写具体怎么安全地改"。Pass 层管调度与缓存，Rewrite 层管 IR 不变式与终止性。

读完这一篇，你应该能回答：

1. `PassManager` 与 `OpPassManager` 是什么关系？为什么一个 `PassManager` 能同时持有多个 `OpPassManager` 还能并行跑？
2. `OperationPass<func::FuncOp>` 的类型信息到底存在哪？`canScheduleOn` 与 `classof` 各自解决什么问题？
3. Analysis 的失效粒度为什么是"按 op"，`PreservedAnalyses` 相比 LLVM 旧 PM 的布尔标记省掉了什么？
4. 为什么改写必须走 `PatternRewriter`，直接 `op->erase()` 会破坏哪三样东西？
5. greedy driver 为什么要"迭代到不动点"，`maxIterations` 与 `maxNumRewrites` 分别防的是什么事故？

## 2. 架构图

先看调度层的嵌套关系。注意箭头方向：**依赖方指向被依赖方**，这里表达"谁持有谁"。

```mermaid
flowchart TB
  subgraph DRIVE["驱动层"]
    OPT["mlir-opt"] --> CL["PassPipelineCLParser<br/>-pass-pipeline"]
  end
  subgraph SCHED["调度层"]
    PM["PassManager<br/>继承 OpPassManager"] --> OPM1["OpPassManager<br/>anchor: builtin.module"]
    OPM1 --> ADP["OpToOpPassAdaptor<br/>一个伪 Pass"]
    ADP --> OPM2["OpPassManager<br/>anchor: func.func"]
    OPM2 --> P1["Canonicalizer"]
    OPM2 --> P2["CSE"]
  end
  subgraph EXEC["执行层"]
    AM["AnalysisManager<br/>每个 op 一个 NestedAnalysisMap"]
    PI["PassInstrumentor<br/>IRPrinting / Timing"]
  end
  CL --> PM
  P1 --> AM
  P1 --> PI
```

关键点：**嵌套不是语法糖，而是真实的对象结构**。`pm.nest<func::FuncOp>()` 返回一个内层 `OpPassManager&`，而 `OpPassManager` 里面装的是一个 `OpToOpPassAdaptor`，这个 adaptor 本身也是一个 `Pass`，它负责"遍历当前 op 的所有子 op，对每个子 op 跑内层 pipeline"。

## 3. 关键抽象

### 3.1 Pass 基类：三种能力，三个虚函数

`mlir/include/mlir/Pass/Pass.h:52` 定义 `Pass`。它只要求派生类提供极少的东西：

| 成员 | 位置 | 作用 |
|---|---|---|
| `runOnOperation()` | `Pass.h:181` | 纯虚，真正干活的地方 |
| `getArgument()` | `Pass.h:76` | 返回 `"canonicalize"` 这类注册名，默认空串 |
| `getDescription()` | `Pass.h:80` | `--help` 里的一行说明 |
| `getDependentDialects()` | `Pass.h:72` | 声明本 pass 会创建哪些 dialect 的实体 |
| `canScheduleOn()` | `Pass.h:196` | 静态调度过滤：这个 pass 能不能挂在某类 op 上 |
| `getOperation()` | `Pass.h:220` | 当前被处理的 op（`Operation*`） |
| `signalPassFailure()` | `Pass.h:226` | 置位 `irAndPassFailed` 的 int 位 |

`signalPassFailure` 的实现只有一行，注意它把"IR 指针"和"失败标记"塞进了同一个 `PointerIntPair`：

```cpp
// mlir/include/mlir/Pass/Pass.h:36
llvm::PointerIntPair<Operation *, 1, bool> irAndPassFailed;
// mlir/include/mlir/Pass/Pass.h:226
void signalPassFailure() { getPassState().irAndPassFailed.setInt(true); }
```

这个设计很"抠"：pass 状态对象在 pipeline 里按需分配，指针的最低位本来就空着（`Operation*` 至少 8 字节对齐），于是失败标记不额外占内存。代价是读代码时必须知道 `getOperation()` 内部做的是 `getPointer()`。

### 3.2 类型化：`OperationPass<OpT>` 与 `PassWrapper`

#### 3.2.1 op 类型怎么编码进 pass 的身份

`OperationPass<OpT>`（`Pass.h:367`）把 op 类型编码进 pass 的身份：

```cpp
// mlir/include/mlir/Pass/Pass.h:367-389（节选）
template <typename OpT = void>
class OperationPass : public Pass {
protected:
  OperationPass(TypeID passID) : Pass(passID, OpT::getOperationName()) {}
  static bool classof(const Pass *pass) {
    return pass->getOpName() == OpT::getOperationName();
  }
  bool canScheduleOn(RegisteredOperationName opName) const final {
    return opName.getStringRef() == getOpName();
  }
  OpT getOperation() { return cast<OpT>(Pass::getOperation()); }
};
```

三个细节值得学：

1. **op 名是构造参数，不是模板里的字符串常量**。`Pass(passID, OpT::getOperationName())` 把锚点存成运行期的 `std::optional<StringRef> opName`（`Pass.h:84`），所以 `PassManager` 可以在运行期比较、可以在文本 pipeline 里按名字查表。
2. `classof` 用在 `dyn_cast<OperationPass<...>>`，`canScheduleOn` 用在调度器的合法性检查。两者判断的依据是同一个东西（`getOpName()`），但一个服务于类型转换，一个服务于错误诊断。
3. `PassWrapper<PassT, BaseT>`（`Pass.h:470`）是 CRTP 补丁，只补 `getName()` 和 `clonePass()`。它是给"不想写 TableGen 声明"的老式 pass 用的，官方注释明确写了 "This should only be used for passes that are not suitably represented using the declarative pass specification"。

#### 3.2.2 一个最小可用的 pass

能编译的最小形态（20 行内）：

```cpp
// 手写 pass：统计 func.func 里的 arith.addi 个数
struct CountAddiPass : public PassWrapper<CountAddiPass,
                                          OperationPass<func::FuncOp>> {
  MLIR_DEFINE_EXPLICIT_INTERNAL_INLINE_TYPE_ID(CountAddiPass)
  StringRef getArgument() const final { return "count-addi"; }
  StringRef getDescription() const final { return "count arith.addi"; }
  void runOnOperation() override {
    int64_t n = 0;
    getOperation().walk([&](arith::AddIOp) { ++n; });
    llvm::errs() << "addi count = " << n << "\n";
    if (n > 1000) signalPassFailure();   // 主动放弃本次 pipeline
  }
};
// 注册（命名空间作用域）：static PassRegistration<CountAddiPass> reg;
```

### 3.3 嵌套模型：`OpPassManager` 是"绑定了锚点的 pass 列表"

`mlir/include/mlir/Pass/PassManager.h:46` 是 `OpPassManager`。它的核心状态只有两样：锚点名（`opName`，可以是 `"any"`）和一串 pass。

```cpp
// mlir/include/mlir/Pass/PassManager.h:94-116（节选）
OpPassManager &nest(OperationName nestedName);   // 新建/取回内层 PM
OpPassManager &nest() { return nest(getAnyOpAnchorName()); }
void addPass(std::unique_ptr<Pass> pass);
template <typename OpT>
void addNestedPass(std::unique_ptr<Pass> pass) { nest<OpT>().addPass(std::move(pass)); }
```

`"any"` 这个哨兵值由 `getAnyOpAnchorName()` 给出（`PassManager.h:137`），语义是"任何合法 op 都行"，对应文本语法里的 `any`。

`PassManager`（`PassManager.h:232`）继承 `OpPassManager`，额外提供 `run(Operation*)`（`:254`）、`enableVerifier`（`:276`）、`enableTiming`（`:437`）。**一个 `PassManager` 持有多个 `OpPassManager` 时，它们是并行跑的**，因为不同 op 的子树互不相交。这一点直接体现在 `OpToOpPassAdaptor::runOnOperationAsyncImpl`：

```cpp
// mlir/lib/Pass/Pass.cpp:913-1001（节选）
void OpToOpPassAdaptor::runOnOperationAsyncImpl(bool verifyPasses) {
  ...
  std::vector<std::atomic<bool>> activePMs(asyncExecutors.size());
  parallelForEach(context, opInfos, [&](OpPMInfo &opInfo) {
    OpPassManager &pm = asyncExecutors[pmIndex][opInfo.passManagerIdx];
    LogicalResult pipelineResult = runPipeline(...);
```

线程安全边界也就由此确定：**pass 只能改自己 op 子树内的东西**，不能碰兄弟子树。这条约束写在 `mlir/docs/PassManagement.md` 的 pass 并发小节里，是后面"陷阱"一节的来源之一。

### 3.4 文本 pipeline：注册表 + 递归下降解析

`-pass-pipeline` 这个 flag 名是硬编码的宏：

```cpp
// mlir/lib/Pass/PassRegistry.cpp:845
#define PASS_PIPELINE_ARG "pass-pipeline"
```

解析入口是 `parsePassPipeline`（`PassRegistry.cpp:766` 与 `:780` 两个重载），它会识别 `builtin.module(...)`、`func.func(...)` 这样的嵌套括号，把每个名字拿到 `PassInfo::lookup`（`PassRegistry.h:118`）里查，查到就 `clonePass()` 造一个新实例塞进对应层级的 `OpPassManager`。

注册靠全局构造：

```cpp
// mlir/include/mlir/Pass/PassRegistry.h:154-159
template <typename ConcretePass>
struct PassRegistration {
  PassRegistration(const PassAllocatorFunction &constructor) { registerPass(constructor); }
  PassRegistration() : PassRegistration([] { return std::make_unique<ConcretePass>(); }) {}
};
```

实际效果（本机实测）：

```bash
./build-dbg/bin/mlir-opt input.mlir \
  --pass-pipeline='builtin.module(func.func(cse,canonicalize))'
```

这条命令的含义是：在 `builtin.module` 层什么都不做，下钻到每个 `func.func`，先跑 `cse` 再跑 `canonicalize`。注意 `cse,canonicalize` 的顺序就是执行顺序，不是集合。

### 3.5 观测能力：IR printing 是 instrumentation，不是 pass

真实 flag 全部在 `mlir/lib/Pass/PassManagerOptions.cpp` 里注册（`PassManagerOptions.cpp:36-65`）：

| flag | 行为 |
|---|---|
| `-mlir-print-ir-before=<pass>` | 只在指定 pass 前打印 |
| `-mlir-print-ir-after=<pass>` | 只在指定 pass 后打印 |
| `-mlir-print-ir-before-all` | 每个 pass 前都打印 |
| `-mlir-print-ir-after-all` | 每个 pass 后都打印 |
| `-mlir-print-ir-after-change` | 只有 IR 真的变了才打印（`:47`） |
| `-mlir-print-ir-after-failure` | pass 失败时打印现场（`:52`） |
| `-mlir-print-ir-module-scope` | 打印整个 module 而不是当前 op（`:57`） |
| `-mlir-print-ir-tree-dir=<dir>` | 按 pipeline 树落盘成文件（`:62`） |

`-mlir-print-ir-after-change` 是最实用的一个：它让 diff 只出现在真正发生改写的地方，避免在几十个空转 pass 里翻输出。

还有一个容易被忽略的 flag：`-mlir-print-op-generic`，它不在 Pass 层，而在 AsmPrinter（`mlir/lib/IR/AsmPrinter.cpp:174`），作用是关掉自定义 assembly format，统一打印成 `"dialect.op"(...) : (...) -> (...)` 的通用形式。读 ODS 生成的 parser 时这个特别有用。

### 3.6 AnalysisManager：缓存键是 (op, 分析类型)

`mlir/include/mlir/Pass/AnalysisManager.h:292` 是 `AnalysisManager`，它是个薄壳，真正的存储在同文件的 `NestedAnalysisMap`（`:248` 起）里。

```cpp
// mlir/include/mlir/Pass/AnalysisManager.h:315-323
template <typename AnalysisT>
AnalysisT &getAnalysis() {
  return impl->analyses.getAnalysis<AnalysisT>(getPassInstrumentor(), *this);
}
template <typename AnalysisT, typename OpT>
AnalysisT &getAnalysis() { ... cast<OpT>(ir) ... }
```

三个设计点：

1. **缓存是 per-op 的树**。`AnalysisMap`（`:134`）里 `using ConceptMap = llvm::MapVector<TypeID, std::unique_ptr<AnalysisConcept>>;`，键是分析的 `TypeID`；每个 op 有一份自己的 `AnalysisMap`，子 op 的挂在 `childAnalyses`（`:265`）上。所以"同一个分析在 module 层和 func 层是两个实例"，不会互相污染。
2. **失效靠 `PreservedAnalyses` 白名单**。`PreservedAnalyses`（`:29`）只存一个 `SmallPtrSet<TypeID, 2>`，默认空集等于"全失效"；pass 想保住某个分析必须显式 `preserve<MyAnalysis>()`（`:48`）。
3. **分析可以实现 `isInvalidated` 做细粒度判断**。`:85-90` 用 `is_detected` 探测 `AnalysisT::isInvalidated(PreservedAnalyses&)`，有就调用，没有就走默认的"不在白名单就销毁"。

这一套和 LLVM New PM 的 `PreservedAnalyses` 同名同形，但**粒度单位从"固定 IR 单元（Module/Function/Loop）"变成了"任意 op"**，所以 MLIR 的分析必须自己声明它关心哪个 op。

### 3.7 与 LLVM New PM 的对比

| 维度 | LLVM New PM | MLIR PassManager |
|---|---|---|
| 调度单元的粒度 | 固定几种 IRUnit（Module/Function/Loop） | 任意 `Operation*`，锚点就是 op 名 |
| 嵌套表达 | `FunctionPassManager` 显式类型 + adaptor | `OpPassManager::nest<T>()`，运行期对象树 |
| 分析缓存键 | `(IRUnit, AnalysisT)` | `(Operation*, AnalysisT)`，键里带 op 名 |
| 失效协议 | `PreservedAnalyses` | `PreservedAnalyses`（几乎照搬） |
| 并行 | 有（按 Function 并行） | 有（`OpToOpPassAdaptor` 对同层 op 并行） |
| 文本 pipeline | `-passes='function(mem2reg)'` | `-pass-pipeline='builtin.module(func.func(cse))'` |
| 可组合性 | pipeline 由 C++ 代码拼 | 文本即可拼，且能注册成命名 pipeline |

差异的根因只有一句：**MLIR 没有"固定 IR 单元"这个概念**，只有 op。所以 LLVM 那种"为每种 IRUnit 定义一个 PassManager 子类"的做法在 MLIR 里会退化成"为每个 dialect 的每个 op 定义一个子类"，不可维护。

### 3.8 Rewrite 层：Pattern 家族

`mlir/include/mlir/IR/PatternMatch.h` 一共 1030 行，核心是四个类：

| 类 | 位置 | 用途 |
|---|---|---|
| `Pattern` | `PatternMatch.h:73` | 基类，持有 rootKind、benefit、generatedNames |
| `RewritePattern` | `PatternMatch.h:238` | 加 `matchAndRewrite(Operation*, PatternRewriter&)` |
| `OpRewritePattern<OpT>` | `PatternMatch.h:313` | 帮你 `cast<OpT>`，写起来不用手动 cast |
| `ConversionPattern` | `PatternMatch.h:602` | 多一个 `TypeConverter&` 参数，供 dialect conversion 用 |

`matchAndRewrite` 的契约写得很硬（`PatternMatch.h:246-248`）：

> Note: Implementations must modify the IR if and only if the function returns "success".

这就是"改写失败必须无副作用"的规则。违反它的 pattern 在 greedy driver 里会产生"IR 变了但 worklist 没更新"的幽灵状态。

`PatternBenefit`（`PatternMatch.h:34`）是优先级：数值越大越优先尝试。默认 1。它还有一个哨兵值 `ImpossibleToMatchSentinel = 65535`（`:35`），用 `PatternBenefit::impossibleToMatch()` 表达"这个 pattern 在这个 context 下永不匹配"——比返回 `failure()` 更早，连尝试都省掉。

### 3.9 PatternRewriter：为什么不能直接 `op->erase()`

`PatternRewriter`（`PatternMatch.h:799`）继承 `RewriterBase`（`:368`），后者继承 `OpBuilder`。它把"改 IR"的每个动作都包了一层通知：

```cpp
// mlir/include/mlir/IR/PatternMatch.h:518-552（节选）
virtual void replaceOp(Operation *op, ValueRange newValues);
virtual void replaceOp(Operation *op, Operation *newOp);
virtual void eraseOp(Operation *op);
Operation *eraseOpResults(Operation *op, const BitVector &eraseIndices);
```

直接 `op->erase()` 会同时破坏三样东西：

1. **listener 的通知链**。`RewriterBase::Listener`（`:370`）有 `notifyOperationErased`、`notifyOperationReplaced`、`notifyOperationInserted`。greedy driver 自己就是 listener，它靠这些回调维护 worklist；dialect conversion 也靠它维护"已替换 op 的映射表"。绕过 rewriter 等于让所有 listener 失明。
2. **worklist 的一致性**。driver 需要知道"这个 op 死了，它旁边的 op 可能变成新的匹配点"。没有通知，worklist 里留着悬空指针，或者漏掉该重新尝试的 op。
3. **IR 不变式**。`eraseOp` 会先检查 op 的结果是否还有 use，有 use 就直接报错；`replaceOp` 会先做 RAUW 再删。手写 `erase` 等于把这两个检查都跳过。

事务化的钩子也在这一层：

```cpp
// mlir/include/mlir/IR/PatternMatch.h:628-647（节选）
virtual void startOpModification(Operation *op) {}
virtual void finalizeOpModification(Operation *op);
virtual void cancelOpModification(Operation *op) {}
template <typename CallableT>
void modifyOpInPlace(Operation *root, CallableT &&callable) {
  startOpModification(root);
  callable();
  finalizeOpModification(root);
}
```

`modifyOpInPlace` 是"我要原地改这个 op 的属性/operand，请帮我把开始/结束通知配对"的语法糖。`ConversionPatternRewriter`（`PatternMatch.h:839`）重写了这些钩子，把每一次修改记进一个 undo log，失败时整体回滚——这是它和普通 `PatternRewriter` 最大的行为差异。

### 3.10 一个完整的手写 pattern

```cpp
// arith.addi(x, 0) -> x ；注册进 RewritePatternSet 后交给 greedy driver
struct AddZero : public OpRewritePattern<arith::AddIOp> {
  using OpRewritePattern::OpRewritePattern;          // 继承 (ctx, benefit) 构造
  LogicalResult matchAndRewrite(arith::AddIOp op,
                                PatternRewriter &rewriter) const override {
    if (!matchPattern(op.getRhs(), m_Zero())) return failure();
    rewriter.replaceOp(op, op.getLhs());             // 走 rewriter，不碰 erase
    return success();
  }
};

void runOnFunc(func::FuncOp f) {
  RewritePatternSet patterns(f.getContext());
  patterns.add<AddZero>(f.getContext());             // PatternMatch.h:858 的 add
  FrozenRewritePatternSet frozen(std::move(patterns));
  if (failed(applyPatternsGreedily(f, frozen)))
    llvm::errs() << "did not converge\n";
}
```

`applyPatternsGreedily` 有两个重载：接受 `Region&`（`GreedyPatternRewriteDriver.h:204`）和接受 `Operation*`（`:234`），都返回 `LogicalResult` 表示"是否收敛"。

### 3.11 greedy driver：worklist 与不动点

`mlir/lib/Transforms/Utils/GreedyPatternRewriteDriver.cpp` 的核心是一个 LIFO worklist：

- `Worklist` 类定义在 `:194`，注释写得很直白："A LIFO worklist of operations with efficient removal and set semantics"；还有 `RandomizedWorklist`（`:284`）用于需要打散顺序的场景。
- `processWorklist`（`:443`）的循环条件在 `:464`：`while (!worklist.empty() && (rewrites < maxNumRewrites || maxNumRewrites == kNoLimit))`。
- 外层迭代在 `RegionPatternRewriteDriver::simplify`（`:842`），每轮 `worklist.clear()` 后重新收集，并且检查 `++iteration > config.getMaxIterations()`。

流程图：

```mermaid
flowchart TB
  A["收集 region 内所有 op<br/>按 postorder 入 worklist"] --> B{"worklist 空?"}
  B -- 否 --> C["pop 一个 op"]
  C --> D["按 benefit 降序试 pattern"]
  D --> E{"有 pattern 匹配?"}
  E -- 是 --> F["rewriter 执行改写<br/>listener 把新 op/用户入 worklist"]
  F --> B
  E -- 否 --> G["尝试 fold（OperationFolder）"]
  G --> H{"fold 成功?"}
  H -- 是 --> F
  H -- 否 --> B
  B -- 是 --> I{"本轮有变化?"}
  I -- 是 --> J{"iteration < maxIterations?"}
  J -- 是 --> A
  J -- 否 --> K["返回 failure：未收敛"]
  I -- 否 --> L["返回 success：到不动点"]
```

`GreedyRewriteConfig`（`GreedyPatternRewriteDriver.h:43`）的几个旋钮：

| 字段 | 位置 | 默认 | 作用 |
|---|---|---|---|
| `maxIterations` | `:76`, `:169` | 10 | 防"每轮都有微小变化但永不收敛" |
| `maxNumRewrites` | `:84` | `kNoLimit`(-1) | 防单轮内无限改写 |
| `fold` | `:127` | true | 是否在改写间隙做常量折叠 |
| `useTopDownTraversal` | `:52` | false | 遍历方向 |
| `scope` | `:97` | null | 只允许改这个 region 内的 op |

关于常量折叠的耦合，这里有一处**必须纠正的常见说法**：MLIR 23.1.7 里**没有** `applyPatternsAndFoldGreedily` 这个函数（全树 `grep -rn applyPatternsAndFoldGreedily mlir/` 零命中）。折叠是默认行为，由 `config.isFoldingEnabled()` 控制，实现在 `simplify` 里创建 `OperationFolder folder(ctx, this);`（`:857`）。老版本（约 MLIR 20 之前）确实有独立的 `applyPatternsAndFoldGreedily`，现在合并进了 `applyPatternsGreedily`。

### 3.12 Canonicalizer：fold 与 pattern 的分工

`mlir/lib/Transforms/Canonicalizer.cpp:30` 定义 `struct Canonicalizer : public impl::CanonicalizerPassBase<Canonicalizer>`，`runOnOperation` 只有 8 行：

```cpp
// mlir/lib/Transforms/Canonicalizer.cpp:86-93
void runOnOperation() override {
  LogicalResult converged = applyPatternsGreedily(getOperation(), *patterns, config);
  // Canonicalization is best-effort. Non-convergence is not a pass failure.
  if (testConvergence && failed(converged))
    signalPassFailure();
}
```

注意这条注释：**不收敛默认不算失败**。这是一个非常务实的妥协——生产编译不该因为某个第三方 dialect 的 canonicalize 模式写得不终止就整体挂掉；只有打开 `test-convergence` 做测试时才升级为失败。

pattern 的来源是 `initialize` 里三处收集（`:77-84`）：dialect 的 `getCanonicalizationPatterns`、op 的 `getCanonicalizationPatterns`，再加上 greedy driver 内建的 fold。

`mlir/docs/Canonicalization.md` 用一整节讲"什么时候用 `fold`、什么时候用 pattern"（该文件 `:298` 的小节标题就是 `When to use the fold method vs RewriterPatterns for canonicalizations`）。一句话总结两者的分工：

- `Op::fold`（C++ 成员函数，返回 `OpFoldResult`）用于**局部、无新 op、纯函数式**的化简，比如 `addi x, 0 -> x`、常量折叠。它没有 `PatternRewriter`，不能创建 op（只能返回已有 Value 或 Attribute）。
- `OpRewritePattern` 用于**需要新建 op、需要多步改写、需要看多个 op** 的场景，比如 `transpose(transpose(x)) -> x` 之外的形状传播。

为什么规定"规范形式必须终止"？因为 canonicalizer 被约定为**幂等**的：跑两遍和跑一遍结果一样。一旦某个 pattern 把 IR 在两种等价形式之间来回换，整个 pipeline 里所有依赖"canonicalize 之后形状稳定"的下游 pass 都会失效，而且表现为随机超时/随机 IR，极难排查。

## 4. 一次真实执行路径

以本机 build 为例，完整调用链：

```text
mlir-opt
 └─ MlirOptMain                     mlir/lib/Tools/mlir-opt/MlirOptMain.cpp
     └─ PassPipelineCLParser        mlir/lib/Pass/PassRegistry.cpp:945
         └─ parsePassPipeline       mlir/lib/Pass/PassRegistry.cpp:766
             └─ PassManager::run    mlir/include/mlir/Pass/PassManager.h:254
                 └─ runPasses       mlir/lib/Pass/Pass.cpp:1126
                     └─ OpToOpPassAdaptor::run            Pass.cpp:546
                         └─ runPipeline                   Pass.cpp:660
                             └─ runOnOperation(bool)      Pass.cpp:847
                                 └─ runOnOperationImpl     Pass.cpp:855   （单线程）
                                 └─ runOnOperationAsyncImpl Pass.cpp:913  （多 op 并行）
                                     └─ Pass::runOnOperation()  ← 你的代码
```

实测命令与输出（`/tmp/chain.mlir` 是一个 `linalg.matmul` 的 func）：

```bash
./build-dbg/bin/mlir-opt /tmp/chain.mlir \
  --pass-pipeline='builtin.module(func.func(canonicalize))' \
  -mlir-print-ir-after-all
```

输出头部：

```text
// -----// IR Dump After CanonicalizerPass: canonicalize{cse-between-iterations=false    max-iterations=10 max-num-rewrites=-1 region-simplify=normal test-convergence=false top-down=true} //----- //
func.func @matmul(...) -> tensor<4x16xf32> {
  %0 = linalg.matmul ins(...) outs(...) -> tensor<4x16xf32>
  return %0 : tensor<4x16xf32>
}
```

这行 dump 头把 `GreedyRewriteConfig` 的当前值全打出来了——`max-iterations=10` 正好对应 `GreedyPatternRewriteDriver.h:169` 的默认值。这也是验证"我改的 option 到底生效没有"最快的办法。

## 5. 为什么这样设计

### 5.1 候选方案 A：不做嵌套，一个 pass 自己 walk

**被否决的做法**：只提供 `ModulePass`，让每个 pass 自己在 `runOnOperation` 里 `module.walk(...)` 找目标 op。

代价：
- 无法并行。一个 module 级 pass 独占整个 module，多核机器上只有一条线程干活。
- 无法复用。`canonicalize` 想跑在 func 上，`cse` 想跑在 region 上，各自 walk 一遍，遍历成本重复。
- 无法表达"顺序依赖"。`func.func(a,b)` 与 `builtin.module(x)` 的交错顺序在文本 pipeline 里根本写不出来。

MLIR 选了"锚点 + adaptor"：锚点让调度器知道该在哪些 op 上跑，adaptor 让"下钻"本身变成一个可调度的 pass，于是并行、复用、顺序三件事同时成立。代价是多了一层对象（`OpToOpPassAdaptor`）和一套"pass 不能碰兄弟子树"的并发约束。

### 5.2 候选方案 B：单趟应用 pattern，不迭代

**被否决的做法**：遍历一遍 IR，每个 op 试一次 pattern，改完就往前走，不回头。

代价：改写是**连锁**的。`A -> B` 之后，B 的父 op 可能才变成可匹配的形态（例如把 `tensor.cast` 折叠掉之后，外层的 `linalg.generic` 才满足"所有 operand 同类型"的 pattern 条件）。单趟只能抓到"改写前就已经匹配"的机会，实测中一个典型 lowering pipeline 会漏掉大半优化。

MLIR 用 worklist + 不动点：改写发生时把"受影响的 op"（新 op、被替换 op 的用户、父 op）重新入队。代价是必须给终止性兜底，于是有了 `maxIterations=10` 和 `maxNumRewrites`。`maxIterations` 默认只有 10，这不是"够用"，而是"超过 10 轮基本可以断定有 pattern 在震荡"。

### 5.3 候选方案 C：pattern 直接操作 `Operation*`

**被否决的做法**：`RewritePattern::matchAndRewrite` 允许自由调用 `op->erase()`、`op->replaceAllUsesWith()`、`builder.create()`。

代价（按严重性排序）：
- **worklist 悬空**。driver 的 worklist 存裸指针，op 被 erase 后指针失效，下一次 pop 就是 use-after-free。
- **无法回滚**。dialect conversion 要求"要么全成功要么全回滚"，没有统一的修改记录点就不可能实现 undo。
- **无法观测**。`-mlir-print-ir-after-change`、pass timing、debug 计数器都挂在 listener 上；绕过 rewriter 的修改在这些工具眼里不存在。

所以 `PatternRewriter` 把 API 收窄成"声明式"的几个动作：`replaceOp` / `eraseOp` / `create` / `modifyOpInPlace`。收窄的代价是表达力：想做一个"删一半结果、保留另一半"的操作，必须用 `eraseOpResults`（`PatternMatch.h:552`）这种专门 API，而不能自己拼。

### 5.4 候选方案 D：用虚基类做 pass 的类型化

**被否决的做法**：`class FuncPass : public Pass { virtual FuncOp getOperation() = 0; }`，每个 op 类型一个基类。

代价：op 是开放集合（46 个内置 dialect，每个都能定义新 op），基类数量会随 dialect 数量爆炸；而且第三方 dialect 无法往 MLIR 核心加基类。MLIR 用模板 `OperationPass<OpT>` + 运行期 `opName` 字符串解决了这个问题：类型安全在编译期（`cast<OpT>`），调度合法性在运行期（`canScheduleOn`）。代价是每个 pass 实例多存一个 `optional<StringRef>`。

## 6. 可迁移到你自己项目的结论

1. **调度与执行分离**。Pass 只关心"给我一个 op，我改它"；谁遍历、谁并行、谁缓存，全部交给 manager。你自己写构建系统、写 lint 框架、写 AST 变换时都可以照抄这个分层。
2. **用字符串锚点代替类型继承**。当"作用对象"是开放集合时，运行期标识 + 编译期 cast 比继承体系更耐用。
3. **所有修改走一个收窄的 API**。只要有一个入口统一记录"谁改了什么"，你就能免费得到 undo、diff、日志、并发检测。
4. **迭代到不动点，但一定要有上限**。上限不是"以防万一"，而是"震荡检测器"。
5. **让不收敛可观测但不致命**。默认 best-effort，测试模式上升级为失败——这个开关设计值得直接抄。

## 源码锚点

| 文件:行号 | 看什么 |
|---|---|
| **Pass 类型与注册** | |
| `mlir/include/mlir/Pass/Pass.h:52` | `Pass` 基类，只有 5 个虚函数 |
| `mlir/include/mlir/Pass/Pass.h:226` | `signalPassFailure` 的 PointerIntPair 技巧 |
| `mlir/include/mlir/Pass/Pass.h:367` | `OperationPass<OpT>` 如何把 op 名编码进身份 |
| `mlir/include/mlir/Pass/Pass.h:470` | `PassWrapper` CRTP 只补 getName/clonePass |
| **调度与并行** | |
| `mlir/include/mlir/Pass/PassManager.h:46` | `OpPassManager` 的 nest/addPass |
| `mlir/include/mlir/Pass/PassManager.h:137` | `getAnyOpAnchorName()` 返回 `"any"` |
| `mlir/lib/Pass/Pass.cpp:913` | 同层 op 并行执行的真实实现 |
| `mlir/lib/Pass/PassRegistry.cpp:845` | `PASS_PIPELINE_ARG` 宏 |
| **分析与观测** | |
| `mlir/lib/Pass/PassManagerOptions.cpp:36` | 全部 `-mlir-print-ir-*` flag 的注册点 |
| `mlir/include/mlir/Pass/AnalysisManager.h:134` | `AnalysisMap`：per-op 分析缓存 |
| `mlir/include/mlir/Pass/AnalysisManager.h:29` | `PreservedAnalyses` 白名单 |
| **Pattern 与 rewrite** | |
| `mlir/include/mlir/IR/PatternMatch.h:34` | `PatternBenefit` 与 65535 哨兵 |
| `mlir/include/mlir/IR/PatternMatch.h:238` | `RewritePattern::matchAndRewrite` 契约 |
| `mlir/include/mlir/IR/PatternMatch.h:518` | `replaceOp` / `eraseOp` 安全 API |
| `mlir/include/mlir/IR/PatternMatch.h:628` | `startOpModification` 事务化钩子 |
| **greedy driver 与 canonicalize** | |
| `mlir/lib/Transforms/Utils/GreedyPatternRewriteDriver.cpp:464` | worklist 主循环与 rewrite 上限 |
| `mlir/lib/Transforms/Utils/GreedyPatternRewriteDriver.cpp:842` | 外层迭代与 `maxIterations` 检查 |
| `mlir/lib/Transforms/Utils/GreedyPatternRewriteDriver.cpp:857` | `OperationFolder` 与 fold 的耦合点 |
| `mlir/include/mlir/Transforms/GreedyPatternRewriteDriver.h:169` | `maxIterations = 10` 默认值 |
| `mlir/lib/Transforms/Canonicalizer.cpp:86` | `runOnOperation` 只有 8 行，best-effort |
| `mlir/include/mlir/Transforms/Passes.td:19` | `canonicalize` 的 pass 声明与 options |
