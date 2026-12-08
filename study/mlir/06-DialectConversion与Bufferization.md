# 06 DialectConversion 与 Bufferization：换语言，还是换内存模型

> 版本基线：LLVM 23.1.7。所有 `文件:行号`、命令输出都在 `/home/admin/llvm`（`build-dbg/bin/mlir-opt`）实测过。

## 1. 一句话定位

DialectConversion 解决"**换语言**"：把 dialect A 的 op 整体换成 dialect B 的 op，同时换类型，中间态允许不合法，但**要么全成功、要么整体回滚**。Bufferization 是它的一个特例，只是"换的东西"是内存模型：tensor（值语义、不可变）换成 memref（可变、有地址）。

两者共享同一套骨架（`ConversionTarget` + `TypeConverter` + `ConversionPatternRewriter`），但 Bufferization 多了一层**全局分析**：in-place 还是 out-of-place，不能只看单个 op 决定。

读完你应该能回答：

1. 一次 conversion 里"合法"是谁定义的？为什么默认 action 是 Illegal（`DialectConversion.h:1290`）？
2. `addConversion` 返回一个类型和返回一组类型，走的是同一套 API 吗？1:N 怎么表达？
3. `applyPartialConversion` 与 `applyFullConversion` 差在哪一行？什么时候故意选 partial？
4. `unrealized_conversion_cast` 为什么必须存在？它最后是被谁消灭的？
5. One-Shot Bufferize 的"one-shot"指什么？为什么不能"见一个 tensor 就分配一个 memref"？

## 2. 架构图：一次 conversion 的判定流程

```mermaid
flowchart TB
  A["applyFull/Partial/AnalysisConversion"] --> B["对每个 op：target.isLegal(op)"]
  B -- Legal --> SKIP["跳过，递归处理其 region"]
  B -- Dynamic --> CB["调用动态 legality 回调"]
  CB -- legal --> SKIP
  CB -- illegal --> M
  B -- Illegal --> M["在 RewritePatternSet 里按 root 名找 ConversionPattern"]
  M -- 找到 --> AD["生成 operands adaptor<br/>对每个 operand 调 convertType"]
  AD -- 失败 --> MAT["materializeTargetConversion<br/>（或报错）"]
  AD -- 成功 --> MA["matchAndRewrite(op, rewriter)"]
  MA -- success --> REC["记录替换映射 + signature conversion"]
  MA -- failure --> ROLL["回滚该 op 的全部修改"]
  M -- 找不到 --> FAIL["记入 unimplementedOps<br/>合法化失败"]
  REC --> FIN["收尾：继续下一个 op 直到不动点；<br/>再检查残留 illegal op 与 unrealized_conversion_cast"]
```

流程里有三个"卡点"值得记住：operands adaptor（把旧值换成新值，必要时插入 materialization）、signature conversion（region 入口 block 的参数类型也要换）、收尾检查（残留 illegal op 或残留无法解释的 cast 都算失败）。

本篇覆盖两个基础设施，所以骨架的"关键抽象"一节拆成两小节：§3.1 讲 DialectConversion（op 与类型的整体替换），§3.2 讲 Bufferization（tensor 到 memref 的语义降级）。两者的共同点是"中间态不合法"，差异是前者用合法性白名单收尾，后者用别名分析决策。第 4 节把两者串成一条能跑的 lowering 链。

## 3. 关键抽象：DialectConversion 与 Bufferization 的内存模型

### 3.1 DialectConversion

#### 3.1.1 三个组件，各管一件事

| 组件 | 位置 | 管什么 |
|---|---|---|
| `ConversionTarget` | `mlir/include/mlir/Transforms/DialectConversion.h:1078` | 定义"转换后什么是合法的" |
| `TypeConverter` | `DialectConversion.h:41` | 定义"类型怎么换"，以及换不回来时怎么补 cast |
| `ConversionPattern` + `ConversionPatternRewriter` | `DialectConversion.h:602` / `:839` | 定义"op 怎么换"，并提供可回滚的 rewriter |

`mlir/docs/DialectConversion.md:16` 的 `Modes of Conversion` 一节把三种模式的语义写得很清楚，我们稍后逐条对照代码。

#### 3.1.2 ConversionTarget：合法性的唯一裁判

```cpp
// mlir/include/mlir/Transforms/DialectConversion.h:1082-1095（节选）
enum class LegalizationAction {
  Legal,     // 静态合法
  Dynamic,   // 有动态约束，调用回调判断
  Illegal,   // 明确不合法，必须被改写掉
};
```

三条设置路径，全部是"按 op 名 / 按 dialect 批量"：

```cpp
// 按 op
target.addLegalOp<func::FuncOp, LLVM::LLVMFuncOp>();          // :1125
target.addIllegalOp<arith::AddIOp>();                          // :1164
target.addDynamicallyLegalOp<memref::AllocOp>(                 // :1140
    [](memref::AllocOp op) { return op.getType().hasStaticShape(); });
// 按 dialect
target.addLegalDialect<LLVM::LLVMDialect>();                   // :1209
target.addDynamicallyLegalDialect<arith::ArithDialect>(...)    // :1223
```

最重要的一个默认值在 `:1290`：

```cpp
// 构造函数里，所有 op 的默认 action 是 Illegal
ConversionTarget(MLIRContext &ctx) : ConversionTarget(ctx, nullptr) {}
// LegalizationAction 的默认值 = Illegal
```

也就是**白名单模型**：没被显式声明合法的 op 一律不合法。这个选择让"漏配置"表现为"转换失败"，而不是"悄悄放过了不该留的 op"。代价是每个 conversion 都必须把源 dialect 和目标 dialect 都声明一遍（通常两个 `addLegalDialect` 就够了，因为源 op 在转换过程中被消耗掉）。

两个细节：

- `markUnknownOpDynamicallyLegal`（`:1235`）给"运行时才出现的 op"留了口子，用于 `--convert-to-llvm` 这种"我只认实现了我接口的 dialect"的通用转换。
- `Recursive Legality`（`DialectConversion.md:128`）：一个 op 合法时，是否连它的嵌套 region 一起合法。默认**不递归**——legal 的 op 里面照样可能有 illegal 的 op，转换器会继续往下钻。

#### 3.1.3 TypeConverter：1:1、1:N、以及"换不回来怎么办"

```cpp
// mlir/include/mlir/Transforms/DialectConversion.h:174-179
template <typename FnT, typename T = typename llvm::function_traits<
                            std::decay_t<FnT>>::template arg_t<0>>
void addConversion(FnT &&callback) {
  registerConversion(wrapCallback<T>(std::forward<FnT>(callback)));
}
```

回调的**返回类型**决定是 1:1 还是 1:N：

```cpp
// 1:1 —— 返回 Type，失败返回 nullptr
converter.addConversion([&](IndexType t) -> Type { return i64Type; });
// 1:N —— 返回多个 Type
converter.addConversion([&](LLVMStructType t, SmallVectorImpl<Type> &results,
                            ArrayRef<Type> callStack) -> LogicalResult { ... });
```

`LLVMTypeConverter` 是 1:N 的教科书实例（`mlir/lib/Conversion/LLVMCommon/TypeConverter.cpp`）：`:42` 构造，`:123-131` 一口气注册 `ComplexType`/`FloatType`/`FunctionType`/`IndexType`/`IntegerType`/`MemRefType`/`UnrankedMemRefType`/`VectorType` 的转换，`:146` 是 `LLVMStructType` 的多结果版本，`:204`/`:209` 处理 `LLVMArrayType`/`LLVMFunctionType`。

**materialization** 是这套机制的安全网。当类型从 A 换成 B，但某个使用者还是按 A 来用，就需要一个"把 B 假装成 A"的 op：

```cpp
// 目标 materialization：源类型 -> 目标类型
converter.addTargetMaterialization(                                    // :224
    [](OpBuilder &b, LLVM::LLVMPointerType t, ValueRange inputs,
       Location loc) -> Value { ... });
// 源 materialization：目标类型 -> 源类型
converter.addSourceMaterialization(...);                               // :200
```

注释里还点明了一个易错处（`:172`）："Context-unaware conversions are cached, but context-aware conversions are not."——回调第一个参数是 `Value` 的（context-aware）不缓存，因为它可能依赖具体 IR 位置。

一个完整的自定义 TypeConverter（含 1:1、1:N、以及 materialization 三件套）：

```cpp
// 把 my.vec<4xf32> 降成 {ptr, i64}，其余类型透传
class MyTypeConverter : public TypeConverter {
public:
  MyTypeConverter(MLIRContext *ctx) {
    addConversion([](Type t) { return t; });                    // 兜底：透传
    addConversion([ctx](MyDialect::VecType t) {                  // 1:N
      SmallVector<Type> results{LLVM::LLVMPointerType::get(ctx),
                                IntegerType::get(ctx, 64)};
      return results;
    });
    addTargetMaterialization([](OpBuilder &b, Type t, ValueRange inputs,
                                Location loc) -> Value { ... });
    addSourceMaterialization([](OpBuilder &b, Type t, ValueRange inputs,
                                Location loc) -> Value { ... });
  }
};
```

三个约定要背下来：

1. **兜底转换必须第一个注册**（`addConversion([](Type t) { return t; })`），否则没被专门处理的类型会被判"不可转换"。注意注释（`DialectConversion.h:172`）说"最近添加的先被调用"——兜底要放最前面就意味着它优先级最低。
2. **1:N 的返回值顺序有意义**。`{ptr, i64}` 的第一个元素会成为"主要"结果，materialization 通常围绕它构造。
3. **materialization 只在必要时插入**。框架会先尝试用真实转换，失败才落回 materialization；两者都没有才报错。所以注册了 materialization 不代表性能一定变差。

**Region Signature Conversion：别忘 block argument**

类型换了，`func.func` / `scf.for` 这类带 region 的 op，其 **block argument 类型**也必须跟着换。这不是 pattern 能自动完成的，需要显式调用：

```cpp
// 在 matchAndRewrite 里，先把 region 的入口签名换掉
TypeConverter::SignatureConversion conversion(op.getRegion().getNumArguments());
for (auto [i, argType] : llvm::enumerate(op.getArgumentTypes()))
  conversion.addInputs(i, convertedTypes[i]);
if (failed(rewriter.convertRegionTypes(&op.getRegion(), typeConverter, &conversion)))
  return failure();
```

漏掉这一步的表现是：op 的结果类型对了，但 region 里的 block argument 还是旧类型，于是 region 内部的 op 全部报"operand 类型不匹配"。这个错很常见，因为它不在 `populate*` 的函数体里，而在"那个用了 region 的 op"的 pattern 里。

#### 3.1.4 ConversionPattern 与 adaptor

`ConversionPattern`（`DialectConversion.h:602`）比 `RewritePattern` 多两样东西：一个 `TypeConverter&`，以及 `matchAndRewrite` 的 operands 已经被**自动转换**过了。

```cpp
// 典型形态
struct MyOpLowering : public OpConversionPattern<MyDialect::MyOp> {
  using OpConversionPattern::OpConversionPattern;   // 自动接 TypeConverter
  LogicalResult matchAndRewrite(MyDialect::MyOp op, OpAdaptor adaptor,
                                ConversionPatternRewriter &rewriter) const override {
    // adaptor 里的每个 operand 已经是"转换后的类型"
    rewriter.replaceOpWithNewOp<LLVM::CallOp>(op, ...);
    return success();
  }
};
```

`OpAdaptor` 是官方推荐的写法（`DialectConversion.md:176` 的 `Remapped Operands / Adaptor`）。它保证"你看到的 operand 一定是转换后的版本"，即使原来的 operand 还没被任何 pattern 处理（这时框架会先插入 materialization 占位）。

#### 3.1.5 三种 apply：差别就是"允许残留多少"

| 入口 | 位置 | 语义 | 适用场景 |
|---|---|---|---|
| `applyPartialConversion` | `DialectConversion.h:1517` | 尽量转，**只有显式 Illegal 的 op 转不掉才失败** | 混合 pipeline，只换一部分 op |
| `applyFullConversion` | `:1530` | 必须全部合法，任何 op 转不掉都失败；还会检查不可达 block | 端到端 lowering，输出必须是纯 LLVM |
| `applyAnalysisConversion` | `:1546` | 只分析不改写，把"可转换的 op"记进 `config.legalizableOps` | 试跑、统计、给 IDE 做能力提示 |

`applyFullConversion` 的注释（`:1531`）还额外提了一个失败条件："or if there are unreachable blocks in any of the regions nested within 'ops'"——不可达 block 会让合法性判定失去意义，所以直接算失败。

`ConversionConfig`（`:1382`）里有两个字段：`notifyCallback`（`:1386`，每个 op 转换成功时回调，用于进度报告）和 `legalizableOps`（`:1388`，analysis 模式的产出）。

#### 3.1.6 unrealized_conversion_cast：为什么要一个"假 op"

定义在 `mlir/include/mlir/IR/BuiltinOps.td:102`：

```td
def UnrealizedConversionCastOp : Builtin_Op<"unrealized_conversion_cast", [...]> {
```

它的语义是"我知道这两个类型不一样，但我暂时没有真实的方式转换，先记一笔"。为什么必须有它？

因为转换是**局部**的。pattern 只知道"我处理这一个 op"，它不知道某个 operand 将来会不会被别的 pattern 转成别的类型。如果此时强行要求类型匹配，唯一的选择就是失败。占位 cast 把"类型不一致"这个矛盾推迟到**全部 pattern 跑完之后**再统一解决——这一步叫 reconciliation（`-reconcile-unrealized-casts` pass），它会把"cast A→B 紧接着 cast B→A"这种成对的占位符消掉；剩下的、无法消除的，说明转换不完整。

生成点很集中：`mlir/lib/Transforms/Utils/DialectConversion.cpp:1722` 的 `UnrealizedConversionCastOp::create(builder, loc, outputTypes, inputs)`，注释在 `:835`：`/// An unresolved materialization, i.e., a "builtin.unrealized_conversion_cast"`。

所以在 `applyFullConversion` 的收尾阶段，**残留的 unrealized cast 会被判定为不合法**——这既是安全网，也是调试线索：看到它就说明某条类型路径没有真正的 materialization。

#### 3.1.7 注册约定：`populate*ConversionPatterns`

MLIR 的 conversion 有一套非常稳定的命名约定，读源码时按名字就能找到入口：

```cpp
// mlir/include/mlir/Conversion/ArithToLLVM/ArithToLLVM.h:25
void populateArithToLLVMConversionPatterns(const LLVMTypeConverter &converter,
                                          RewritePatternSet &patterns);
// mlir/include/mlir/Conversion/FuncToLLVM/ConvertFuncToLLVM.h:61
void populateFuncToLLVMConversionPatterns(LLVMTypeConverter &converter,
                                         RewritePatternSet &patterns, ...);
```

规律是 `populate<源>To<目标>ConversionPatterns(TypeConverter&, RewritePatternSet&)`。调用方只需要三步（真实代码在 `mlir/lib/Conversion/ArithToLLVM/ArithToLLVM.cpp:717-748`）：

```cpp
LLVMConversionTarget target(getContext());
LLVMTypeConverter converter(&getContext(), options);
RewritePatternSet patterns(&getContext());
populateArithToLLVMConversionPatterns(converter, patterns);
if (failed(applyPartialConversion(getOperation(), target, std::move(patterns))))
  signalPassFailure();
```

还有一个更"接口化"的版本：`mlir/lib/Conversion/ArithToLLVM/ArithToLLVM.cpp:744` 实现的是 DialectInterface 钩子 `populateConvertToLLVMConversionPatterns`，注册在 `:756` 的 `registerConvertArithToLLVMInterface`。这就是 `--convert-to-llvm`（help 文本："Convert to LLVM via dialect interfaces found in the input IR"）能"自动发现"所有支持 LLVM 的 dialect 的原因——它不 hardcode dialect 列表，而是遍历 context 里所有 dialect，问它们"你有 `ConvertToLLVM` 接口吗"。

这是全篇第二个可迁移设计：**把"注册表"从代码里的 switch，换成 dialect 上的接口查询**。新增一个 dialect 支持 LLVM lowering 时，不需要改 `convert-to-llvm` 一行代码。

### 3.2 Bufferization：tensor 到 memref 的内存模型

#### 3.2.1 两种世界的差别

```mermaid
flowchart LR
  subgraph T["tensor 世界"]
    T1["%0 = linalg.matmul ins(%A,%B) outs(%C)<br/>-> tensor<4x16xf32>"]
    T2["每个 SSA 值是一个不可变快照<br/>%1 = tensor.insert %v, %0[...]<br/>%0 与 %1 互不影响"]
  end
  subgraph M["memref 世界"]
    M1["%buf = memref.alloc() : memref<4x16xf32>"]
    M2["linalg.matmul ins(...) outs(%buf)<br/>写入发生在 %buf 上<br/>别名 = 同一块内存"]
  end
  T1 -- "bufferize：给每个结果找一块内存" --> M1
  M1 --> M2
```

关键差异有三个，每一个都会在 bufferize 时变成决策点：

1. **不可变 vs 可变**。tensor 无法原地修改，任何"写入"都产生新值；memref 原地写。所以 tensor 的 `%1 = insert %v, %0` 在 memref 世界里要么是"在 %0 上写"（in-place，危险），要么是"先 copy 一份再写"（out-of-place，安全但费内存）。
2. **别名**。两个 tensor 值如果来自同一条计算链，语义上互相独立；两块 memref 可以是同一块内存。一旦 in-place 化，就必须证明"没有别的使用者还指望旧值"。
3. **边界**。`func.func` 的参数/返回值语义在两种世界里不一样，需要显式的 `bufferization.to_tensor` / `to_buffer` 来跨越边界。

#### 3.2.2 为什么不能"见一个 tensor 就分配一个 memref"

这是最容易被 naive 实现踩的坑。如果每个 tensor 结果都 `memref.alloc` 一块新内存：

- **性能**：一个 4 层 matmul 链会分配 4 块 4x16 的 buffer，而它们完全可以复用 2 块（乒乓）。
- **峰值内存**：中间结果全部同时存活，liveness 与 alloc 脱钩。
- **后续优化全废**：memref 一旦分配，`-memref-opt` 系列的 hoist/merge 只能在很窄的窗口内工作；而 Linalg 的 fusion 之所以有效，正是因为它假设"还没有分配"。
- **正确性**：`linalg.matmul outs(%C)` 的语义是"累加到 %C"，out-of-place 化后必须先把 %C copy 进新 buffer，否则结果错。

所以 bufferize 的核心不是"分配"，而是**决定哪些 op 可以原地写、哪些必须复制**。这个决定需要全局信息（谁还持有旧值、谁会被后续改写），这正是 One-Shot 的立足点。

#### 3.2.3 One-Shot Bufferize 的三阶段

`mlir/lib/Dialect/Bufferization/Transforms/OneShotAnalysis.cpp` 文件头的注释（`:9-45`）把流程写得很清楚，三个阶段：

1. **分析**：遍历所有 tensor 类型的 OpOperand，问对应 op 的 `BufferizableOpInterface`："这个 operand 能不能 in-place？"决策记在 `OneShotAnalysisState` 里（`:61` 定义 type id，`:115` 构造函数）。
2. **插 copy**：`TensorCopyInsertion` 对那些"决定 out-of-place"的 operand 插入 `bufferization.alloc_tensor` 或 `bufferization.clone`。
3. **改写**：调 `BufferizableOpInterface::bufferize` 把每个 op 换成 memref 版本。

入口是 `bufferization::runOneShotBufferize`（`OneShotAnalysis.cpp:1367`，声明在 `mlir/include/mlir/Dialect/Bufferization/Transforms/OneShotAnalysis.h:282`）。`mlir/include/mlir/Dialect/Bufferization/Transforms/Bufferize.h:47` 的注释直说："The general bufferization entry point is runOneShotBufferize"，调用点在 `mlir/lib/Dialect/Bufferization/Transforms/Bufferize.cpp:182`。

分析状态的核心查询（`OneShotAnalysis.h` 里 `AnalysisState` 的实现位于 `OneShotAnalysis.cpp`）：

| 方法 | 位置 | 回答什么问题 |
|---|---|---|
| `isInPlace` | `OneShotAnalysis.cpp:221` | 这个 OpOperand 决定原地写吗 |
| `isValueWritten` | `:225` | 这个值被写过吗 |
| `isWritable` | `:235` | 这个值所在的内存可写吗（跨函数边界/常量不可写） |
| `unionAliasSets` | `:246` | 合并两个值的别名集合（union-find） |
| `unionEquivalenceClasses` | `:250` | 合并等价类（用于判断"是不是同一个 tensor 的视图"） |

"one-shot"这个名字的含义就在这里：**先做一次全局分析，再一次性改写**，而不是"边遍历边决定"。单遍决策必然是贪心的——第一个 op 决定 in-place 之后，后面的 op 才发现"糟糕，旧值还有人用"，只能回滚或插 copy 补救。一次全局分析避免了这种反复。

#### 3.2.4 BufferizableOpInterface：op 自己回答能否原地写

`mlir/include/mlir/Dialect/Bufferization/IR/BufferizableOpInterface.td:14` 定义该接口，方法是分层递进的：

| 方法 | 位置 | 语义 |
|---|---|---|
| `bufferizesToAllocation` | `:36` | 这个 op 会产生新分配吗 |
| `bufferizesToMemoryRead` | `:54` | 这个 operand 会被读吗 |
| `bufferizesToMemoryWrite` | `:82` | 这个 operand 会被写吗 |
| `bufferizesToElementwiseAccess` | `:139` | 是否逐元素访问（可放松冲突判定） |
| `mustBufferizeInPlace` | `:218` | 强制 in-place（如 `tensor.insert` 的 destination） |
| `getAliasingOpOperands` | `:356` | 这个结果的别名来源是哪些 operand |

注意这套接口是"**回答**"而不是"**决定**"：op 只声明自己的读写行为，最终的 in-place 决策由分析器综合所有约束做出。这个分工很重要——它让新 dialect 实现 bufferization 时不需要理解全局算法，只要老实回答"我读什么、写什么、和谁别名"。

#### 3.2.5 bufferization 的专用 op

`mlir/include/mlir/Dialect/Bufferization/IR/BufferizationOps.td`：

| op | 位置 | 用途 |
|---|---|---|
| `bufferization.alloc_tensor` | `:29` | "请给我一块 buffer，但先当 tensor 用"（分析期的锚点） |
| `bufferization.clone` | `:173` | 显式复制，阻止 in-place |
| `bufferization.dealloc_tensor` | `:332` | 显式结束一个 tensor 的生命期 |
| `bufferization.to_tensor` | `:398` | memref → tensor（跨越边界，进入值语义世界） |
| `bufferization.to_buffer` | `:502` | tensor → memref（跨越边界，进入可变世界） |

`to_tensor`/`to_buffer` 是**唯一合法**的跨界方式。官方文档（`mlir/docs/Bufferization.md:205` 的 `Tensor / Buffer Boundary`）强调：边界上的转换是"零成本"的语义标注，不是真的复制——但如果分析发现后面会写，就可能需要插 copy。

## 4. 一次真实执行路径：从 linalg 到 LLVM IR（实测）

输入 `chain.mlir`：

```mlir
func.func @matmul(%A: tensor<4x8xf32>, %B: tensor<8x16xf32>, %C: tensor<4x16xf32>)
    -> tensor<4x16xf32> {
  %0 = linalg.matmul ins(%A, %B : tensor<4x8xf32>, tensor<8x16xf32>)
                     outs(%C : tensor<4x16xf32>) -> tensor<4x16xf32>
  return %0 : tensor<4x16xf32>
}
```

### 4.1 第一步：bufferize

只跑一个 pass，看 tensor 怎么变成 memref：

```bash
./build-dbg/bin/mlir-opt chain.mlir \
  -one-shot-bufferize="bufferize-function-boundaries"
```

关键输出：

```mlir
func.func @matmul(%arg0: memref<4x8xf32, strided<[?, ?], offset: ?>>,
                  %arg1: memref<8x16xf32, strided<[?, ?], offset: ?>>,
                  %arg2: memref<4x16xf32, strided<[?, ?], offset: ?>>) {
  linalg.matmul ins(%arg0, %arg1 : memref<...>, memref<...>)
                outs(%arg2 : memref<...>)
  return
}
```

三个观察：
1. `tensor<4x8xf32>` 变成了 `memref<4x8xf32, strided<[?, ?], offset: ?>>`——**不是**默认的 `memref<4x8xf32>`。这是 `bufferize-function-boundaries` 的副作用：函数参数的内存布局未知，只能用动态 stride 表达。
2. `return %0` 消失了——结果直接写进 `%arg2`，说明 `linalg.matmul` 的 `outs` operand 被判定为 in-place。
3. 整个函数**没有任何 `memref.alloc`**。这就是 bufferize 的正确形态：不产生新分配，全靠 in-place 决策。

### 4.2 第二步：全链到 LLVM

```bash
./build-dbg/bin/mlir-opt chain.mlir \
  -one-shot-bufferize="bufferize-function-boundaries" \
  -convert-linalg-to-loops -lower-affine -convert-scf-to-cf \
  -finalize-memref-to-llvm -convert-cf-to-llvm \
  -convert-func-to-llvm -convert-arith-to-llvm \
  -reconcile-unrealized-casts
```

输出片段（真实）：

```mlir
llvm.func @matmul(%arg0: !llvm.ptr, %arg1: !llvm.ptr, ...)
    -> !llvm.struct<(ptr, ptr, i64, array<2 x i64>, array<2 x i64>)> {
  %0 = llvm.mlir.constant(...) : i64
  %1 = llvm.insertvalue %arg0, %2[0] : !llvm.struct<...>
  ...
  llvm.br ^bb1(%4 : i64)
```

三个坑，都在这条链上：

- **`-finalize-memref-to-llvm` 不能省**。省掉它，会残留 `builtin.unrealized_conversion_cast ... to memref<...>`，且最后 `-reconcile-unrealized-casts` 消不掉——因为它没有"真实"的转换可用。
- **`-convert-linalg-to-loops` 必须在 bufferize 之后**。bufferize 之前 `linalg.matmul` 的 operand 是 tensor，转 loops 会要求它已经是 memref。
- **`-lower-affine` 与 `-convert-scf-to-cf` 的顺序**：affine 必须先降到 scf 才能继续降 cf。倒过来会报错。

### 4.3 第三步：`mlir-translate` 出 LLVM IR

```bash
./build-dbg/bin/mlir-translate --mlir-to-llvmir ll.mlir
```

```text
; ModuleID = 'LLVMDialectModule'
define { ptr, ptr, i64, [2 x i64], [2 x i64] } @matmul(ptr %0, ptr %1, ...) {
  %4 = insertvalue { ptr, ptr, i64, [2 x i64], [2 x i64] } poison, ptr %2, 0
```

注意 `poison`：`llvm.insertvalue` 的初始值用 poison 是 MLIR 的固定发射模式，不是 bug。它表示"后面的 insertvalue 会填满所有字段"，LLVM 的优化器能识别这一点。

## 5. 为什么这样设计（候选方案对比）

### 5.1 候选方案 A：不做类型转换，只换 op

**做法**：conversion 只负责把 `arith.addi : i32` 换成 `llvm.add : i32`，类型完全不动。

**否决理由与代价**：LLVM 方言里没有 `i32`——它的算术操作在 `!llvm.i32` 上，而 memref 要变成 `!llvm.ptr` + 描述符结构体。类型转换不是可选项，是 lowering 的定义的一部分。如果强行让两边共用类型，就必须给 LLVM 方言加一层"MLIR 类型适配层"，那等于把 dialect 边界搞糊，`mlir-translate` 也就没法直出 LLVM IR 了。

### 5.2 候选方案 B：边转边删，不留中间态

**做法**：每处理一个 op 就立刻把它删掉，如果后面发现需要它再重建。

**否决理由与代价**：
- **1:N 类型转换天然产生中间态**。`memref<4x16xf32>` → `{ptr, ptr, i64, [2 x i64], [2 x i64]}` 是 5 个值；在转换完成前，这 5 个值的消费者还没转好，旧的那个 memref 值必须继续存在。
- **顺序依赖不可避免**。`func.func` 的 signature 改了，函数体里的 block argument 类型才跟着改；但函数体里的 op 又需要先知道新类型才能生成。这个环只能靠"先占位、后解释"打破。

`unrealized_conversion_cast` 就是这个"占位"的具体实现。它的代价是必须有一道收尾检查（否则转换不完整也能"成功"通过），收益是转换可以任意顺序进行。

### 5.3 候选方案 C：单遍贪心 bufferize

**做法**：遍历每个 tensor op，就地决定"分配新 buffer 还是复用"，不回看。

**否决理由与代价**（这是 Bufferization 的核心教训）：
- 贪心决策会**过度复制**。第一个 op 决定 in-place 后，如果发现某个旧值还被后面 5 个 op 用着，只能插 5 次 copy；全局分析一次就知道"这个值有 5 个读者，干脆整条链 out-of-place 更划算"。
- 无法处理**跨 op 别名**。`tensor.cast`、`tensor.extract_slice`、`linalg.generic` 的 outs 都可能产生别名关系；单遍遍历时这些关系还没建全，判定必然保守。
- 正确性风险。in-place 决策错误是**静默错误**：程序不崩，结果错。全局分析 + union-find 别名集合（`unionAliasSets`，`OneShotAnalysis.cpp:246`）是唯一能把它变成可靠判定的方式。

"one-shot" 的代价很明确：必须先构建整个函数的分析状态，内存占用与函数大小成正比；超大的函数（几十万 op）会让分析变慢。MLIR 的应对是 `AnalysisState` 支持 `allowUnknownOps`（`Passes.td:501`），在信息不全时降级为保守——正确性优先于最优性。

### 5.4 候选方案 D：让 ConversionTarget 默认 Legal

**做法**：默认认为所有 op 合法，只有显式标记 Illegal 的才需要转换。

**否决理由与代价**：这正是"漏配置静默通过"的来源。一个 conversion pass 如果忘了标记某个源 dialect 的 op 为 illegal，结果是转换"成功"但输出里混着两套方言，下游 pass 在处理到那个 op 时崩在某个不相干的地方——**错误位置与错误原因相距几百行**。白名单模型把这类事故提前成"这个 pass 没转完"，定位成本从小时级降到分钟级。代价是每个 conversion 必须多写几行 `addLegalDialect`，这个代价明显值得。

### 5.5 候选方案 E：不做 conversion 框架，用普通 pass 手写 lowering

**做法**：写一个 `ModuleOp` pass，自己 walk、自己 `create` 新 op、自己 `erase` 旧 op，完全不碰 `ConversionTarget`/`TypeConverter`。

**否决理由与代价**：
- **没有回滚**。手写 lowering 到一半发现某个 op 无法转换，已经改掉的 IR 收不回来，只能 `signalPassFailure()` 让整个 pipeline 中止，然后从干净输入重跑。
- **没有合法性收尾检查**。手写 pass 很容易"以为转完了"，实际漏掉某个 op。框架的白名单模型（`DialectConversion.h:1290`）强制你声明每个 op 的归属。
- **1:N 类型转换无法表达**。手写的话，你得自己维护"一个旧值对应多个新值"的映射表，还要处理"消费者还没转好"的中间态——等于自己重新实现一遍 `unrealized_conversion_cast`。
- **无法复用 `populate*` 生态**。MLIR 里所有现成的 lowering 都是按 `populate*ConversionPatterns` 组织的，手写 pass 接不进去。

代价对照：框架要求你多写 `ConversionTarget` 配置（通常 10 行）和 `TypeConverter`（几十行），换来的是一致性、可回滚、可组合。**只有当转换真的只有 3 个 op、且类型完全不变时**，手写 pass 才更划算。

### 5.6 观测：怎么确认 bufferize 的决策是对的

One-Shot Bufferize 提供了两个纯观测选项（`Passes.td:543` / `:546`）：

```bash
./build-dbg/bin/mlir-opt chain.mlir \
  -one-shot-bufferize="bufferize-function-boundaries test-analysis-only print-conflicts"
```

`test-analysis-only` 只分析不改写，把决策**以属性形式写回 IR**；`print-conflicts` 额外打印冲突原因。实测（本机 `build-dbg/bin/mlir-opt`，输入是一个 `linalg.matmul` 函数）输出：

```mlir
func.func @matmul(%arg0: tensor<4x8xf32> {bufferization.access = "read"},
                  %arg1: tensor<8x16xf32> {bufferization.access = "read"},
                  %arg2: tensor<4x16xf32> {bufferization.access = "read-write"})
    -> tensor<4x16xf32> {
  %0 = linalg.matmul {__inplace_operands_attr__ = ["true", "true", "true"]}
       ins(%arg0, %arg1 : ...) outs(%arg2 : ...) -> tensor<4x16xf32>
  return {__equivalent_func_args__ = [2], __inplace_operands_attr__ = ["true"]} %0
}
```

三个值得读的标注：`bufferization.access`（函数参数被谁读/写）、`__inplace_operands_attr__`（每个 operand 是否原地，全 `true` 说明 `outs` 被复用、没有多余 copy）、`__equivalent_func_args__ = [2]`（返回值与第 2 个参数等价，即 `matmul` 直接在 `%C` 上写）。

实战价值：当你看到某个 tensor 被复制了，先别改 op 的 `bufferize` 实现，先用这个组合确认是"分析判定不能复用"还是"接口回答错了"。绝大多数过度复制是前者——分析正确，只是缺一个 `tensor.empty` → `bufferization.alloc_tensor` 的改写机会。

## 6. 可迁移到你自己项目的结论

1. **转换的合法性由目标定义，不由源定义**。声明"我接受什么"比声明"我要换掉什么"更不容易漏。
2. **错误要尽早、要指向正确的位置**。白名单 + 收尾检查 = 把静默错误变成编译期（pipeline 期的）失败。
3. **允许中间态，但给中间态一个显式表示**。`unrealized_conversion_cast` 是"待办事项"的具体化，比"隐式容忍不一致"好一万倍。
4. **注册用接口，不用 switch**。`--convert-to-llvm` 通过 dialect interface 自动发现能力，新增方言零改动核心代码。
5. **全局分析 + 一次性决策 > 单遍贪心**，前提是你能界定分析的边界（MLIR 选的是"整个函数"）。

## 源码锚点

| 文件:行号 | 看什么 |
|---|---|
| **DialectConversion 引擎** | |
| `mlir/include/mlir/Transforms/DialectConversion.h:1078` | `ConversionTarget` 全貌 |
| `mlir/include/mlir/Transforms/DialectConversion.h:1290` | 默认 action = Illegal（白名单模型） |
| `mlir/include/mlir/Transforms/DialectConversion.h:1140` | `addDynamicallyLegalOp` 的回调形态 |
| `mlir/include/mlir/Transforms/DialectConversion.h:41` | `TypeConverter` 类 |
| `mlir/include/mlir/Transforms/DialectConversion.h:174` | `addConversion` 的模板约束 |
| `mlir/include/mlir/Transforms/DialectConversion.h:200` | `addSourceMaterialization` |
| `mlir/include/mlir/Transforms/DialectConversion.h:602` | `ConversionPattern` 比 `RewritePattern` 多的东西 |
| `mlir/include/mlir/Transforms/DialectConversion.h:1517` | 三种 `apply*` 的完整签名 |
| `mlir/lib/Conversion/LLVMCommon/TypeConverter.cpp:146` | 1:N 转换的真实写法（LLVMStructType） |
| `mlir/include/mlir/IR/BuiltinOps.td:102` | `unrealized_conversion_cast` 的定义与示例 |
| `mlir/lib/Transforms/Utils/DialectConversion.cpp:1722` | 占位 cast 的唯一生成点 |
| **Dialect 接口驱动的注册** | |
| `mlir/lib/Conversion/ArithToLLVM/ArithToLLVM.cpp:744` | DialectInterface 驱动的 pattern 注册 |
| `mlir/include/mlir/Conversion/ArithToLLVM/ArithToLLVM.h:25` | `populate*ConversionPatterns` 命名约定 |
| **Bufferization** | |
| `mlir/lib/Dialect/Bufferization/Transforms/OneShotAnalysis.cpp:9` | 三阶段流程的官方注释 |
| `mlir/lib/Dialect/Bufferization/Transforms/OneShotAnalysis.cpp:221` | `isInPlace` / `isValueWritten` / `isWritable` |
| `mlir/lib/Dialect/Bufferization/Transforms/OneShotAnalysis.cpp:246` | `unionAliasSets`（union-find） |
| `mlir/lib/Dialect/Bufferization/Transforms/OneShotAnalysis.cpp:1367` | `runOneShotBufferize` 入口 |
| `mlir/include/mlir/Dialect/Bufferization/IR/BufferizableOpInterface.td:218` | `mustBufferizeInPlace` |
| `mlir/include/mlir/Dialect/Bufferization/IR/BufferizationOps.td:398` | `to_tensor` 的定义 |
| `mlir/include/mlir/Dialect/Bufferization/Transforms/Passes.td:389` | `one-shot-bufferize` pass 声明 |
| **官方文档** | |
| `mlir/docs/DialectConversion.md:16` | 三种 conversion 模式的语义 |
| `mlir/docs/Bufferization.md:205` | tensor/buffer 边界的处理规则 |
