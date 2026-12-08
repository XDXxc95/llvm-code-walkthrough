# 05 Interfaces 与 Traits：接口即能力，Trait 即约束

> 版本基线：LLVM 23.1.7。所有 `文件:行号` 都在 `/home/admin/llvm` 下核对过。

## 1. 一句话定位

Trait 是"编译期给 op 贴一个不可否认的标签，并顺带挂上验证与默认行为"，Interface 是"运行期可查询的方法表，允许**在不修改 op 定义的前提下**给它加能力"。前者解决"这个 op 一定满足什么"，后者解决"这个 op 可能支持什么，我查一下再说"。

这一篇最重要的可迁移设计只有一个：**open class + external model**——把一个封闭的类层次（dialect 自己定义的 op）和一个开放的扩展点（别人写的接口实现）解耦。MLIR 用这套机制在 46 个内置 dialect（`ls -d mlir/include/mlir/Dialect/*/ | wc -l` 实测 46）之间建立统一能力，而不需要任何一个 dialect 去包含另一个。

读完你应该能回答：

1. 为什么不能用一个公共基类 `MemoryEffectingOp` 来表达"有内存副作用"？
2. `dyn_cast<MemoryEffectOpInterface>(op)` 到底查了什么？查不到时返回什么？
3. `ExternalModel` 凭什么能"改别人的 op 而不改别人的类"？它的代价是什么？
4. `hasTrait<T>()` 有几种形态？哪种是编译期零开销的？
5. `OpTrait::Pure` 存在吗？（不存在——`Pure` 是 ODS 层的 `TraitList`，见 §3.8）

## 2. 架构图：接口方法表与 op 的关系

```mermaid
flowchart TB
  subgraph USER["使用者"]
    U["dyn_cast<Iface>(op)<br/>或 op.getInterface<Iface>()"]
  end
  subgraph IRO["IR 对象"]
    OP["Operation*<br/>（func.call / arith.addi / ...）"]
    RM["RegisteredOperationName<br/>或 OperationName"]
    IM["InterfaceMap<br/>排序数组（TypeID → void*）"]
  end
  subgraph GEN["生成代码"]
    CON["Iface::Concept<br/>纯虚方法表"]
    MOD["Iface::Model<ConcreteOp><br/>转发到 ConcreteOp::method"]
    EXT["Iface::ExternalModel<Model, Op><br/>转发到 Model::method"]
  end
  U --> OP
  OP --> IM
  OP --> RM
  RM --> IM
  IM --> CON
  CON --> MOD
  CON --> EXT
```

关键点：**接口不是一个基类，而是一次查表**。`Operation*` 里没有接口数据，接口数据挂在 `RegisteredOperationName`（也就是 op 的"类对象"，每个 op 名一份）上。所以同一个接口在同一个 op 的所有实例之间是共享的，接口查询是 `O(log n)` 的数组二分，不是虚函数跳转。

## 3. 关键抽象

### 3.1 问题：给一堆别人写的 op 加统一能力

假设你要实现 CSE（公共子表达式消除）。裁决规则是"两个 op 等价，且都没有副作用，就可以只留一个"。现在你需要问每一个 op："你有内存副作用吗？"

三条路都走不通：

| 方案 | 为什么不行 |
|---|---|
| 公共基类 `MemoryEffectingOp` | op 的继承链已经定死了（`Op<...>` → `OpTrait`），而且要区分"有副作用/无副作用/只有读副作用"，一个基类表达不了三态；更致命的是，第三方 dialect 无法回头改自己的基类 |
| 模板特化 `isPure<OpT>` | 只能在编译期对"我见过的 op"生效。CSE 是通用 pass，它拿到的 op 是运行期的 `Operation*`，模板参数无从谈起 |
| 运行期属性 `op->getAttr("pure")` | 每个 op 实例都要存一份字符串属性，内存和查表都亏；而且没有任何编译期检查，写错属性名只能运行期崩 |

Interface 是第四条路：**把"能力"做成一个独立的类型（带一张方法表），实现关系在注册期建立，而不是在类定义里建立**。

### 3.2 Interface 的四个组件

`mlir/include/mlir/Support/InterfaceSupport.h:69` 定义 `Interface` 模板。它把 ODS 生成的 `Traits` 参数展开成四个别名：

```cpp
// mlir/include/mlir/Support/InterfaceSupport.h:71-82（节选）
template <typename ConcreteType, typename ValueT, typename Traits,
          typename BaseType,
          template <typename, template <typename> class> class BaseTrait>
class Interface : public BaseType {
public:
  using Concept = typename Traits::Concept;                 // 纯虚方法表
  template <typename T>
  using Model = typename Traits::template Model<T>;         // 绑定到具体 op
  using InterfaceBase = Interface<...>;
  template <typename T, typename U>
  using ExternalModel = typename Traits::template ExternalModel<T, U>;  // 绑定到外部类
```

| 组件 | 生成者 | 职责 |
|---|---|---|
| `Concept` | `mlir/tools/mlir-tblgen/OpInterfacesGen.cpp:356` 附近 | 一个只有纯虚函数的类，声明接口的每个方法 |
| `Model<ConcreteOp>` | `OpInterfacesGen.cpp:356` | 持有 `ConcreteOp`，每个方法转发到 `ConcreteOp` 上同名方法 |
| `FallbackModel<ConcreteOp>` | `OpInterfacesGen.cpp:390` | 把 `ConcreteOp` 对象透传给 hook，用于"大家行为一样"的默认实现 |
| `ExternalModel<ModelT, OpT>` | `OpInterfacesGen.cpp:423` | 让 `ModelT`（一个独立类）伪装成 `OpT` 的实现 |

接口对象本身只存两样东西：被包装的 `ValueT`（对 op 接口就是 `Operation*`）和 `Concept*`：

```cpp
// mlir/include/mlir/Support/InterfaceSupport.h:98-101
explicit Interface(ValueT t = ValueT())
    : BaseType(t),
      conceptImpl(t ? ConcreteType::getInterfaceFor(t) : nullptr) { ... }
```

#### 3.2.1 `dyn_cast<Iface>(op)` 到底查了什么

于是 `dyn_cast<MemoryEffectOpInterface>(op)` 的本质就是一次 `getInterfaceFor` 查表（`:124` 的 `classof`）：

```cpp
// mlir/include/mlir/Support/InterfaceSupport.h:124
static bool classof(ValueT t) { return ConcreteType::getInterfaceFor(t); }
```

`getInterfaceFor` 是 ODS 生成的静态函数，内部逻辑是"取 op 的 `RegisteredOperationName`，在它的 `InterfaceMap` 里按 `TypeID` 二分查找"。**查不到返回 nullptr，`dyn_cast` 失败**——这就是"这个 op 不支持该能力"的唯一表达方式，没有异常、没有虚函数、没有 `std::optional`。

### 3.3 InterfaceMap：排序数组，不是懒加载

`InterfaceMap`（`InterfaceSupport.h:157`）是一个 `ArrayRef<std::pair<TypeID, void*>>` 风格的排序数组：

```cpp
// mlir/include/mlir/Support/InterfaceSupport.h:190-204（节选）
template <typename... Types>
static InterfaceMap get() {
  constexpr size_t numInterfaces = num_interface_types_t<Types...>::value;
  if constexpr (numInterfaces == 0) return InterfaceMap();
  InterfaceMap map;
  map.insertPotentialInterfaces<Types...>();
  return map;
}
template <typename T>
typename T::Concept *lookup() const {
  return reinterpret_cast<typename T::Concept *>(
      lookup(T::getInterfaceID()));
}
```

这里必须纠正一个流传很广的说法：**InterfaceMap 不是懒加载的**。`get<Types...>()` 在 op 注册（`RegisteredOperationName` 构造）时就把所有接口的 `Model` 对象用 placement-new 造好塞进数组，查询是 `llvm::lower_bound`（`InterfaceSupport.h:268-270` 的 `lookup(TypeID)`）。

而且 MLIR 在这里**没有第二层懒加载**可以混淆：`RegisteredOperationName::Model<ConcreteOp>`（`mlir/include/mlir/IR/OperationSupport.h:554`，`struct Model : public Impl`）就是注册期构造好的那份 `Impl` 子类，它的构造函数把 `ConcreteOp::getInterfaceMap()` 直接交给基类 `OperationName::Impl`（`OperationSupport.h:159`，接口表成员是同文件的 `detail::InterfaceMap interfaceMap`，`:194`）。接口表、trait 位、parse/printer 钩子都是注册期一次写定的，实例上不缓存任何"第一次用到才构造"的接口数据。

这个区别很重要，因为它决定了开销模型：

- 接口查询：每次 `O(log 27)`（27 个仓内接口 `ls mlir/include/mlir/Interfaces/*.td | wc -l` 实测 27，单个 op 通常只挂 2–5 个）。可以放在热路径。
- 接口注册：一次性，发生在 `MLIRContext` 加载 dialect 时。不能放在热路径。

### 3.4 ExternalModel：不改别人的类，也能给别人加能力

这是本篇文章的核心。`mlir/docs/Interfaces.md:299` 是官方小节 `External Models for Attribute, Operation and Type Interfaces`，正文（`:333-344`）解释得很清楚：

```cpp
// mlir/docs/Interfaces.md:344
struct ExternalModel : public FallbackModel<ConcreteModel> {
```

`ExternalModel` 的精妙之处在于**模板参数顺序**：`Model<ConcreteOpT, ModelT>` 和 `ExternalModel<ModelT, OpT>` 是反的。前者的第一个参数是"我要包装谁"，后者的第一个参数是"我用谁来包装"。

一个真实的外部模型长这样（`mlir/lib/Interfaces/CastInterfaces.cpp:83` 是仓内实例）：

```cpp
// 给一个我无法修改的 op 加 CastOpInterface
struct MyCastModel : public CastOpInterface::ExternalModel<MyCastModel, MyCastOp> {
  bool areCastCompatible(TypeRange inputs, TypeRange outputs) const {
    return inputs.size() == 1 && outputs.size() == 1 &&
           isa<MyTargetType>(outputs.front());
  }
};
// 注册：挂到 context 上，此后所有 MyCastOp 都"自动"支持该接口
registry.addExtension(+[](MLIRContext *ctx, MyDialect *) {
  MyCastOp::attachInterface<MyCastModel>(*ctx);
});
```

注意 `attachInterface` 的作用域是**context 级**的，不是进程级的。所以同一个 op 可以在 A context 里支持某接口、在 B context 里不支持——这让"给某个编译流程临时加载一个扩展"成为可能，也是 `mlir-opt --load-pass-plugin` 能工作的基础。

为什么要允许"外部实现"？官方文档的说法是（`:333` 注释）：`ExternalModel` 提供了一个放默认实现的地方，"Being located in a class template, it never gets instantiated and does not lead to compilation errors"——也就是说，**接口的所有方法都有默认实现（直接 abort/返回 failure），你不实现某个方法也能编译通过**，只是运行到那里才报错。这是一个刻意的宽松设计：接口演进时不用改所有实现者。

代价也随之而来，必须清楚：

1. **没有编译期强制**。`Model<ConcreteOp>` 要求 `ConcreteOp` 真的有那个方法，缺了就编译失败；`ExternalModel` 不要求，缺了运行期才炸。
2. **注册顺序敏感**。`attachInterface` 必须在 `MLIRContext` 首次查询该接口之前调用，否则 op 已经缓存了"不支持"。
3. **调试困难**。栈回溯里出现的是 `Concept::method` → `ExternalModel<...>::method` → 你的类，中间隔了两层模板。

### 3.5 DialectInterface 与"承诺的接口"

`Interface` 还有两个变体值得区分：

- **DialectInterface**（`mlir/docs/Interfaces.md:22`）：挂在 dialect 上而不是 op 上，用于"整个 dialect 级别的钩子"，比如 `ArithToLLVMDialectInterface` 提供 `populateConvertToLLVMConversionPatterns`（`mlir/lib/Conversion/ArithToLLVM/ArithToLLVM.cpp:744`）。注册方式 `dialect->addInterfaces<ArithToLLVMDialectInterface>()`（同文件 `:756`）。
- **declarePromisedInterface**（`Interfaces.md:391`）：用来解决"我在 dialect 定义里声明了某 op 实现某接口，但 `.cpp` 里忘了 attach"这种跨编译单元的问题。声明之后，如果加载完 dialect 仍没实现，会得到明确报错：

> checking for an interface (`SomeInterface`) that was promised by dialect 'mydialect' but never implemented.

这条错误信息非常好用：看到它就说明缺一次 `attachInterface`。

另一个兜底机制是 **Dialect Fallback**（`Interfaces.md:414`）：dialect 可以给"自己所有 op"提供一个统一的接口实现，用 `FallbackModel`。典型用途是"未知 dialect 的 op 一律当作有副作用"，保证优化 pass 在信息不全时保守行事。

### 3.6 十个必须认识的接口

`mlir/include/mlir/Interfaces/` 下有 27 个 `.td`。以下 10 个是读源码时出现频率最高的：

| 接口 | 声明位置 | 一句话 |
|---|---|---|
| `MemoryEffectOpInterface` | `mlir/include/mlir/Interfaces/SideEffectInterfaces.td:27` | 声明 op 的读/写/分配/释放副作用，是 DCE 与 CSE 的裁决依据 |
| `InferTypeOpInterface` | `InferTypeOpInterface.td:28` | `inferReturnTypes`，让 op 能在没有 builder 的情况下算出结果类型 |
| `InferIntRangeInterface` | `InferIntRangeInterface.td:18` | 整数取值范围推断，给常量折叠和边界检查用 |
| `DestinationStyleOpInterface` | `DestinationStyleOpInterface.td:14` | "结果写入 DPS operand"，Linalg/Tensor 系列的统一抽象 |
| `TilingInterface` | `TilingInterface.td:19` | 支持 tiling/fusion，`getIterationDomain`/`getTiledImplementation` |
| `BufferizableOpInterface` | `mlir/include/mlir/Dialect/Bufferization/IR/BufferizableOpInterface.td:14` | 能否 in-place bufferize，第 06 篇详讲 |
| `CallOpInterface` | `CallInterfaces.td:73` | 抽象"调用"，让内联、IPA 不绑定具体 dialect |
| `SymbolOpInterface`（ODS 名 `Symbol`） | `mlir/include/mlir/IR/SymbolInterfaces.td:23` | 有名字、可被引用、有可见性 |
| `RegionBranchOpInterface` | `ControlFlowInterfaces.td:118` | region 之间的控制流，用于 CFG 分析与 LICM |
| `ViewLikeOpInterface` | `ViewLikeInterface.td:18` | 返回一个"视图"（subview/cast），用于别名分析 |

看一个接口是怎么被消费的，比看定义更有用。CSE 的核心裁决在 `mlir/lib/Transforms/Utils/CSE.cpp:179`：

```cpp
// mlir/lib/Transforms/Utils/CSE.cpp:179
if (auto memOp = dyn_cast<MemoryEffectOpInterface>(fromOp)) {
  // 有接口：用它报告的 effects 精确判断
} else {
  // 没接口：保守认为有副作用，不做替换
}
```

一行 `dyn_cast` 就完成了"能查就精确、查不到就保守"的分流。这种写法值得直接抄到任何需要跨类型扩展的项目里。

### 3.7 Trait：编译期断言 + 验证钩子

Trait 在 `mlir/include/mlir/IR/OpDefinition.h:325` 的 `namespace OpTrait` 里，基类是 `TraitBase`（`:379`）。仓内真实定义的 trait 有几十个，命名规律很清晰：

| Trait | 位置 | 含义 |
|---|---|---|
| `ZeroOperands` | `OpDefinition.h:448` | 断言 `getNumOperands() == 0` |
| `OneOperand` | `OpDefinition.h:463` | 恰好一个 operand |
| `ZeroRegions` / `OneRegion` | `:525` / `:557` | region 数量 |
| `ZeroResults` / `OneResult` | `:618` / `:674` | 结果数量 |
| `NoTerminator` / `IsTerminator` | `:770` / `:774` | 是否是 terminator |
| `SingleBlock` / `SingleBlockImplicitTerminator` | `:894` / `:976` | region 结构约束 |
| `ConstantLike` | `:1255` | 可被常量折叠识别 |

每个 trait 除了"标签"身份，还可以带一个 `verifyTrait` 静态方法，由 op 的 verifier 调用。全文件里 `verifyTrait` 出现在 `:440`、`:450`、`:469`、`:488`、`:506`、`:527`、`:568`、`:584`、`:599`、`:620`、`:688`、`:733`、`:751`、`:776`、`:798`、`:842`、`:858`、`:874` 等十几处。所以 trait 的实际价值是**双份的**：既是类型系统里的标签（能被 `hasTrait` 查），又是一个自动执行的验证器（能被 `verify` 调用）。

这就是为什么 `OneResult` 这种看起来"只是文档"的 trait 有价值：它把"这个 op 必须有一个结果"从注释变成了运行期检查。

### 3.8 纠正：`OpTrait::Pure` 不存在

很多二手资料会写 `OpTrait::Pure`。**MLIR 23.1.7 里没有这个 C++ trait**（`grep -rn "struct Pure" mlir/include/mlir/IR/OpDefinition.h` 零命中）。真身是 ODS 层的组合，定义在 `mlir/include/mlir/Interfaces/SideEffectInterfaces.td:147`（完整片段见 03 篇 §3.4，这里不重贴）：

- `:147` `def Pure : TraitList<[AlwaysSpeculatable, NoMemoryEffect]>;`
- `:95` `def NoMemoryEffect : MemoryEffects<[]>;`
- `:137` `def AlwaysSpeculatable : TraitList<[ConditionallySpeculatable, AlwaysSpeculatableImplTrait]>;`

`TraitList` 意味着 `Pure` 展开成**两个** trait：一个 `AlwaysSpeculatableImplTrait`（C++ trait，标记"可安全推测执行"），一个 `NoMemoryEffect`（**接口**的 ODS 包装，展开成 `MemoryEffectOpInterface` 的 Model，声明空 effect 列表）。

这是全篇最好的教学点：**`Pure` 这个名字同时踩在 trait 和 interface 两侧**。标签部分走编译期（trait），行为部分走运行期（interface 的 `getEffects` 返回空）。你写 `let traits = [Pure];` 时以为贴了一个标签，实际上挂了一个 trait 加一个接口实现。

### 3.9 Trait 与 Interface 的对比

```mermaid
flowchart TB
  subgraph COMPILE["编译期定义"]
    TD["ODS: let traits = [OneResult, Pure]"]
    TT["C++ trait 类（OpDefinition.h）"]
    VER["verifyTrait() 被 op verifier 调用"]
    CAST["dyn_cast<OpT> 里嵌入的 trait 断言"]
  end
  subgraph RUNTIME["运行期注册表"]
    IF["OpInterface 的 Concept/Model"]
    MAP["RegisteredOperationName::InterfaceMap"]
    DYN["dyn_cast<Iface>(Operation*)"]
    EXT["ExternalModel / attachInterface"]
  end
  TD --> TT
  TT --> VER
  TT --> CAST
  TD --> IF
  IF --> MAP
  MAP --> DYN
  EXT --> MAP
```

| 维度 | Trait | Interface |
|---|---|---|
| 定义方式 | C++ 类继承自 `OpTrait::TraitBase`，或 ODS 的 `NativeOpTrait` | ODS 的 `OpInterface<"...">` + `mlir-tblgen -gen-op-interface-*` |
| 绑定时机 | 编译期，写在 op 的类定义里 | 运行期，注册到 `MLIRContext` |
| 能否跨 dialect | 能（trait 是 IR 核心的公共词汇） | 能，且这是它的主要目的 |
| 能否外部实现 | **不能**。trait 必须是 op 自身类型的一部分 | **能**。`ExternalModel` + `attachInterface` |
| 能否带状态/方法 | 能带静态方法（`verifyTrait`），不能带实例状态 | 能带方法表，方法可访问 op 的任意状态 |
| 运行期代价 | 零。`hasTrait` 是查 op 名上的 bit 集合 | 一次 `O(log n)` 数组查找 + 一次间接调用 |
| 失败表现 | 编译错误（类型不匹配）或 verifier 报错 | `dyn_cast` 返回空，需手动处理 |
| 典型用途 | `OneResult`、`IsTerminator`、`SingleBlock` | `MemoryEffectOpInterface`、`TilingInterface` |

一句话记法：**trait 说"它一定是什么"，interface 问"它可能能做什么"**。前者是承诺，后者是能力探测。

### 3.10 `hasTrait` 的两种形态

```cpp
// mlir/include/mlir/IR/Operation.h:774-775
template <typename Trait>
bool hasTrait() {
  return name.hasTrait<Trait>();
}
```

这是**运行期**形态：`Operation*` 上调用，参数是 trait 类型，内部走 `OperationName::hasTrait<Trait>()`（`OperationSupport.h:296`）与接受 `TypeID` 的重载（`:299`），再分派到 `RegisteredOperationName::Model<ConcreteOp>::hasTrait`（`:570`），后者调用 ODS 为这个 op 生成的 `ConcreteOp::getHasTraitFn()`（`OpDefinition.h:1996`）。真正的判定在 `OpDefinition.h:1569` 的 `hasTrait<Traits...>(TypeID)`：它把 op 的 trait 列表展开成一个编译期 `TypeID` 数组，逐个比较。开销是对 2–5 个 `TypeID` 的线性比较，没有哈希、没有虚函数，也不需要额外的位图存储。

**编译期**形态出现在 ODS 生成的 `ConcreteOp::classof` 里：生成的代码直接把 trait 约束编译成 `static_assert` 或 `return true`，因为对具体 op 类型来说答案在编译期就已知。这就是为什么 `cast<arith::AddIOp>(op)` 不比 `isa` 慢——它查的是 op 名，trait 断言已经在类型系统里消解掉了。

### 3.11 自定义接口的六步

以"让一批 op 支持 `MyOpInterface`（含一个 `int64_t cost()` 方法）"为例：

**第 1 步：写 TableGen 声明。** 新建 `mlir/include/mlir/Interfaces/MyInterfaces.td`：

```td
def MyOpInterface : OpInterface<"MyOpInterface"> {
  let cppNamespace = "::mlir";
  let description = [{ 抽象"代价"，供调度器排序。 }];
  let methods = [
    InterfaceMethod<"返回本 op 的估算代价", "int64_t", "cost", (ins)>
  ];
}
```

**第 2 步：接进构建。** 在 `mlir/include/mlir/Interfaces/CMakeLists.txt` 里加一行 `add_mlir_interface(MyInterfaces)`。这个函数定义在 `mlir/cmake/modules/AddMLIR.cmake:175`，内部展开成两组 `mlir_tablegen`：`-gen-op-interface-decls`（产出 `MyInterfaces.h.inc`）与 `-gen-op-interface-defs`（产出 `MyInterfaces.cpp.inc`）。如果是 type/attr 接口，flag 换成 `-gen-type-interface-*` / `-gen-attr-interface-*`，可以看同目录里 `DataLayoutInterfaces.td` 的三组并存写法。

**第 3 步：让 op 实现它（两种方式二选一）。**

- 方式 A（op 自己的 dialect，能改 op）：在 op 的 ODS 里加 `DeclareOpInterfaceMethods<MyOpInterface>`（`mlir/include/mlir/IR/Interfaces.td:186`），然后在 C++ 里写 `int64_t MyOp::cost() { ... }`。这个是**编译期强制**的：漏实现就编译失败。
- 方式 B（外部模型，改不了 op）：见第 4 步。

**第 4 步：外部模型。** 就是一个普通类，继承 `MyOpInterface::ExternalModel<MyModel, SomeOp>`，实现 `cost()`。

**第 5 步：注册。** 提供 `void registerMyExternalModels(DialectRegistry &registry)`，内部用 `registry.addExtension` + `SomeOp::attachInterface<MyModel>(*ctx)`。仓内同类实现可参考 `mlir/lib/Conversion/GPUToNVVM/LowerGpuOpsToNVVMOps.cpp:722` 的 `NVVMTargetAttr::attachInterface<...>`。

**第 6 步：使用。** `if (auto c = dyn_cast<MyOpInterface>(op)) total += c.cost();`

六步里唯一容易踩坑的是第 2 步：`add_mlir_interface` 只生成 `.inc`，你还得让依赖它的 target `DEPENDS` 上对应的 `MLIRMyInterfacesIncGen`（`add_mlir_interface` 内部会 `add_mlir_generic_tablegen_target`），否则会看到"找不到 MyInterfaces.h.inc"。

### 3.12 接口继承：接口也可以有父接口

`OpInterface` 支持继承，官方说明在 `mlir/docs/Interfaces.md:754` 的 `Interface Inheritance` 一节。写法是在 ODS 里给接口加 `baseInterfaces`：

```td
def MyRefinedInterface : OpInterface<"MyRefinedInterface"> {
  let baseInterfaces = [MyOpInterface];   // 继承 MyOpInterface 的全部方法
  let methods = [InterfaceMethod<"额外能力", "bool", "isRefined", (ins)>];
}
```

生成的结果是 `MyRefinedInterface::Concept` 继承 `MyOpInterface::Concept`，于是 `dyn_cast<MyRefinedInterface>` 成功时，`dyn_cast<MyOpInterface>` 也必然成功——但反过来不成立。这一点对写"渐进增强"的 pass 很有用：先用粗接口筛一遍，再对少数 op 用细接口问更具体的问题。

注意这里的继承是**接口之间**的，不是 op 之间。op 仍然没有继承关系，只有"实现了哪些接口"的集合。

### 3.13 Type 接口与 Attribute 接口：同一套机制，不同的宿主

`Interfaces.md:202` 把接口分成三类，差异只在"宿主对象"是什么：

| 类别 | 宿主 | 查询写法 | 典型例子 |
|---|---|---|---|
| OpInterface | `Operation*` | `dyn_cast<TilingInterface>(op)` | `TilingInterface` |
| TypeInterface | `Type` | `dyn_cast<ShapedType>(type)` 之外的专用查询 | `DataLayoutTypeInterface` |
| AttributeInterface | `Attribute` | `dyn_cast<DataLayoutAttrInterface>(attr)` | `DataLayoutAttrInterface` |

它们共享 `Interface` 模板（`InterfaceSupport.h:69`），差别在 `ValueT` 参数：op 接口是 `Operation*`，类型接口是 `Type`，属性接口是 `Attribute`。所以你学会一个，另外两个自动会。

一个完整的 Type 接口外部模型（这是官网 `Interfaces.md:361-380` 的例子，20 行内）：

```cpp
// 给内置 IntegerType 加一个"示例接口"实现，不改 IntegerType 一行
struct ExternalModelExample
    : public ExampleTypeInterface::ExternalModel<ExternalModelExample,
                                                 IntegerType> {
  static unsigned getNumBits(Type type) {
    return cast<IntegerType>(type).getWidth();   // 透传 Type 对象
  }
};
// 注册（一次，挂到 context 上）
registry.addExtension(+[](MLIRContext *ctx, BuiltinDialect *) {
  IntegerType::attachInterface<ExternalModelExample>(*ctx);
});
```

注意 `getNumBits` 是 **static** 的，参数是 `Type`。这是 `FallbackModel`/`ExternalModel` 的约定：外部模型不持有宿主对象，每次调用把宿主透传进来（`Interfaces.md:319` 的注释："Unlike `Model`, `FallbackModel` passes the type object through to the"）。

### 3.14 观测：怎么确认接口真的挂上了

两个手段，都不需要写代码：

```bash
# 1. 看某个 op 支持哪些接口（通用格式里不带，但 --mlir-print-op-generic 会带 trait 列表）
./build-dbg/bin/mlir-opt in.mlir --print-op-generic | head -20

# 2. 故意让 pass 依赖接口，看它是否走了保守分支
./build-dbg/bin/mlir-opt in.mlir --cse -mlir-print-ir-after-change
```

第二个手段更实用：如果 CSE 对你的 op 完全不动，先怀疑它没实现 `MemoryEffectOpInterface`（`CSE.cpp:179` 的 else 分支就是"保守跳过"）。这是"接口缺席"最常见的表现形式——不是报错，而是**优化静默失效**。

## 4. 一次真实执行路径

以 CSE 判断"两个 `arith.addi` 能否合并"为例，完整调用链：

```text
mlir-opt --cse
 └─ CSE::runOnOperation                  mlir/lib/Transforms/Utils/CSE.cpp
     └─ simplifyOperation                CSE.cpp（对每个 op 找已知等价 op）
         └─ isEquivalent                    CSE.cpp
             └─ dyn_cast<MemoryEffectOpInterface>(fromOp)   CSE.cpp:179
                 └─ Interface::classof           InterfaceSupport.h:124
                     └─ ConcreteType::getInterfaceFor(t)     ODS 生成
                         └─ RegisteredOperationName::InterfaceMap::lookup
                             └─ llvm::lower_bound   InterfaceSupport.h:266 附近
```

如果 `lookup` 命中的是 `ExternalModel`，下一跳是 `ExternalModel<ModelT, OpT>::getEffects`，再下一跳才是你写的 `MyModel::getEffects`。

要不要亲眼确认这个分层？可以用 `mlir-opt --cse --mlir-print-ir-after-all` 观察哪些 op 被消除了；再换成一个"没有实现 `MemoryEffectOpInterface` 的自定义 op"，会发现 CSE 对它一律保守——这就是接口"缺席"的可见后果。

## 5. 为什么这样设计（候选方案对比）

### 5.1 候选方案 A：虚函数 + 公共基类

**做法**：`class Op { virtual bool hasSideEffects() const { return true; } }`，所有 op 继承 `Op`，需要的重写。

**否决理由与代价**：
- op 的 C++ 类型是**值类型**（`arith::AddIOp` 只包一个 `Operation*`，8 字节），加 vtable 会翻倍内存，而且这些对象在遍历时按值传递，vtable 指针跟着复制。
- 能力是**多维正交**的。`Pure`、`Tiling`、`Bufferizable`、`Call`……一个 op 可能同时具备 5 种，单个虚函数链表达不了"支持哪几种组合"。
- 第三方 dialect 无法往 MLIR 核心的 `Op` 基类加虚函数。这一条是决定性的。

MLIR 的替代方案把"对象开销"和"能力扩展"彻底解耦：op 对象保持 POD 风格，能力放在 op 名（`RegisteredOperationName`）上，于是能力不随实例数增长、且可以在运行期增减。

### 5.2 候选方案 B：模板特化 `isPure<OpT>`

**做法**：`template <typename T> struct isPure : std::false_type {};` 每个 dialect 特化。

**否决理由与代价**：
- 只能处理编译期已知的类型。通用 pass 的入口签名是 `Operation*`（因为一个 region 里混着任意 dialect 的 op），模板参数在这里就断了。
- 全特化要求"每个 op 都必须特化一次"，漏写不报错、默认 `false_type` 静默生效，行为与"有副作用"一致——错误被吞掉。

MLIR 的做法保留了编译期的部分（`Model<ConcreteOp>` 会在编译期检查方法签名），但把**分发**放到运行期。这是"静态类型检查 + 动态分发"的折中，代价是每个接口多一个 `Concept` 虚表。

### 5.3 候选方案 C：属性表 / 字符串键

**做法**：`op->hasAttr("memory_effect_read")`，或者维护一个 `DenseMap<StringRef, InterfaceImpl*>`。

**否决理由与代价**：
- 每个 op **实例**都要付存储成本。一个 10 万 op 的 module，哪怕每个 op 只多 8 字节，也是 800KB 的纯浪费，且破坏 IR 的可打印性（属性会出现在 assembly 里）。
- 字符串哈希查找比 `TypeID` 二分慢一个数量级，而接口查询在 CSE/DCE 的热路径上。
- 没有类型安全：方法签名靠约定，调用方写错就是 UB。

`TypeID` 方案的本质是"把字符串比较搬到注册期一次完成"。`TypeID::get<T>()` 在进程内唯一且可常数时间比较，这是 MLIR 大量使用 `TypeID` 做运行期类型分发的根本原因。

### 5.4 候选方案 D：trait 就够，不要 interface

**做法**：所有能力都用 trait 表达，`hasTrait<HasNoSideEffects>()` 判断。

**否决理由与代价**：
- trait 必须是 op **类型定义**的一部分，无法外部附加。想让 `func::CallOp` 支持你新写的接口，就必须改 `func` dialect 的头文件——这正是接口要解决的问题。
- trait 无法携带**数据相关**的行为。`TilingInterface::getIterationDomain` 需要读取 op 的实际 operand，trait 的静态方法拿不到实例状态。
- trait 的验证发生在 op 构造时（verifier），而接口方法在任意时刻被调用。两者生命周期不同。

所以最终的分工是：**能被静态断言、且不需要实例数据的东西用 trait；需要实例数据、且可能由第三方实现的东西用 interface**。`Pure` 同时用了两者，正好说明这条边界在实践中是连续的而不是二分的。

### 5.5 候选方案 E：只允许 op 自己声明实现（禁止外部模型）

**做法**：每个 op 想在 ODS 里写 `DeclareOpInterfaceMethods<MyOpInterface>` 才能实现接口，不提供 `attachInterface` 路径。

**否决理由与代价**：
- 这条方案下，"给 `func.call` 加一个新接口"必须改 `func` dialect 的源码。如果这个接口是下游项目定义的呢？下游就得 patch 上游。MLIR 的 `LLVM`、`SPIRV`、`GPU` 各自都有"给别的 dialect 的 op 挂接口"的需求（例如 `mlir/lib/Conversion/GPUToNVVM/LowerGpuOpsToNVVMOps.cpp:722` 给 `NVVMTargetAttr` 挂接口），禁掉外部模型等于把这些功能全部堵死。
- 编译期强制听起来更安全，但它的代价是"改一个接口就要重编所有实现者"。外部模型把这条依赖切断：新增接口实现只影响一个 `.cpp`。

代价确实存在（漏实现只能运行期发现），所以 MLIR 用 `declarePromisedInterface`（`Interfaces.md:391`）补了一道加载期检查。这是"开放扩展 + 延迟校验"的典型组合：**开放是为了生态，校验是为了不让开放变成灾难**。

## 6. 可迁移到你自己项目的结论

1. **能力与类型分离**。把"这个对象能做什么"做成独立的方法表对象，注册在"类对象"（而非实例）上，你就得到了零实例开销的开放扩展。
2. **必须提供外部实现路径**。只允许在自己类里实现接口，等于禁止生态扩展。`ExternalModel` 的模板参数顺序（`<ModelT, OpT>`）是个好用的记忆锚点。
3. **区分"承诺"与"能力"**。`static_assert` 能查的用 trait，查不到的用 interface。混着用会得到两类失败（编译失败 / 运行期静默降级），必须让使用者能预判是哪一类。
4. **注册作用域绑到 context 而不是进程**。这让"同一份代码在不同编译流程里有不同能力"成为可能，测试也更好写。
5. **给接口方法默认实现**。接口演进时不用改所有实现者；代价是漏实现只能运行期发现，所以要用 `declarePromisedInterface` 这类机制在加载期补一道检查。

## 源码锚点

| 文件:行号 | 看什么 |
|---|---|
| **接口模板与查表** | |
| `mlir/include/mlir/Support/InterfaceSupport.h:69` | `Interface` 模板的五个模板参数 |
| `mlir/include/mlir/Support/InterfaceSupport.h:124` | `classof` 即一次接口查表 |
| `mlir/include/mlir/Support/InterfaceSupport.h:157` | `InterfaceMap` 排序数组定义 |
| `mlir/include/mlir/Support/InterfaceSupport.h:190` | `get<Types...>()` 预先构造所有 Model |
| `mlir/tools/mlir-tblgen/OpInterfacesGen.cpp:356` | 生成 `Model<ConcreteOp>` |
| `mlir/tools/mlir-tblgen/OpInterfacesGen.cpp:423` | 生成 `ExternalModel<Model, Op>` |
| **定义与注册** | |
| `mlir/cmake/modules/AddMLIR.cmake:175` | `add_mlir_interface` 展开成两组 tablegen |
| `mlir/include/mlir/IR/Interfaces.td:186` | `DeclareOpInterfaceMethods` ODS trait |
| `mlir/include/mlir/Interfaces/SideEffectInterfaces.td:27` | `MemoryEffectOpInterface` 声明 |
| `mlir/include/mlir/Interfaces/SideEffectInterfaces.td:147` | `Pure = TraitList<[AlwaysSpeculatable, NoMemoryEffect]>` |
| **Trait 体系** | |
| `mlir/include/mlir/IR/OpDefinition.h:379` | `TraitBase`，trait 体系的根 |
| `mlir/include/mlir/IR/OpDefinition.h:774` | `IsTerminator` 与 `NoTerminator` |
| `mlir/include/mlir/IR/OpDefinition.h:1569` | `hasTrait<Traits...>` 的编译期 TypeID 数组比较 |
| `mlir/include/mlir/IR/Operation.h:774` | 运行期 `hasTrait<T>()` |
| `mlir/include/mlir/IR/OperationSupport.h:296` | `OperationName::hasTrait` 的入口 |
| **仓内实例与消费点** | |
| `mlir/lib/Transforms/Utils/CSE.cpp:179` | `dyn_cast<MemoryEffectOpInterface>` 的真实用法 |
| `mlir/lib/Interfaces/CastInterfaces.cpp:83` | 仓内 `attachInterface` 实例 |
| `mlir/lib/Conversion/ArithToLLVM/ArithToLLVM.cpp:744` | DialectInterface 提供 conversion 钩子 |
| `mlir/include/mlir/IR/SymbolInterfaces.td:23` | `def Symbol : OpInterface<"SymbolOpInterface">`（名字不一致的实例） |
| **官方文档** | |
| `mlir/docs/Interfaces.md:299` | External Models 官方说明 |
| `mlir/docs/Interfaces.md:391` | `declarePromisedInterface` 与报错文本 |
