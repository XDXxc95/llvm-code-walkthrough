# 02 Operation 为中心的 IR 模型：一个容器装下所有方言

## 1. 一句话定位

**MLIR 用一个 1232 行的 `Operation` 类装下所有指令：名字 + 操作数数组 + 结果数组 + 属性/属性存储 + 区域 + 后继块 + location 全部塞进对象尾部的连续内存；类型安全则由外层 `Op<ConcreteType>` 的 CRTP 包装在编译期补回来。**

读完这篇你应该能回答：

1. 为什么 MLIR 不用 LLVM IR 那种"每条指令一个 C++ 子类"的模型？具体省掉了哪几处改动？
2. `Op<AddOp>` 里到底有什么？为什么它是"轻量值类型"而不是"对象本身"？
3. block 参数如何在没有 phi 的情况下完成 SSA 合并？改写成本比 phi 低在哪？
4. `Value` 的内部表示是什么？为什么 `IntegerAttr::get(ctx, 42)` 两次调用返回同一个对象？
5. `Operation::create` 和 `OpBuilder::create<>` 的参数顺序陷阱在哪？

前置：`mlir/01` 第 3 节的概念地图。方言定义机制在 `mlir/03`。

---

## 2. 架构图

### 2.1 类关系：两种"包装"叠在一个裸容器上

```mermaid
flowchart TB
  subgraph handle["句柄层"]
    OPC["Op<ConcreteType><br/>CRTP 包装"]
    VAL["Value"]
    TY["Type"]
    ATTR["Attribute"]
    LOC["Location"]
  end
  subgraph storage["存储层"]
    OP["Operation"]
    TYS["TypeStorage"]
    ATS["AttributeStorage"]
  end
  subgraph valueimpl["值实现"]
    OPR["OpResultImpl"]
    BAI["BlockArgumentImpl"]
  end
  OPC --> OP
  VAL --> OPR
  VAL --> BAI
  TY --> TYS
  ATTR --> ATS
  LOC --> ATTR
  OP --> VAL
```

关键点：**`Op<...>` 和 `Value`/`Type`/`Attribute`/`Location` 都是"句柄"**，8 字节（或 16 字节含 kind 位），可以随便拷贝；真正的对象只有 `Operation` 和各类 storage。这解释了为什么 MLIR 的 API 到处都是 `SmallVector<Value>`：拷贝的是指针，不是对象。

### 2.2 Operation 的内存布局

```mermaid
flowchart LR
  H["Operation 对象头<br/>block* / location / numSuccs<br/>numRegions:23 / propsSize:8<br/>name / attrs"] --> A["OperandStorage<br/>（0 或 1 个）"]
  A --> B["OpProperties<br/>按 8 字节对齐的属性存储"]
  B --> C["BlockOperand[numSuccs]"]
  C --> D["Region[numRegions]"]
  D --> E["OpOperand[操作数总数]<br/>每个操作数 32 字节"]
```

这是一次 `malloc` 的连续分配（`llvm::TrailingObjects`），顺序由 `numTrailingObjects` 的声明顺序决定（`Operation.h:1119-1132`）。所以：

- **结果数量在创建时定死**，之后不能增减，因为结果数组紧跟在这块内存里（`OpResultImpl` 是定长数组，见 `Value.h:355`）。
- **操作数可以增减**，因为操作数在 `OperandStorage` 里可以重新分配（`Operation::insertOperands` / `eraseOperands`，`Operation.h:386-392`）。
- 区域数量也是 `const unsigned numRegions : 23`（`Operation.h:1082`），创建后不可变。

---

## 3. 关键抽象

### 3.1 Operation 是万能容器

`mlir/include/mlir/IR/Operation.h:84` 的声明（节选）：

```cpp
class alignas(8) Operation final
    : public llvm::ilist_node_with_parent<Operation, Block>,
      private llvm::TrailingObjects<Operation, detail::OperandStorage,
                                    detail::OpProperties, BlockOperand,
                                    Region, OpOperand> {
```

`final` 这个词是设计宣言：**不允许继承**。所有语义差异通过"数据 + 查表"表达，而不是虚函数。

字段清单（均为实测行号）：

| 数据 | 位置 | 说明 |
|---|---|---|
| `OperationName name` | `Operation.h:1098` | 驻留的名字 + 指向 op 信息的指针（含 TypeID） |
| `DictionaryAttr attrs` | `Operation.h:1101` | 可丢弃属性字典 |
| `Location location` | `Operation.h:1074` | 每个 op 自带，不塞进指令 |
| `Block *block` | `Operation.h:1070` | 所属 block |
| `const unsigned numSuccs` | `Operation.h:1081` | 后继块数量，定长 |
| `const unsigned numRegions : 23` | `Operation.h:1082` | 区域数量，23 位够用 |
| `unsigned char propertiesStorageSize : 8` | `Operation.h:1090` 附近 | 类型化属性的字节数，注释写明"always be rounded up to the next multiple of 8" |

**properties 是什么？** `mlir/docs/LangRef.md:778` 的定义：

> Properties are extra data members stored directly on an Operation class. They provide a way to store inherent attributes and other arbitrary data. … Properties can always be serialized to Attribute in order to be printed generically.

也就是说属性被分成两类：**inherent（固有的，属于这个 op 的语义，如 `arith.addi` 的 `overflowFlags`）** 存进类型化的 properties 区；**discardable（可丢弃的，如调试/注解）** 存进 `DictionaryAttr`。`Operation.h:27` 还有一个占位声明 `enum class OpProperties : char {};`，靠它做类型擦除。

### 3.2 为什么不用继承体系

**LLVM IR 的做法**：`Instruction` 是基类，`BinaryOperator`、`PHINode`、`CallBase`、`GetElementPtrInst`……几十个派生类。加一条指令要同步修改：

1. `llvm/lib/IR/AsmWriter.cpp` 的打印分支
2. `llvm/lib/AsmParser/LLParser.cpp` 的解析分支
3. `llvm/lib/IR/Verifier.cpp` 的验证分支
4. `llvm/lib/Bitcode/Writer/` 与 `Reader/` 的编码/解码
5. `llvm/include/llvm/IR/InstVisitor.h` 的所有 visitor 派生类
6. `llvm/lib/Transforms/Utils/CloneFunction.cpp` 的克隆逻辑

漏掉任何一处，要么编译失败（好情况），要么运行期崩溃/静默错误（坏情况）。而且位码格式是 ABI，第 4 项一改就要升版本。

**MLIR 的取舍**：只保留一个 `Operation`，语义由"名字 + 生成代码"提供。于是：

- 打印/解析：generic 形式由框架统一处理（第 4 节有实测），custom 形式由 `assemblyFormat` 生成。
- 验证：框架验证 SSA/区域/类型，op 自己的 `verify()` 由 ODS 从 `.td` 生成骨架，只填业务规则。
- 克隆：`Operation::clone()` 对任何 op 都一样（`OpDefinition.h:1728` 的 `ConcreteType clone()` 只是转发）。
- 序列化：bytecode 按"名字 + 槽位"通用编码，新 op 不需要改编码器。

代价也很明确：**每个 op 的 C++ 类都是生成出来的样板**，阅读时要在 `.td`、`.h.inc`、`.cpp.inc` 之间跳。

### 3.3 `Op<>` CRTP 包装

`mlir/include/mlir/IR/OpDefinition.h:1712`：

```cpp
template <typename ConcreteType, template <typename T> class... Traits>
class Op : public OpState, public Traits<ConcreteType>... {
```

它内部只有一个东西——从 `OpState` 继承来的 `Operation *state`。`OpDefinition.h:1715` 的 `using OpState::getOperation;` 把这个裸指针暴露出来。

于是有了清晰的边界：

- **值语义**：`arith::AddIOp` 是 8 字节，按值传，`op.getLhs()` 直接返回 `Value`。
- **类型检查**：`cast<arith::AddIOp>(op)` 走 `OpDefinition.h:1736` 的 `classof`，比较 `TypeID`，NDEBUG 下未注册时给出 `classof on '<name>' failed due to the operation not being registered`。
- **能力查询**：`OpDefinition.h:1721` 的 `hasTrait()` 是 `constexpr` 的，编译期就能断定某个包装是否有某 trait。
- **逃逸口**：`op->getAttr("foo")`、`op->getOperand(0)`、`op->getRegion(0)` 全都能拿到，因为 `operator->` 返回 `Operation*`。ODS 生成的 getter 只是语法糖，**任何时候都能绕过它**——这是排查"生成的 getter 行为和我想的不一样"时的必备知识。

### 3.4 Region / Block：block 参数代替 phi

`Region` 拥有一个 `Block` 链表（`Region.h:44` `using BlockListType = llvm::iplist<Block>;`，`Region.h:355` 成员 `blocks`）。`Region` 可以任意嵌套：`scf.if` 的两个 region、`func.func` 的 body、`builtin.module` 的 body 都是 `Region`。

**block 参数**：`Block::getArguments()`（`Block.h:111`）返回 `BlockArgListType`，每个元素是 `BlockArgument`——它和 `OpResult` 一样是 `Value`。

`mlir/docs/LangRef.md:353` 之后对 block 参数的定义只有一句关键话：它 "implicitly represent the passage of control-flow dependent values without the complex nuances of PHI nodes"。

`mlir/docs/Rationale/Rationale.md:170` 给了五条完整论证，摘前四条（原文）：

1. "LLVM PHI nodes always have to be kept at the top of a block, and transformations frequently have to manually skip over them. This is defined away with BB arguments."
2. "LLVM has a separate function Argument node. This is defined away with BB arguments, because the arguments to the entry block serve this purpose."
3. "Blocks of PHI nodes in LLVM execute atomically, which is surprising and super confusing … (very related to the 'lost copy' problem in SSA lowering literature.)"
4. "The entry list of PHI nodes in LLVM are unordered, and some blocks have thousands of predecessors (e.g. unwind blocks). This can cause long compile time problems because transformations have to linearly scan this list."

第 4 条是最工程化的一条：**phi 的前驱列表本质上是"按边索引的数组"，但 LLVM 用无序列表存**。MLIR 的做法是把"值"和"边"绑在一起——`^bb3(%2: i32)` 就是这个 block 的参数，第 N 个前驱传第 N 个参数，两边天然对齐，不需要按 block 反查。

改写成本对比：

| 操作 | LLVM IR | MLIR |
|---|---|---|
| 给某条边改传值 | 找到目标 block 的 phi，按前驱 block 定位那一项 | 改对应 `cf.br` 的操作数 |
| 拆分一个 block | 需要给所有 phi 补一项 | 新 block 直接带参数 |
| 复制一段控制流 | phi 项要重排（lost copy 问题） | 复制 block 时参数一起复制 |

第 4.5 节会看到：**这些优势在翻译成 LLVM IR 时必须还原成 phi**，所以它是"改写期友好"，不是"免掉 phi"。

### 3.5 Value 体系

`mlir/include/mlir/IR/Value.h:40` 的 `ValueImpl` 是公共实现，两个子类：`OpResultImpl`（`Value.h:355`）、`BlockArgumentImpl`（`Value.h:280`）。

种类编码在 `Value.h:45-59`：

```cpp
enum class Kind {
  // The first 6 bits are used to encode the result number.
  InlineOpResult = 0,
  // ...
  OutOfLineOpResult = 6,
  BlockArgument = 7,
};
```

**这里有个值得偷的设计**：`InlineOpResult = 0`，前 6 个 kind 值直接就是"内联结果序号"，所以 `class OpResult` 不存 `resultNumber` 字段——序号从 kind 位里读。只有序号 ≥ 6 的 op（多结果 op）才需要 `OutOfLineOpResult` 并额外分配存储（`Value.h:384` `struct InlineOpResult`）。

句柄本身（`Value.h:83`）：

```cpp
llvm::PointerIntPair<Type, 3, Kind> typeAndKind;
```

即 **Type 指针 + 3 bit 种类**。修改说明：任务书里猜测的"`PointerIntPair<ValueImpl*, 2>`"不成立，实际是把 `Type` 存在值句柄里，impl 指针由 `ValueImpl` 的自描述布局反推。

`use-list`：`ValueImpl` 继承 `IRObjectWithUseList<OpOperand>`（`Value.h:40`），每条 use 是一个 `OpOperand`（`Value.h:254` `class OpOperand : public IROperand<OpOperand, Value>`，基类在 `UseDefLists.h:127`）。`replaceAllUsesWith` 因此是 O(use 数) 的链表遍历，不需要扫描整个函数。

### 3.6 Attribute / Type 的存储与唯一化

三个 storage 基类：`AttributeStorage`（`AttributeSupport.h:169`）、`TypeStorage`（`TypeSupport.h:166`），都继承 `StorageUniquer::BaseStorage`（`Support/StorageUniquer.h:82`）。

`MLIRContext` 拥有所有 storage，**且不释放单个对象**——对象存活到 context 销毁。换来两个性质：

1. **不可变**。没有任何 API 能改一个已存在的 `IntegerAttr` 的值。
2. **唯一化**。相同内容的 storage 只分配一次，`Attribute`/`Type` 的 `==` 是指针比较，O(1)。

所以 `IntegerAttr::get(ctx, 42)` 两次调用返回同一个对象。这条在生成的类上就能看出来（`build-dbg/tools/mlir/include/mlir/IR/BuiltinAttributes.h.inc:797`）：

```cpp
class IntegerAttr
    : public ::mlir::Attribute::AttrBase<IntegerAttr, ::mlir::Attribute,
                                         detail::IntegerAttrStorage,
                                         ::mlir::TypedAttr::Trait> {
```

`AttrBase` → `StorageUserBase`（`StorageUniquerSupport.h:95`）提供了 `get`/`getChecked`，`get` 走 `StorageUniquer` 的哈希表，命中就返回已有指针。

代价：**storage 只增不减**，长期运行的进程里 context 会单调增长；这也是 MLIR 的 context 通常"一个编译任务一个"的原因。

### 3.7 Location：调试信息是一等公民

`mlir/include/mlir/IR/Location.h:76` 的 `Location` 只有一个成员：一个 `LocationAttr impl`。也就是说 **location 本身是 attribute**，因此也能唯一化、能被 op 存成 8 字节、能随便拷贝。

子类（`mlir/include/mlir/IR/BuiltinLocationAttributes.td`）：

| 类 | 定义位置 | 用途 |
|---|---|---|
| `CallSiteLoc` | `BuiltinLocationAttributes.td:30` | 内联后的调用栈 |
| `FileLineColRange` | `BuiltinLocationAttributes.td:66` | 源文件行列区间 |
| `FusedLoc` | `BuiltinLocationAttributes.td:161` | 把多个 location 合成一个 |
| `NameLoc` | `BuiltinLocationAttributes.td:201` | 具名（如变量名） |
| `OpaqueLoc` | `BuiltinLocationAttributes.td:239` | 外部系统的不透明位置 |
| `UnknownLoc` | `BuiltinLocationAttributes.td:315` | 未知 |

**为什么不塞进指令里（像 LLVM 的 `!dbg`）？** 因为 MLIR 要在 dialect 之间反复搬运 op：`linalg.matmul` 拆成三层循环后，新生成的 `scf.for` 是全新 op，它必须能继承原 op 的 location。location 是 op 的构造参数（`Operation::create(Location loc, ...)`，`Operation.h:92`），创建时就必须给；而 LLVM 的 `!dbg` 是事后 attach 的 metadata，克隆/新建指令时容易丢。

### 3.8 构建 API 与插入点

`OpBuilder`（`Builders.h:209`）的全部状态就是**一个插入点**（`Block *block` + `Block::iterator point`）。语义相关的 API：

| API | 位置 | 语义 |
|---|---|---|
| `setInsertionPoint(Block*, Block::iterator)` | `Builders.h:400` | 设置 block 内位置 |
| `setInsertionPoint(Operation*)` | `Builders.h:408` | 插到该 op **之前** |
| `setInsertionPointAfter(Operation*)` | `Builders.h:414` | 插到该 op **之后** |
| `setInsertionPointAfterValue(Value)` | `Builders.h:423` | 值是 block 参数时插到 block 开头 |
| `setInsertionPointToStart/End(Block*)` | `Builders.h:433` / `:438` | 两端 |
| `getInsertionBlock()` | `Builders.h:444` | 当前 block |

`ImplicitLocOpBuilder`（`Builders.h:632`）把 location 存成成员，于是 `create<Op>(args...)` 不用每次都传 loc。这是 MLIR 里最常用的便利类，也是"生成代码可读性"最容易被低估的一处。

**`Operation::create` 的参数顺序陷阱**。`Operation.h` 里有四个重载：

```cpp
static Operation *create(Location location, OperationName name,
                         TypeRange resultTypes, ValueRange operands,
                         NamedAttrList &&attributes, OpaqueProperties properties,
                         BlockRange successors, unsigned numRegions);      // :92
static Operation *create(Location location, OperationName name,
                         TypeRange resultTypes, ValueRange operands,
                         DictionaryAttr attributes, OpaqueProperties properties,
                         BlockRange successors, unsigned numRegions);      // :99
static Operation *create(const OperationState &state);                     // :105
static Operation *create(Location location, OperationName name,
                         TypeRange resultTypes, ValueRange operands = {},
                         BlockRange successors = {},
                         RegionRange regions = {});                        // :108
```

三个坑：

1. **`resultTypes` 在 `operands` 前面**，而 `OpBuilder::create<Op>` 的常见形式是 `create<Op>(loc, operands...)`——顺序相反，切到裸 `Operation::create` 时极易写反，且两者都是 `TypeRange`/`ValueRange`，编译期不报错（都是 range，隐式构造）。
2. **`numRegions` 必须传**，且创建后不可变（`Operation.h:1082`）；用 `RegionRange` 的重载时区域内容要从外面搬进去。
3. **`NamedAttrList&&` 与 `DictionaryAttr` 两个重载**：前者会 unique 一次，后者假定你已经 unique 过。批量创建时用错会重复哈希。

### 3.9 一个 op 从创建到验证的闭环

完整闭环是：`OpBuilder::create<Op>` → 生成代码调用 `Operation::create` → 打印 → 重新解析 → 验证。第 4 节给实测。

---

## 4. 一次真实执行路径

### 4.1 打印：同一份 IR 的两种面孔

```bash
build-dbg/bin/mlir-opt --mlir-print-op-generic _scratch/toy1.mlir
```

真实输出（节选）：

```mlir
"builtin.module"() ({
  "func.func"() <{function_type = (i32, i32) -> i32, sym_name = "clamp_add"}> ({
  ^bb0(%arg0: i32, %arg1: i32):
    %0 = "arith.constant"() <{value = 0 : i32}> : () -> i32
    %1 = "arith.addi"(%arg0, %arg1) <{overflowFlags = #arith.overflow<none>}> : (i32, i32) -> i32
    %2 = "arith.cmpi"(%1, %0) <{predicate = 2 : i64}> : (i32, i32) -> i1
    %3 = "scf.if"(%2) ({
      %4 = "arith.constant"() <{value = 0 : i32}> : () -> i32
      "scf.yield"(%4) : (i32) -> ()
    }, {
      "scf.yield"(%1) : (i32) -> ()
    }) : (i1) -> i32
    "func.return"(%3) : (i32) -> ()
  }) : () -> ()
}) : () -> ()
```

三个观察，全是设计决定的：

1. **所有 op 长得一样**：`"名字"(操作数) <{properties}> : (操作数类型) -> (结果类型)`。这就是"万能容器"的字面形态，也是 `Operation` 里没有虚函数却什么都能表达的原因。
2. **`<{...}>` 是 properties，`{...}` 才是 `DictionaryAttr`**。看 `arith.addi` 的 `overflowFlags` 落在尖括号里——它是 inherent attribute（`mlir/03` 会看到它来自 `.td` 里的 `DefaultValuedAttr<Arith_IntegerOverflowAttr, "::mlir::arith::IntegerOverflowFlags::none">`）。
3. **区域是 `({...})`**，`scf.if` 的两个 region 直接内联。`Region` 的嵌套能力在这里是可见的。

### 4.2 解析失败一：未注册的方言

`_scratch/bad1.mlir`：

```mlir
func.func @f() {
  "foo.bar"() : () -> ()
  return
}
```

```bash
build-dbg/bin/mlir-opt _scratch/bad1.mlir
```

真实输出：

```text
bad1.mlir:2:12: error: operation being parsed with an unregistered dialect. If this is intended, please use -allow-unregistered-dialect with the MLIR tool used
```

注意这条错误来自**解析器**而不是验证器：名字 `foo` 没有任何 dialect 认领。这也说明 generic 语法本身不检查语义——它只要求"这个名字有人注册"。

### 4.3 解析失败二：verifier 的类型一致性

`_scratch/bad2.mlir`：

```mlir
func.func @g(%a: i32, %b: i64) -> i32 {
  %0 = arith.addi %a, %b : i32
  return %0 : i32
}
```

真实输出：

```text
bad2.mlir:2:23: error: use of value '%b' expects different type than prior uses: 'i32' vs 'i64'
  %0 = arith.addi %a, %b : i32
                      ^
bad2.mlir:1:23: note: prior use here
func.func @g(%a: i32, %b: i64) -> i32 {
                      ^
```

这是一条**框架级**验证（"同一个 SSA 值的所有使用必须同类型"），不是 `arith.addi` 自己的 verifier。两层验证的分工在这里非常清楚：核心保证 SSA 不变式，op 保证业务语义（比如 `arith.addi` 要求操作数与结果同类型，这条来自它继承的 `SameOperandsAndResultType` 类 trait，见 `mlir/03`）。

### 4.4 内存与生命周期的一次实测

`Operation::create` 里 `numRegions` 是 `const` 位域、结果数组在 trailing storage 里——这意味着**给一个已有 op 加结果是不可能的**。实际写 pattern 时的后果：`linalg.matmul` 拆成一层循环 + 一个 `linalg.generic` 时，必须新建 op，不能"给原 op 加一个结果"。这也是为什么 MLIR 的 pattern 几乎总是 `replaceOp` 而不是原地改。

### 4.5 边界：block 参数变回 phi

把 `mlir/01` 第 4.5 节的输出抄一遍关键三行：

```llvm-ir
7:  %8 = phi i32 [ %3, %6 ], [ 0, %5 ]
```

MLIR 侧的 `^bb3(%2: i32):  // 2 preds: ^bb1, ^bb2` + 两条 `cf.br ^bb3(x : i32)`，翻译后变成一条 phi 加两项。**结构信息完全没丢**，只是换了编码方式——这正是 Rationale 说的"定义掉 phi 的怪癖"，而不是"取消 SSA 合并"。

---

## 5. 为什么这样设计

### 5.1 候选方案 A：继承体系（LLVM IR 路线）

**被否决的做法**：`class AddOp : public BinaryOp : public Instruction`，用虚函数或 `classof` 分派。

**代价**：第 3.2 节的 6 处同步修改。更要命的是**下游无法扩展**：第三方不可能往 `llvm::Instruction` 里加子类并让 `AsmWriter` 认识它。MLIR 的核心诉求恰恰是"第三方 dialect 与内置平权"（`LangRef.md:249`），继承体系从第一天就堵死了这条路。

另一个隐性代价：**每个子类的对象大小不同**，`Instruction` 必须靠 `new` 单独分配，遍历时缓存局部性差。MLIR 的 `Operation` 是连续分配 + 尾部数组，遍历一个 block 就是遍历一块内存。

### 5.2 候选方案 B：用 JSON/YAML 描述 op，运行期解释

**被否决的做法**：op 的槽位定义放在外部文件里，运行时读进来建表。

**代价**：百万级 op 的编译过程里，每个 op 每次访问槽位都要哈希查表；且没有编译期类型安全（`op->getOperand(0)` 只能返回 `Value`，无法直接给 `arith::AddIOp::getLhs()` 那种具名 getter）。MLIR 的选择是**把表编译进代码**：ODS 在构建期生成具名 getter 和 builder（`mlir/03` 第 3.6 节有真实命令行），运行期零查表。

### 5.3 候选方案 C：模板特化做 op 分发

**被否决的做法**：`template <typename OpT> void visit(OpT op)` 全特化，靠编译器把每种 op 展开成独立代码。

**代价**：

- 编译时间随 op 数量线性甚至超线性增长（46 个 dialect、数千个 op，全特化会让每个 pass 的编译单元爆掉）。
- 无法处理"运行期才知道 op 名字"的场景（解析器、pipeline 解析、插件加载）。
- 跨编译单元无法工作：第三方 dialect 在另一个 `.so` 里，模板必须在头文件里可见。

MLIR 的选择是**运行期按 `TypeID` 查表 + 编译期 CRTP 找回类型安全**：`cast<OpT>` 是运行期检查，`OpT` 的方法调用是编译期绑定。两头的好处都要，代价是 `cast` 有分支。

### 5.4 候选方案 D：把 location 做成可选的 metadata 表

**被否决的做法**：像 LLVM 的 `!dbg`，op 不存 location，另建一张 `DenseMap<Operation*, Location>`。

**代价**：克隆/新建 op 时必须手动同步两张表，漏一处就丢调试信息；`Operation` 删除后表项要清；多线程下这张表是竞争点。MLIR 把 location 做成 op 的构造参数（`Operation.h:92`），**创建即绑定、不可缺失**（没有 location 时用 `UnknownLoc`），代价是每个 op 多 8 字节。

### 5.5 代价与坑清单

1. **`Op<>` 包装是"视图"**，不拥有 op。存 `arith::AddIOp` 成员变量跨 pass 使用是悬垂引用，正确做法是存 `Operation*` 或 `Value`。
2. **`classof` 依赖注册**。第三方 dialect 忘记 `MLIR_DECLARE_EXPLICIT_TYPE_ID` / 未注册时，`cast` 在 NDEBUG 下的报错信息是 "classof on '<name>' failed due to the operation not being registered"——看到这句先查注册，别查类型。
3. **properties 与 attributes 不是一回事**。`op->getAttr("overflowFlags")` 在 23.x 拿不到 properties 里的值（generic 打印的 `<{...}>` 说明了这一点）。需要走生成的 getter。
4. **结果数量不可变**导致 pattern 必须"新建+替换"，因此 `PatternRewriter` 的 `replaceOp` 是主要手段而不是原地改（详见 `mlir/04`）。

---

## 6. 可迁移到你自己项目的结论

1. **当"种类的数量"会无限增长时，不要用继承**。用一个带"名字 + 通用槽位"的容器，配一张由代码生成填充的表；类型安全在包装层用 CRTP 找回。
2. **把对象尾部做成变长数组**（trailing objects），一次分配装下所有槽位。代价是"定长部分创建后不可变"，收益是遍历的缓存局部性和零额外分配。
3. **句柄与对象分离**。句柄 8 字节可随意拷贝，对象由中心 context 拥有。你的 AST/图/配置树都可以照抄这个分工。
4. **不可变 + 唯一化 = 可用指针比较**。这是所有"需要把对象当缓存键"的系统最划算的一笔投资。
5. **把"必须存在"的元数据做成构造参数**（location 的教训）：可选元数据的最大问题是新建对象时忘了带。
6. **验证分层**：框架验证不变式（SSA、类型一致、区域合法性），扩展方只验证自己的业务规则。两层混在一起，第三方扩展就必然要改核心验证器。

## 源码锚点

| 文件:行号 | 看什么 |
|---|---|
| **Operation 容器与内存布局** | |
| `mlir/include/mlir/IR/Operation.h:84` | `Operation` 的 `final` + TrailingObjects 声明 |
| `mlir/include/mlir/IR/Operation.h:92` | 四个 `create` 重载与参数顺序 |
| `mlir/include/mlir/IR/Operation.h:1017` | `getOperandStorage()`：操作数存在尾部 |
| `mlir/include/mlir/IR/Operation.h:1070` | 私有成员区：block/location/numSuccs/numRegions/attrs |
| `mlir/include/mlir/IR/Operation.h:1119` | `numTrailingObjects`：尾部数组的布局顺序 |
| `mlir/include/mlir/IR/OpDefinition.h:1712` | `Op<>` CRTP：`class Op : public OpState, public Traits...` |
| `mlir/include/mlir/IR/OpDefinition.h:1736` | `classof` 与未注册时的报错路径 |
| **Value 体系（结果、参数、use 链）** | |
| `mlir/include/mlir/IR/Value.h:45` | `Kind` 枚举：前 6 个值编码内联结果序号 |
| `mlir/include/mlir/IR/Value.h:83` | `PointerIntPair<Type, 3, Kind>`：值句柄的真实布局 |
| `mlir/include/mlir/IR/Value.h:254` | `OpOperand`（use-list 的节点） |
| `mlir/include/mlir/IR/UseDefLists.h:127` | `IROperand` 基类：侵入式 use 链 |
| `mlir/include/mlir/IR/Block.h:111` | `getArguments()`：block 参数就是 `Value` |
| `mlir/include/mlir/IR/Region.h:44` | `llvm::iplist<Block>`：区域拥有 block 链表 |
| **存储与唯一化** | |
| `mlir/include/mlir/IR/AttributeSupport.h:169` | `AttributeStorage`：属性唯一化的存储基类 |
| `mlir/include/mlir/IR/TypeSupport.h:166` | `TypeStorage`：类型唯一化的存储基类 |
| `mlir/include/mlir/Support/StorageUniquer.h:82` | `StorageUniquer`：唯一化哈希表本体 |
| `mlir/include/mlir/IR/StorageUniquerSupport.h:95` | `StorageUserBase`：`get`/`getChecked` 的来源 |
| `mlir/include/mlir/IR/Location.h:76` | `Location` 只持有一个 `LocationAttr` |
| **Builder 与插入点** | |
| `mlir/include/mlir/IR/Builders.h:209` | `OpBuilder` 的全部状态就是一个插入点 |
| `mlir/include/mlir/IR/Builders.h:632` | `ImplicitLocOpBuilder`：省掉 loc 参数 |
| **官方文档** | |
| `mlir/docs/Rationale/Rationale.md:170` | block 参数优于 phi 的五条论证 |
| `mlir/docs/LangRef.md:778` | Properties 与 Attributes 的分工 |
