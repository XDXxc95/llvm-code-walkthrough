# 03 Dialect 与 ODS：把"定义一门 IR"变成填表

## 1. 一句话定位

**Dialect 是 MLIR 的一等扩展单元（一组 op/type/attr 的命名空间 + 若干钩子函数），ODS（Operation Definition Specification）是描述 dialect 的 TableGen DSL；写完 `.td` 后由 `mlir-tblgen` 在构建期生成 C++ 类、parser、printer、verifier 和 builder。**

读完这篇你应该能回答：

1. `Dialect` 到底提供了什么？为什么注册机制是 `DialectRegistry` 而不是全局单例？
2. dialect 之间的依赖是怎么表达的？（提示：**不是** `Dialect::getDependentDialects` 这个虚函数）
3. 一个 op 的 `.td` 声明到可运行的 C++ 类，中间经过哪些文件？
4. `assemblyFormat` 能省掉多少代码？什么时候必须手写 parser/printer？
5. 照着 `mlir/examples/standalone` 新增一个 dialect，最少需要哪 8 步、哪些文件？

前置：`mlir/02` 第 3 节（Operation 容器与 `Op<>` CRTP）。Pass 与 Rewrite 见 `mlir/04`。

---

## 2. 架构图

### 2.1 抽象层级：dialect 不是"层次"，是"并列的语义包"

```mermaid
flowchart TB
  subgraph high["高层：结构化"]
    linalg["linalg"]
    tensor["tensor"]
    scf["scf / affine"]
  end
  subgraph mid["中层：显式内存"]
    memref["memref"]
    vector["vector"]
    cf["cf"]
    arith["arith"]
  end
  subgraph low["低层：目标相关"]
    llvm["llvm"]
    gpu["gpu / nvvm / spirv"]
    emitc["emitc / wasmssa"]
  end
  subgraph meta["横向：元编程方言"]
    transform["transform"]
    irdl["irdl / pdl"]
  end
  high --> mid
  mid --> low
  meta -.-> high
  meta -.-> mid
```

注意两点：

- **没有"核心方言"**。`arith` 和 `linalg` 地位平等，谁都可以定义 `addi` 这种名字（只是命名空间不同）。
- **`transform` / `irdl` / `pdl` 是横向的**：它们描述"如何变换"和"如何定义 dialect"本身，不属于任何一层。`--show-dialects` 里能看到它们与 `arith`、`llvm` 并列。

### 2.2 数据流：`.td` 怎么变成可执行的 C++

```mermaid
flowchart LR
  td["ArithOps.td<br/>（声明）"] --> tg["mlir-tblgen"]
  tg --> h["ArithOps.h.inc<br/>-gen-op-decls"]
  tg --> c["ArithOps.cpp.inc<br/>-gen-op-defs"]
  tg --> dh["ArithOpsDialect.h.inc<br/>-gen-dialect-decls"]
  h --> hdr["ArithOps.h<br/>#include"]
  c --> src["ArithOps.cpp<br/>#include"]
  dh --> dsrc["ArithDialect.cpp<br/>#include"]
  hdr --> lib["libMLIRArithDialect.a"]
  src --> lib
  dsrc --> lib
  lib --> opt["mlir-opt"]
```

这张图解释了一个初学 MLIR 时最常见的困惑："我明明只写了一个 `.td`，为什么 `#include "ArithOps.h.inc"` 出现在三个地方？"——因为**声明、定义、方言注册**是三份独立的生成物，分别被三个不同的 `.cpp`/`.h` 吃进去。

---

## 3. 关键抽象

### 3.1 `Dialect`：命名空间 + 一组虚钩子

#### 3.1.1 基类与钩子表

`mlir/include/mlir/IR/Dialect.h:38`：

```cpp
class Dialect {
public:
  virtual ~Dialect();
  MLIRContext *getContext() const;            // :52
  StringRef getNamespace() const;             // :54
  TypeID getTypeID() const;                   // :61
  virtual bool allowsUnknownOperations() const;
  virtual bool allowsUnknownTypes() const;
```

虚函数清单（全部实测行号）：

| 钩子 | 行号 | 谁需要它 |
|---|---|---|
| `getCanonicalizationPatterns` | `Dialect.h:74` | 方言级的通用化简（不挂在单个 op 上） |
| `materializeConstant` | `Dialect.h:83` | 让别的方言的常量能落到本方言（`arith` 实现了它） |
| `parseAttribute` / `printAttribute` | `Dialect.h:94` / `:99` | 自定义属性语法 |
| `parseType` / `printType` | `Dialect.h:104` / `:107` | 自定义类型语法 |
| `verifyRegionArgAttribute` | `Dialect.h:132` | 区域参数的方言专属校验 |
| `verifyRegionResultAttribute` | `Dialect.h:141` | 区域结果的方言专属校验 |
| `verifyOperationAttribute` | `Dialect.h:148` | op 上携带的本方言属性的校验 |
| `getRegisteredInterfaceForOp` | `Dialect.h:180` | 动态接口注册（插件场景） |

#### 3.1.2 `initialize()` 是生成出来的普通成员函数

**注意 `initialize()` 不在这张表里**。它是一个由 TableGen 生成到 dialect 头里的普通成员函数，不是虚函数——因为 dialect 的具体类本身也是生成的，没必要虚。生成物 `ArithOpsDialect.h.inc:32-35` 实测：

```cpp
class ArithDialect : public ::mlir::Dialect {
  explicit ArithDialect(::mlir::MLIRContext *context);
  void initialize();
  friend class ::mlir::MLIRContext;
```

`initialize()` 的典型实现（`mlir/lib/Dialect/Arith/IR/ArithDialect.cpp:42` 起）：

```cpp
void arith::ArithDialect::initialize() {
  addOperations<
#define GET_OP_LIST
#include "mlir/Dialect/Arith/IR/ArithOps.cpp.inc"
      >();
  addAttributes<
#define GET_ATTRDEF_LIST
#include "mlir/Dialect/Arith/IR/ArithOpsAttributes.cpp.inc"
      >();
  addInterfaces<ArithInlinerInterface>();
  // ...declarePromisedInterface 若干
}
```

`addOperations` / `addAttributes` / `addTypes` / `addInterfaces` / `declarePromisedInterface` 是 `Dialect` 的 protected 成员（`Dialect.h:277` 附近起）。这就是"注册一个 op"的全部动作——把生成出来的类名列表交给基类，基类填进以 `OperationName` 为键的表里。

### 3.2 `DialectRegistry`：为什么不是全局单例

`mlir/include/mlir/IR/DialectRegistry.h:150` 的 `DialectRegistry` 内部只是一张表（`:151`）：

```cpp
using MapTy = std::map<std::string,
                       std::pair<TypeID, DialectAllocatorFunction>, std::less<>>;
```

注册动作（`DialectRegistry.h:163`）：

```cpp
template <typename ConcreteDialect>
void insert() {
  insert(TypeID::get<ConcreteDialect>(),
         ConcreteDialect::getDialectNamespace(),
         static_cast<DialectAllocatorFunction>(([](MLIRContext *ctx) {
           // Just allocate the dialect, the context
           // takes ownership of it.
           return ctx->getOrLoadDialect<ConcreteDialect>();
         })));
}
```

三个设计后果，逐条对应"为什么不用单例"：

1. **registry 存的是构造函数（allocator），不是 dialect 实例**。真正的实例由 `MLIRContext` 拥有。于是"注册"和"加载"是两个阶段，加载是**懒的**：`MLIRContext::getOrLoadDialect<T>()`（`MLIRContext.h:100`）第一次被调用时才跑 allocator。
2. **多 context 天然隔离**。一个进程里可以有两个 `MLIRContext`，各自加载不同 dialect 集合（比如一个跑 `linalg` 一个只跑 `llvm`）。全局单例做不到这点。
3. **多线程安全**。`DialectRegistry` 可以拷贝——不，**拷贝被显式删除了**（`DialectRegistry.h:157-158` 两个 `= delete`），move 才是默认的（`:159-160`）。所以正确用法是"构造一份然后 move 进 context"或"每个线程构造自己的 registry"。加载发生在 context 内部并加锁。这直接服务于 `Rationale.md:1033` 的 "Multithreading the compiler" 一节的目标。

`insert<A, B, C>()` 有变参版本（`DialectRegistry.h:173`），所以 `mlir-opt.cpp:331` 一行 `registerAllDialects(registry);` 就注册了几十个方言。

### 3.3 dialect 依赖：真实机制，不是那个同名虚函数

这是一个**极容易写错**的点。23.1.7 里确实存在 `virtual void getDependentDialects(DialectRegistry &registry) const`，但它在 **`mlir/include/mlir/Pass/Pass.h:72`**（还有 `PassManager.h:159`）——那是 **Pass** 的钩子，不是 `Dialect` 的。

dialect 之间的依赖写在 `.td` 里（`mlir/include/mlir/IR/DialectBase.td:35`）：

```td
// A list of dialects this dialect will load on construction as dependencies.
list<string> dependentDialects = [];
```

由 `mlir/tools/mlir-tblgen/DialectGen.cpp:367` 展开，套用的模板是（`DialectGen.cpp:127-128`）：

```cpp
dialectRegistrationTemplate = "getContext()->loadDialect<{0}>();";
```

生成的代码被插进 dialect 构造函数的函数体（`DialectGen.cpp:332-340` 的 `dialectConstructorStr`），位置在 `initialize();` **之前**。于是生成物 `ArithOpsDialect.cpp.inc` 里构造函数大致是：

```cpp
ArithDialect::ArithDialect(MLIRContext *context)
    : Dialect(getDialectNamespace(), context, TypeID::get<ArithDialect>()) {
  initialize();
}
```

如果 `Arith_Dialect` 声明了 `dependentDialects = ["Builtin_Dialect"]`，上面会多一行 `getContext()->loadDialect<BuiltinDialect>();`。

**为什么不能懒到用的时候再加载？** 因为 op 的验证/打印依赖类型和属性的注册（比如 `arith` 的属性要用 `builtin` 的 `IntegerType`）。构造函数里先 load、后 `initialize()`，顺序不能反。

### 3.4 ODS 的四个"值层次"

ODS 不是"一个 op 描述语言"，它有四类顶层定义，对应 MLIR 的四种扩展点：

| 层次 | TableGen 基类 | 定义位置 | 生成物 |
|---|---|---|---|
| Operation | `class Op<Dialect, mnemonic, traits>` | `OpBase.td:335` | `-gen-op-decls` / `-gen-op-defs` |
| Trait（语义标记） | `class NativeTrait` / `class ParamNativeTrait` / `class PredTrait` | `Traits.td:37` / `:52` / `:63` | 无独立生成物，内联进 op 的类 |
| Attr / Type | `class AttrOrTypeDef<valueType, name, traits, ...>` | `AttrTypeBase.td:159` | `-gen-attrdef-decls` / `-gen-attrdef-defs` / `-gen-typedef-*` |
| Interface（能力） | `class Interface` / `class OpInterface` | `Interfaces.td:99` / `:148` | `-gen-op-interface-decls` / `-defs` |

`class Op` 的完整字段在 `OpBase.td:335-400`，关键几个：`opName = mnemonic`、`cppNamespace = dialect.cppNamespace`、`arguments = (ins)`、`results = (outs)`、`regions = (region)`、`successors = (successor)`、`builders = ?`、`skipDefaultBuilders`、`assemblyFormat`、`hasCustomAssemblyFormat`。

**Trait 是什么？** 它不是继承来的行为，而是**一个编译期可查询的标记 + 一段可选的验证/代码注入**。例如 `Pure` 的定义（`mlir/include/mlir/Interfaces/SideEffectInterfaces.td:147`）：

```td
def Pure : TraitList<[AlwaysSpeculatable, NoMemoryEffect]>;
```

就一行，把两个 trait 打包。但"打包"展开成什么样，值得看一眼。生成物 `build-dbg/tools/mlir/include/mlir/Dialect/Arith/IR/ArithOps.h.inc:1676`（`AddIOp` 的类头）里，这一行贡献了三个 C++ 基类：

```text
::mlir::ConditionallySpeculatable::Trait, ::mlir::OpTrait::AlwaysSpeculatableImplTrait,
::mlir::MemoryEffectOpInterface::Trait
```

注意**没有** `OpTrait::NoMemoryEffect` 这个"纯标记"——MLIR 23 里 memory effect 的 trait 被建模成**接口 trait**：`SideEffectInterfaces.td:43` 的 `class MemoryEffects<list<MemoryEffect> effects = []>` 继承 `SideEffectsTraitBase`（`SideEffectInterfaceBase.td:189`），而后者是 `OpInterfaceTrait<"">`（`Interfaces.td:39`）。所以查询不是 `hasTrait<OpTrait::NoMemoryEffect>()`，而是 `dyn_cast<MemoryEffectOpInterface>(op).hasNoEffect()`，或者 `hasTrait<MemoryEffectOpInterface::Trait>()`——它查的是"这个 op 注册过该接口的 Trait 基类"，接口实现由生成代码里的 `getEffects` 提供。DCE/CSE 能搬动 `arith.addi`，靠的就是这条接口 trait 查询结果为空。<br>另外注意 `Pure` 定义在 `Interfaces/` 而不是 `IR/` 下——**trait 常和接口住在同一个 `.td` 里**，因为它们描述的是同一件事的两面（"能不能重排" / "怎么查询能不能重排"）。

### 3.5 真实 `.td` 片段

#### 3.5.1 方言公共基类

`mlir/include/mlir/Dialect/Arith/IR/ArithOps.td:33` 先定义方言内的公共基类：

```td
class Arith_Op<string mnemonic, list<Trait> traits = []> :
    Op<Arith_Dialect, mnemonic,
       traits # [DeclareOpInterfaceMethods<VectorUnrollOpInterface>,
                 NoMemoryEffect] # ElementwiseMappable.traits>;
```

注意第一行：`Op<Arith_Dialect, mnemonic, ...>`——**第一个参数是方言定义**，不是 `"arith.addi"` 这样的字符串。旧版 MLIR 的写法 `Op<"arith.addi", [...]>` 在 23.x 已经不成立。

#### 3.5.2 具体 op 与参数形态

再看一个具体的 op（`ArithOps.td:271`）：

```td
def Arith_AddIOp : Arith_IntBinaryOpWithOverflowFlags<"addi",
        [Commutative,
         DeclareOpInterfaceMethods<InferIntDivisibilityOpInterface>]> {
  let summary = "integer addition operation";
  let description = [{ ... }];
  let hasFolder = 1;
  let hasCanonicalizer = 1;
}
```

`arguments` / `results` / `assemblyFormat` 都继承自 `Arith_IntBinaryOpWithOverflowFlags`，后者（同文件）是真正有信息量的地方：

```td
class Arith_IntBinaryOpWithOverflowFlags<string mnemonic, list<Trait> traits = []> :
    Arith_BinaryOp<mnemonic, traits #
      [Pure, DeclareOpInterfaceMethods<InferIntRangeInterface, ["inferResultRanges"]>,
       DeclareOpInterfaceMethods<ArithIntegerOverflowFlagsInterface>]>,
    Arguments<(ins Arith_SignlessIntegerOrIndexLike:$lhs, Arith_SignlessIntegerOrIndexLike:$rhs,
      DefaultValuedAttr<
        Arith_IntegerOverflowAttr,
        "::mlir::arith::IntegerOverflowFlags::none">:$overflowFlags)>,
    Results<(outs Arith_SignlessIntegerOrIndexLike:$result)> {

  let assemblyFormat = [{ $lhs `,` $rhs (`overflow` `` $overflowFlags^)?
                          attr-dict `:` type($result) }];
}
```

三件事一次说清：

1. `$lhs` / `$rhs` / `$result` 是**操作数/结果的名字**，会变成 C++ 里 `getLhs()` / `getRhs()` / `getResult()`。
2. `$overflowFlags` 是**属性**，`DefaultValuedAttr<..., "none">` 意味着它默认 `none`，且生成 `getOverflowFlags()` 返回强类型枚举。
3. `assemblyFormat` 里 `(...)?` 是可选的语法组，`$overflowFlags^` 里的 `^` 表示"这个组出现与否由该变量是否非默认决定"。**解析器和打印器都由此生成**，一行手写代码都不需要。

### 3.6 `mlir-tblgen` 生成物与真实命令行

`mlir-tblgen --help` 实测的主要 generator：

| 选项 | 生成什么 |
|---|---|
| `-gen-op-decls` | op 类声明（`XxxOps.h.inc`） |
| `-gen-op-defs` | op 类定义、`getOperationName`、verifier 骨架、builder（`XxxOps.cpp.inc`） |
| `-gen-op-doc` | 文档表格（`mlir/docs/Dialects/*.md` 的来源） |
| `-gen-dialect-decls` / `-defs` | dialect 类声明/定义（`XxxOpsDialect.h.inc` / `.cpp.inc`） |
| `-gen-attrdef-decls` / `-defs` | 属性类 |
| `-gen-typedef-decls` / `-defs` | 类型类 |
| `-gen-enum-decls` / `-defs` | 枚举（`arith.overflow` 就是枚举属性） |
| `-gen-op-interface-decls` / `-defs` | 接口类 |
| `-gen-attr-interface-decls` / `-defs` | 属性接口 |
| `-gen-bytecode` | bytecode 的 dialect 编码表 |
| `-gen-llvmir-conversions` | LLVM IR 互转声明（`llvm` 方言用） |
| `-gen-directive-decl` | 汇编指令（`OpAsmDialectInterface` 的别名/资源） |

一条**真实**命令行（`build-dbg/build.ninja:48802`，直接从构建系统里抄出来的）：

```bash
cd build-dbg/tools/mlir/include/mlir/Dialect/Arith/IR && \
mlir-tblgen -gen-op-decls \
  -I../../../../../../../mlir/include/mlir/Dialect/Arith/IR \
  -I../../../../../../../build-dbg/tools/mlir/include \
  -I../../../../../../../mlir/include \
  -I../../../../../../../build-dbg/include \
  -I../../../../../../../llvm/include \
  ../../../../../../../mlir/include/mlir/Dialect/Arith/IR/ArithOps.td \
  --write-if-changed -o ArithOps.h.inc -d ArithOps.h.inc.d
```

命令行里值得注意的三点：

- **`-I` 有五层**：方言自己的 include 目录、生成头目录、源码 include、构建 include、LLVM include。少一层就报"找不到 OpBase.td"。
- **`--write-if-changed`**：这决定了增量构建的行为——内容没变就不改时间戳，避免无谓的重新编译。这也是 ODS 值得用在大型项目里的一个实际理由。
- **`-d ArithOps.h.inc.d`**：生成 depfile，让构建系统知道"这个 `.inc` 依赖 `ArithOps.td` 和它 include 的所有 `.td`"。

实测 `build-dbg/tools/mlir/include/mlir/Dialect/Arith/IR/` 下由这一个 `ArithOps.td` 生成的产物有 **6 组、每组三件**（`.h.inc` / `.cpp.inc` / `.d`）：`ArithOps`、`ArithOpsAttributes`、`ArithOpsDialect`、`ArithOpsEnums`、`ArithOpsInterfaces`、`ArithOpsTypes`（`ls *.h.inc | wc -l` 得 6）。这正是 2.2 那张图里"一个 `.td` 出多个 `.inc`"的实证，也说明 `.td` 里 `def` 的四类顶层定义各自有独立生成物。

### 3.7 `assemblyFormat` 与手写 parser

`mlir/docs/DefiningDialects/Operations.md:719` 是 `### Declarative Assembly Format` 一节，`:664` 是 `### Custom parser and printer methods`。两者的分界在实践里很清楚：

| 场景 | 用哪个 |
|---|---|
| 语法是"操作数 + 属性 + `:` + 类型"的线性组合 | `assemblyFormat` |
| 需要可选语法组、关键字、优先级括号 | `assemblyFormat`（`(...)?`、`` `kw` ``、`$x^`） |
| 打印时要根据远端的另一个 op 决定语法 | 手写 printer |
| 解析时需要向前看多个 token 才能确定形态 | 手写 parser |
| 需要注册 SSA 名称别名（如 `linalg.generic` 的 `%arg0` 提示） | 手写 + `OpAsmDialectInterface`（`Assembly.md:31`） |

`hasCustomAssemblyFormat` 置 1 后，`assemblyFormat` 必须为空（否则 tblgen 报错），且你要自己实现 `parse` / `print` 两个静态函数。

**手写的代价**：一个 op 大约 60–150 行 parser + 40–80 行 printer，且必须严格对称（否则 round-trip 测试必挂）。MLIR 的测试基础设施（`mlir/test/` 下的 `*.mlir` round-trip）会立刻抓出不对称。所以除非语法真有非局部性，一律用 `assemblyFormat`。

### 3.8 内置 dialect 全景

`build-dbg/bin/mlir-opt --show-dialects` 实测输出（50 个，其中 `test`、`test_dyn`、`test_irdl_to_cpp` 三个是测试方言）：

```text
acc, affine, amdgpu, arith, arm_neon, arm_sme, arm_sve, async, bufferization,
builtin, cf, complex, dlti, emitc, func, gpu, index, irdl, linalg, llvm, math,
memref, ml_program, mpi, nvgpu, nvvm, omp, pdl, pdl_interp, ptr, quant, rocdl,
scf, shape, shard, smt, sparse_tensor, spirv, tensor, test, test_dyn,
test_irdl_to_cpp, tosa, transform, ub, vector, wasmssa, x86, xegpu, xevm
```

**50 与 46 两个数字都对，口径不同**：50 是 `--show-dialects` 的注册表口径（含 `test`/`test_dyn`/`test_irdl_to_cpp` 三个测试方言，以及不在 `Dialect/` 下的 `builtin`）；46 是 `ls -d mlir/lib/Dialect/*/ | wc -l` 的目录口径，其中还混着一个不是方言的 `utils/`，而且目录名与命名空间常常不同（`controlflow`→`cf`、`llvmir`→`llvm`、`armneon`→`arm_neon`、`openmp`→`omp`）。本节后续用命名空间说话。

常用方言定位（目录为 `mlir/include/mlir/Dialect/<目录>/`，命名空间由生成的 `getDialectNamespace()` 实测）：

| 命名空间 | 目录 | 一句话定位 |
|---|---|---|
| `builtin` | `IR/`（无独立目录） | 基础设施方言：`module`、`unrealized_conversion_cast`、基础类型与属性 |
| `func` | `Func/` | 函数与调用（`func.func`、`func.call`） |
| `arith` | `Arith/` | 标量算术与比较（`addi`、`cmpi`、`select`），含溢出标志 |
| `cf` | `ControlFlow/` | 底层控制流（`cf.br`、`cf.cond_br`）——**目录名与命名空间不同** |
| `scf` | `SCF/` | 结构化控制流（`scf.if`、`scf.for`、`scf.while`），带区域 |
| `affine` | `Affine/` | 仿射循环与 affine 表达式，供多面体优化 |
| `linalg` | `Linalg/` | 结构化线性代数（`matmul`、`generic`），tiling/fusion 的主战场 |
| `tensor` | `Tensor/` | 不可变张量值语义（`tensor.empty`、`tensor.extract`） |
| `memref` | `MemRef/` | 显式内存缓冲（`memref.alloc`、`memref.load/store`） |
| `vector` | `Vector/` | 固定长度 SIMD 向量（`vector.transfer_read`） |
| `math` | `Math/` | 超越函数（`math.exp`、`math.sqrt`） |
| `complex` | `Complex/` | 复数标量与向量 |
| `llvm` | `LLVMIR/` | LLVM 方言（`llvm.add`、`llvm.call`）——**目录名与命名空间不同** |
| `gpu` | `GPU/` | GPU 抽象（`gpu.launch`、`gpu.thread_id`） |
| `spirv` | `SPIRV/` | SPIR-V 方言（可直接序列化成 SPIR-V 二进制） |
| `emitc` | `EmitC/` | 生成 C/C++ 源码而非机器码 |
| `transform` | `Transform/` | 用 IR 描述"变换脚本"，控制 pass 的顺序与参数 |
| `bufferization` | `Bufferization/` | tensor→memref 的转换接口（`to_tensor`/`to_buffer`） |
| `tosa` | `Tosa/` | 张量算子集（TOSA 标准），ML 前端常见入口 |
| `irdl` | `IRDL/` | "用 MLIR 定义 MLIR dialect"，运行期定义 op |

两个直接可用的观察：

1. **目录名 ≠ 命名空间**：`ControlFlow`→`cf`、`LLVMIR`→`llvm`、`Tosa`→`tosa`。读源码时按命名空间 grep，不要按目录名猜。
2. **`builtin` 不在 `Dialect/` 下**，它的源文件直接在 `mlir/include/mlir/IR/Builtin*.td`（`BuiltinOps.td`、`BuiltinAttributes.td`、`BuiltinTypes.td`、`BuiltinLocationAttributes.td`）。因为核心 IR 必须能用它，不能反过来依赖 `Dialect/`。

### 3.9 新增 dialect 的最小闭环（照 `mlir/examples/standalone`）

#### 3.9.1 真实文件树

真实文件树（实测 `ls -R`，省略 python 绑定）：

```text
mlir/examples/standalone/
├── CMakeLists.txt
├── include/CMakeLists.txt
├── include/Standalone-c/Dialects.h
├── include/Standalone/{CMakeLists.txt,StandaloneDialect.h,StandaloneDialect.td,
│                        StandaloneOps.h,StandaloneOps.td,StandaloneTypes.h,
│                       StandaloneTypes.td,StandalonePasses.h,StandalonePasses.td}
├── lib/CMakeLists.txt
├── lib/CAPI/{CMakeLists.txt,Dialects.cpp}
├── lib/Standalone/{CMakeLists.txt,StandaloneDialect.cpp,StandaloneOps.cpp,
│                   StandaloneTypes.cpp,StandalonePasses.cpp}
├── standalone-opt/{CMakeLists.txt,standalone-opt.cpp}
├── standalone-plugin/{CMakeLists.txt,standalone-plugin.cpp}
├── standalone-translate/{CMakeLists.txt,standalone-translate.cpp}
└── test/Standalone/{dummy.mlir,standalone-opt.mlir,standalone-pass-plugin.mlir,
                    standalone-plugin.mlir,standalone-translate.mlir}
```

#### 3.9.2 八步清单

**8 步清单**：

1. **顶层 `CMakeLists.txt`**：`find_package(MLIR REQUIRED CONFIG)`，设 `MLIR_DIR`，`include_directories(${MLIR_INCLUDE_DIRS})`。
2. **`include/Standalone/StandaloneDialect.td`**：定义 `Dialect`。真实内容（`mlir/examples/standalone/include/Standalone/StandaloneDialect.td`）：

```td
def Standalone_Dialect : Dialect {
    let name = "standalone";
    let summary = "A standalone out-of-tree MLIR dialect.";
    let cppNamespace = "::mlir::standalone";
    let useDefaultTypePrinterParser = 1;
    let extraClassDeclaration = [{ void registerTypes(); }];
}

class Standalone_Op<string mnemonic, list<Trait> traits = []> :
        Op<Standalone_Dialect, mnemonic, traits>;
```

3. **`include/Standalone/StandaloneOps.td`**：写 op。真实内容（同目录）：

```td
def Standalone_FooOp : Standalone_Op<"foo", [Pure, SameOperandsAndResultType]> {
    let summary = "Illustrates how to define an operation.";
    let arguments = (ins I32:$input);
    let results = (outs I32:$res);
    let assemblyFormat = [{ $input attr-dict `:` type($input) }];
}
```

4. **`include/Standalone/CMakeLists.txt`**：三条宏就够（真实内容）：

```cmake
add_mlir_dialect(StandaloneOps standalone)
add_mlir_doc(StandaloneDialect StandaloneDialect Standalone/ -gen-dialect-doc)
add_mlir_doc(StandaloneOps StandaloneOps Standalone/ -gen-op-doc)
```

`add_mlir_dialect(<td 基名> <方言名>)` 会自动为这个 `.td` 生成 `-gen-op-decls/-defs`、`-gen-dialect-decls/-defs` 等一整套目标（`MLIRStandaloneOpsIncGen`）。

5. **`lib/Standalone/CMakeLists.txt`**：真实内容用 `add_mlir_dialect_library`：

```cmake
add_mlir_dialect_library(MLIRStandalone
        StandaloneTypes.cpp StandaloneDialect.cpp
        StandaloneOps.cpp StandalonePasses.cpp
        ADDITIONAL_HEADER_DIRS ${PROJECT_SOURCE_DIR}/include/Standalone
        DEPENDS MLIRStandaloneOpsIncGen MLIRStandalonePassesIncGen
        LINK_LIBS PUBLIC MLIRIR MLIRInferTypeOpInterface MLIRFuncDialect)
```

6. **`lib/Standalone/StandaloneDialect.cpp`**：实现 `initialize()`（真实行号 `:22-27`）：

```cpp
void StandaloneDialect::initialize() {
  addOperations<
#define GET_OP_LIST
#include "Standalone/StandaloneOps.cpp.inc"
      >();
  registerTypes();
}
```

7. **`standalone-opt/standalone-opt.cpp`**：注册方言并交给 `MlirOptMain`（真实行号 `:25-26`、`:34`）：

```cpp
mlir::DialectRegistry registry;
registry.insert<mlir::standalone::StandaloneDialect, /* ... */>();
// registry.registerAllDialects(registry);  // 需要内置方言时打开
return mlir::asMainReturnCode(
    mlir::MlirOptMain(argc, argv, "Standalone optimizer driver\n", registry));
```

8. **跑通**：`standalone-opt test/Standalone/standalone-opt.mlir`。工具名是 `standalone-opt` 而不是 `mlir-opt`——因为 `mlir-opt` 只认识内置方言，除非你把新方言编成插件（`standalone-plugin.cpp` 就是干这个的，用 `--load-dialect-plugin` 加载）。

#### 3.9.3 "注册"到底发生了什么

**"注册"到底发生了什么？** 第 7 步的 `registry.insert<T>()` 只把 allocator 塞进表（第 3.2 节）；第 8 步解析到 `standalone.foo` 时，`MLIRContext::getOrLoadDialect("standalone")` 触发 allocator → 构造 `StandaloneDialect` → `initialize()` → `addOperations` 把 op 信息填进 context 的表 → 解析器拿到 op 定义开始解析。

### 3.10 手写 vs ODS 对比

| 维度 | 全手写 | ODS |
|---|---|---|
| 一个简单 op 的代码量 | 约 200–300 行（类 + parser + printer + verifier + builder） | 10–20 行 `.td` |
| 语法改动的成本 | 改 parser 和 printer 两处，容易不对称 | 改 `assemblyFormat` 一行 |
| 错误信息 | 自己写 `op->emitError()`，位置和措辞靠自觉 | 框架统一格式（`file:line: error: ...`），自动带 location |
| 类型安全 | `getOperand(0)` 返回 `Value` | 生成 `getLhs()`，返回 `Value` 但有名字 |
| 增量构建 | 改一行重编一个 `.cpp` | 改 `.td` 触发 tblgen + 重编所有吃这个 `.inc` 的 `.cpp` |
| 调试难度 | 断点就在你写的代码里 | 要在 `.td` / `.h.inc` / `.cpp.inc` 之间跳 |
| 适合场景 | 语法高度非常规（如 `linalg.generic` 的 indexing maps） | 90% 的 op |

最后一行是这套机制真正的价值：**它把"90% 的样板"和"10% 的非常规语法"分开**，而不是逼你二选一。

---

## 4. 一次真实执行路径

从 `mlir-opt` 进程启动到 `arith.addi` 能被解析，完整调用链：

### 4.1 第 1 步：建 registry

入口 `mlir/tools/mlir-opt/mlir-opt.cpp:330-331`：

```cpp
DialectRegistry registry;
registerAllDialects(registry);
```

`registerAllDialects` 声明在 `mlir/include/mlir/InitAllDialects.h:22` 与 `:25`（两个重载：一个吃 `DialectRegistry&`，一个吃 `MLIRContext&`），实现在生成的 `mlir/lib/RegisterAllDialects.cpp` 里——它就是一长串 `registry.insert<...>()`。

### 4.2 第 2 步：insert 只存 allocator

`DialectRegistry.h:163` 的 `insert<T>()` 里真正干活的就一句：

```cpp
return ctx->getOrLoadDialect<ConcreteDialect>();
```

此刻**没有任何 dialect 被构造**。这一点可以用一个实验验证：`mlir-opt --help` 不加载任何方言，启动时间是毫秒级；而跑一个真实 `.mlir` 文件要几百毫秒——差别就在懒加载。

### 4.3 第 3 步：context 拿到 registry，首次解析时触发加载

懒加载的入口在 `MLIRContext.h:100`：

```cpp
template <typename T> T *getOrLoadDialect() {
  return static_cast<T *>(
      getOrLoadDialect(T::getDialectNamespace(), TypeID::get<T>(), [this]() {
        std::unique_ptr<T> dialect(new T(this));
        return dialect;
      }));
}
```

非模板版本 `getOrLoadDialect(StringRef name)` 在 `MLIRContext.h:136`，私有实现 `getOrLoadDialect(StringRef, TypeID, const DialectAllocatorFunction&)` 在 `:250`。按名字查找走的是 registry 里的 `std::map<std::string, ...>`。

### 4.4 第 4 步：构造函数 → `initialize()`

生成物 `ArithOpsDialect.cpp.inc` 里的构造函数与 §3.3 贴过的模板一字不差（模板本身在 `DialectGen.cpp:332` 的 `dialectConstructorStr`），这里不再重贴：先按 `dependentDialects` 逐个 `loadDialect<>()`，最后一行 `initialize();`。

### 4.5 第 5 步：`initialize()` 把 op 灌进表

`mlir/lib/Dialect/Arith/IR/ArithDialect.cpp:42` 的 `initialize()` 里，`addOperations<...>()` 遍历 `GET_OP_LIST`（由 `-gen-op-defs` 生成的一串 `::mlir::arith::AddIOp` 等类型名）。每个类型名进到 `Dialect::addOperations`（`Dialect.h:277`）就变成一次 `RegisteredOperationName::insert<T>(*this)`（`OperationSupport.h:705`）：构造 `Model<T>`（同一份 `Impl` 子类，`:554`），再把 `std::unique_ptr<OperationName::Impl>` 连同 `T::getAttributeNames()` 交给 `insert(impl, attrNames)`（`:710`），写进 context 的 op 名表。**没有任何 `AbstractOperation` 参与**——那个名字在 MLIR 23 的头文件里已经不存在。

### 4.6 第 6 步：解析器查表

解析到 `arith.addi` 时，`MLIRContext` 按名字查表，拿到 `RegisteredOperationName`（`RegisteredOperationName::lookup` 声明在 `OperationSupport.h:693`、实现在 `lib/IR/MLIRContext.cpp:962`）。它内部是 `OperationName::Impl*`（`OperationSupport.h:159`），注册期写定的东西全在这个对象里：`TypeID typeID`（`:185`）、`detail::InterfaceMap interfaceMap`（`:194`）、`ArrayRef<StringAttr> attributeNames`（`:199`）、`TypeID propertiesTypeID`（`:202`），以及**虚函数**形式的钩子 `getParseAssemblyFn`（`:128`）、`printAssembly`（`:131`）、`verifyInvariants`（`:132`）、`hasTrait`（`:127`）。解析器调用 `getParseAssemblyFn()` 拿到 `assemblyFormat` 生成的 `parse` 函数指针；verifier 走 `verifyInvariants`，其中 `AllTypesMatch` / `SameOperandsAndResultType` 这些 trait 在注册时就已编进 `Model<T>::hasTrait` 的比较数组。

这条链路解释了三个常见现象：

- **为什么 `mlir-opt` 报 "unregistered dialect" 而不是 "unknown op"**：查表发生在 dialect 层（第 3 步），方言没注册就根本到不了 op 查表。
- **为什么加 dialect 要重新编译**：`addOperations` 的列表是 `#include` 进来的，编译期定死。想运行期加，只能用 IRDL（第 5.3 节）或插件。
- **为什么 `getDependentDialects` 在 Pass 上**：pass 会创建 op，因此需要在**运行前**确保目标 dialect 已加载——这是 pass 的职责，不是 dialect 的。

---

## 5. 为什么这样设计

### 5.1 候选方案 A：全局单例 dialect 注册表

**被否决的做法**：`static std::map<std::string, Dialect*> g_dialects;`，`registerDialect()` 往里塞。

**代价**：

- **多 context 无法隔离**。MLIR 的一个核心用法是"一个进程里跑多个编译任务"（`mlir-opt` 的并行 pass、JIT 场景），每个任务可能需要不同方言集。单例下只能取并集，内存和启动时间都被拖累。
- **线程安全要靠全局锁**。`Rationale.md:1033` 的 "Multithreading the compiler" 明确把多线程编译作为目标；单例注册表会成为启动期的串行点。
- **测试互相污染**。单元测试里注册的假方言会泄漏到下一个测试。

`DialectRegistry` + context 拥有的方案把"注册表"变成**可拷贝的值**，每个 context 一份，代价是每个 context 要处理一次注册（几十次 map 插入，可忽略）。

### 5.2 候选方案 B：每个 op 手写 parser/printer/builder/verifier

**被否决的做法**：像 LLVM 早期那样，每个指令一个 `ParseXxx` / `PrintXxx` 函数。

**代价**（用第 3.10 节的表格量化）：一个简单 op 200–300 行样板 × 数千个 op，等于几十万行纯样板。而且 parser 和 printer 极易不对称——不对称的后果是 round-trip 测试挂掉，而 round-trip 是 MLIR 测试的基本盘。

ODS 的取舍是把这些工作挪到**构建期**：`.td` 是唯一真相源，`assemblyFormat` 同时生成解析和打印，天然对称。

### 5.3 候选方案 C：用外部数据文件描述 op（含 IRDL 这个"官方变体"）

**被否决的做法**：op 定义放 JSON/YAML，运行期读入建表。

**代价**：运行期查表、无编译期类型安全、无法内联生成 getter（同 `mlir/02` 5.2 节）。但 MLIR 自己保留了一个**受控的变体**：`irdl` 方言（`mlir/docs/Dialects/IRDL.md`，`--show-dialects` 里有 `irdl`），用 MLIR 自身的 op 来描述"一个新 dialect 长什么样"，运行期构建。

IRDL 的存在恰好反证了主路线的取舍：**它只用于快速原型和工具链实验**（`test_irdl_to_cpp` 这个方言就是把它转成 C++ 代码），生产路径仍然是"`.td` → tblgen → 编译期代码"。理由很实际：IRDL 定义的 op 没有 C++ 类，所有访问都退化成 `getOperand(i)` 字符串/序号操作，写 pass 时痛苦。

### 5.4 候选方案 D：靠虚函数做 trait/interface

**被否决的做法**：`class OpWithMemoryEffect { virtual bool hasSideEffect() = 0; }`，op 继承需要的虚基类。

**代价**：

- **菱形继承**。一个 op 可能同时是 `Pure`、`Commutative`、`SameOperandsAndResultType`、`Elementwise`——多重继承会立刻出现菱形。
- **vtable 膨胀**。每个 op 对象要带多个 vptr，而 `Operation` 的设计目标是"一块连续内存"（`mlir/02` 2.2 节）。
- **无法表达"能力查询"**。优化器要问的是 `hasTrait<X>()`，这是**编译期常量**；虚函数只能运行期问。
- **第三方无法加接口**。接口定义在核心，第三方想给已有 op 加能力只能改核心。

MLIR 的选择是：trait 用**空基类 + `constexpr` 查询**（`OpDefinition.h:1721` 的 `hasTrait`），interface 用**按 `TypeID` 查的概念表**（`Interfaces.td:99`）。两者都不占对象空间。代价是调试时看不到 vtable，得靠 `--mlir-print-op-generic` 或 `op->getName()` 反查。

### 5.5 代价与坑清单

1. **`.td` 的报错信息很差**。TableGen 的错误常常只给行号不给上下文，且模板参数错误会在生成代码里才炸。缓解手段是 `mlir-tblgen` 单跑（`Operations.md:1785` 的 "Run mlir-tblgen to see the generated content"）。
2. **增量构建的粒度高**。改 `StandaloneOps.td` 会重编所有 `#include` 了 `StandaloneOps.cpp.inc` 的翻译单元。`add_mlir_dialect` 已经把生成物拆得比较细（op/attr/type/enum/interface 分开），但一个 `.td` 里的 op 仍然共用一个 `.inc`。
3. **`assemblyFormat` 的表达力有边界**。需要非局部信息（比如"看后面那个 op 的类型"）时必须手写，而手写后 round-trip 对称性要自己保证。
4. **dialect 依赖容易漏**。忘了在 `.td` 的 `dependentDialects` 里声明依赖，症状是"单独跑没问题，组合跑报 unregistered type"，而且报错位置离原因很远。

---

## 6. 可迁移到你自己项目的结论

1. **把"扩展单元"做成命名空间 + 构造函数表**。不要用全局单例：注册表和实例分开，注册表可拷贝，实例由中心 context 拥有。这样多实例、多线程、测试隔离全都免费拿到。
2. **声明式定义 + 构建期代码生成，只在"样板占比 > 80%"时值得**。MLIR 的 op 定义确实 90% 是样板，所以 ODS 划算；如果你的扩展点每个都长得不一样，手写反而更快。
3. **生成物按用途拆分**。声明（`.h.inc`）、定义（`.cpp.inc`）、注册（`Dialect.cpp.inc`）分开，才能让"只改一个 op 的 verifier"不触发全量重编。
4. **能力（trait/interface）不要用继承表达**。用"编译期标记 + 运行期概念表"，对象里一个字节都不占。
5. **懒加载是启动时间的关键**。`mlir-opt --help` 和跑一个真实文件的启动时间差两个数量级，差别全在"注册只存 allocator，实例按需构造"。
6. **给"非常规语法"留一个逃生口**。`hasCustomAssemblyFormat` 的存在让 10% 的怪 op 不必扭曲整个声明式格式；任何 DSL 设计都该有这样一个口子。

## 源码锚点

| 文件:行号 | 看什么 |
|---|---|
| **`Dialect` 与注册机制** | |
| `mlir/include/mlir/IR/Dialect.h:38` | `Dialect` 基类：命名空间 + 全部虚钩子 |
| `mlir/include/mlir/IR/Dialect.h:277` | `addOperations<>()` 等注册 API 的起点 |
| `mlir/include/mlir/IR/DialectRegistry.h:150` | `DialectRegistry` 的内部 map 类型 |
| `mlir/include/mlir/IR/DialectRegistry.h:163` | `insert<T>()` 的 lambda：只存 allocator |
| `mlir/include/mlir/IR/DialectRegistry.h:183` | `insert(TypeID, name, ctor)`：插件路径 |
| `mlir/include/mlir/IR/MLIRContext.h:100` | `getOrLoadDialect<T>()`：懒加载入口 |
| `mlir/include/mlir/IR/DialectBase.td:35` | `dependentDialects` 字段的真实定义 |
| `mlir/tools/mlir-tblgen/DialectGen.cpp:367` | 依赖如何被展开成 `loadDialect<>()` |
| `mlir/tools/mlir-tblgen/DialectGen.cpp:127` | 依赖展开用的模板字符串 |
| **op 注册表的真实内部** | |
| `mlir/include/mlir/IR/OperationSupport.h:159` | `OperationName::Impl`：注册信息的真正载体 |
| `mlir/include/mlir/IR/OperationSupport.h:185` | `TypeID typeID` 与 `:194` 的 `InterfaceMap`、`:199` 的 `attributeNames` |
| `mlir/include/mlir/IR/OperationSupport.h:554` | `template <typename ConcreteOp> struct Model : public Impl` |
| `mlir/include/mlir/IR/OperationSupport.h:693` | `RegisteredOperationName::lookup(StringRef, MLIRContext*)` |
| `mlir/include/mlir/IR/OperationSupport.h:705` | `insert<T>(Dialect&)`：`addOperations` 的落点 |
| **ODS 的四个值层次** | |
| `mlir/include/mlir/IR/OpBase.td:335` | `class Op<Dialect, mnemonic, traits>` |
| `mlir/include/mlir/IR/AttrTypeBase.td:159` | `AttrOrTypeDef` 基类 |
| `mlir/include/mlir/IR/Interfaces.td:99` | `Interface` 基类 |
| `mlir/include/mlir/IR/Interfaces.td:148` | `OpInterface`（继承 Interface） |
| `mlir/include/mlir/IR/Traits.td:37` | `NativeTrait`：trait 的三种载体之一 |
| **trait 与接口的交叉** | |
| `mlir/include/mlir/Interfaces/SideEffectInterfaces.td:43` | `MemoryEffects` 是 `OpInterfaceTrait`，不是普通 Trait |
| `mlir/include/mlir/Interfaces/SideEffectInterfaces.td:147` | `def Pure`：一行 trait 打包 |
| `mlir/include/mlir/IR/Interfaces.td:39` | `OpInterfaceTrait`：接口型 trait 的基类 |
| **真实 `.td` 与生成物** | |
| `mlir/include/mlir/Dialect/Arith/IR/ArithOps.td:33` | `Arith_Op` 基类：`Op<Arith_Dialect, ...>` |
| `mlir/include/mlir/Dialect/Arith/IR/ArithOps.td:193` | `Arith_IntBinaryOpWithOverflowFlags`：参数与 `assemblyFormat` |
| `mlir/include/mlir/Dialect/Arith/IR/ArithOps.td:271` | `Arith_AddIOp`：真实的 op 定义 |
| `mlir/lib/Dialect/Arith/IR/ArithDialect.cpp:42` | `initialize()` 的实际写法 |
| **官方文档** | |
| `mlir/docs/DefiningDialects/Operations.md:719` | 声明式汇编格式的完整语法 |
| `mlir/docs/DefiningDialects/Operations.md:1168` | "Generated C++ code"：生成的 API 清单 |
| `mlir/docs/DefiningDialects/Assembly.md:31` | `OpAsmDialectInterface`：别名与资源 |
| **最小闭环（standalone）** | |
| `mlir/examples/standalone/include/Standalone/StandaloneDialect.td` | 最小 dialect 的 `.td` 全文 |
| `mlir/examples/standalone/lib/Standalone/CMakeLists.txt` | `add_mlir_dialect_library` 的真实用法 |
| `mlir/examples/standalone/standalone-opt/standalone-opt.cpp:25` | 注册并交给 `MlirOptMain` |
| `mlir/tools/mlir-opt/mlir-opt.cpp:330` | 内置工具的注册入口 |
