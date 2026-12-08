# 07 TableGen 与构建系统：把"必须保持一致的多处手写"挪到构建期

## 1. 一句话定位

TableGen 是 LLVM 自己造的一门**用于生成代码的 DSL（Domain-Specific Language，领域特定语言）**：你用 `.td` 描述"有哪些指令、有哪些属性、有哪些 intrinsic"，`llvm-tblgen` 在**构建期**把它们变成 `.inc` 文件，再被 C++ `#include` 进去编译——于是一处声明、多处使用，且不一致会变成构建错误而不是运行期崩溃。

读完这一篇，应该能回答五个问题：

1. TableGen 的 `class` / `def` / `multiclass` / `let` / `foreach` 分别解决什么？为什么它不像 C++ 的 class？
2. 一条 X86 指令从 `.td` 到 `X86GenInstrInfo.inc` 再到 `opt` 里能用，中间到底发生了什么？
3. 为什么 LLVM 愿意多维护一门语言，而不是直接用 C++ 宏或 Python 脚本生成？
4. 一个 300 万行的 C++ 工程是怎么组织的：monorepo、`add_llvm_component_library`、`LLVM_LINK_COMPONENTS`、`LLVM_TARGETS_TO_BUILD` 各自在管什么？
5. 本机 328G 的构建目录说明了什么？什么时候该抄这套，什么时候该用 20 行 Python 脚本了事？

---

## 2. 架构图

### 2.1 `.td` → `llvm-tblgen` → `.inc` → C++（构建期数据流）

```mermaid
flowchart LR
  TD["X86.td<br/>+ 65 个 .td include"] --> TG["llvm-tblgen<br/>-gen-instr-info"]
  TG --> INC["X86GenInstrInfo.inc<br/>X86GenDAGISel.inc ..."]
  ATD["Attributes.td<br/>Intrinsics.td"] --> TG2["llvm-tblgen<br/>-gen-attrs / -gen-intrinsic"]
  TG2 --> INC2["Attributes.inc<br/>IntrinsicEnums.inc"]
  INC --> CPP["X86InstrInfo.cpp<br/>#include 生成的 .inc"]
  INC2 --> CPP2["Attributes.cpp<br/>#include 生成的 .inc"]
  CPP --> OBJ["目标文件 .o"]
  CPP2 --> OBJ
  OBJ --> OPT["bin/opt"]
```

关键点：箭头方向是"依赖"，`llvm-tblgen` 本身也是**用 LLVM 自己写的程序**（`llvm/utils/TableGen/`），它必须先被构建出来，然后才能生成其它所有东西——这是整个工程里最深的一条构建依赖链。

### 2.2 组件依赖与构建层次

```mermaid
flowchart TB
  subgraph T["工具层"]
    OPT["opt / llc / clang"]
  end
  subgraph L["组件静态库"]
    TX["LLVMX86CodeGen / LLVMX86Desc"]
    CG["LLVMCodeGen"]
    TR["LLVMTransformUtils / LLVMScalarOpts"]
  end
  subgraph B["基础组件"]
    CORE["LLVMCore"]
    SUP["LLVMSupport"]
  end
  G["构建期产物：llvm-tblgen + 1097 个 .inc"] --> TX
  G --> CG
  OPT --> TX
  OPT --> TR
  TX --> CG
  CG --> CORE
  TR --> CORE
  CORE --> SUP
```

`LLVMSupport` 几乎不依赖别人，`LLVMCore` 只依赖它，越往上依赖越多；`opt` 最终链进来的 `.a` 数量是百级（本机 `build-dbg/lib` 下 658 个静态库，共 57G），这也解释了为什么最终的 `opt` 有 1.9G。

---

## 3. 关键抽象

### 3.1 TableGen 是什么：记录（record）而不是对象

TableGen 的核心概念只有一个：**record**。一个 record 是一张"字段名 → 值"的表，`def` 定义一个 record，`class` 是一个可参数化的 record 模板，`multiclass` 是"一次展开成多个 def"的模板。

```td
// 语法要点浓缩（不是源码原文，示意 record/class/multiclass/let/foreach 的关系）
class Shader<bits<8> opc, string name> {   // class：带参数的模板
  bits<8> Opcode = opc;                     // 字段：有类型（bits<8>）
  string Name = name;
}
multiclass Pair<bits<8> base, string n> {   // multiclass：展开出多个 def
  def _r : Shader<base, n # "_r">;          // 名字拼接
  def _m : Shader<base + 1, n # "_m">;
}
defm ADD : Pair<0x01, "add">;               // defm：实例化 multiclass
let Name = "special" in def SPECIAL : Shader<0xFF, "x">;  // let：局部覆盖字段
foreach i = 0-3 in def REG #i : Shader<i, "r" #i>;        // foreach：批量生成
```

类型系统很小，全部值类型如下（`llvm/docs/TableGen/ProgRef.rst` 的 "TableGen 类型系统" 一节）：

| 类型 | 含义 | 典型用途 |
|---|---|---|
| `bit` | 0/1 | 指令标志位（如 `isBranch`） |
| `bits<N>` | N 位定长位串 | 指令操作码 `bits<8> Opcode`、编码字段 |
| `int` | 任意精度整数 | 编码偏移、优先级 |
| `string` | 字符串 | 指令助记符、诊断文本 |
| `list<T>` | 同构列表 | `list<Register> Defs`、`list<IntrinsicProperty>` |
| `dag` | 有向无环图（操作符 + 操作数列表） | SelectionDAG 匹配模式 `(set AL, EFLAGS, ...)`、指令操作数 |
| `code` | C++ 代码片段（原样输出） | 内联汇编片段、`AsmString` |
| `class`/`record` | 记录（字段名 → 值） | 一切结构化数据 |

没有函数、没有真正的控制流（只有 `foreach` 与 `if` 的少数形式），也没有"运行期"——`.td` 的求值只发生在 `llvm-tblgen` 里。因此**它生成的代码结构完全由 backend 决定**，语言本身只负责"把数据摆好"。这正是它比通用脚本语言安全的原因：表达能力被故意限制住了，生成逻辑只能写在 backend 的 C++ 里（可调试、可单测）。

另外两个语义细节，写 `.td` 时一定会撞上：

1. **字段值可以引用其它 record**（如 `let InstructionSet = X86InstrInfo;`），于是整棵 `.td` 树实际是一张对象图，backend 拿到的是图而不是文本。
2. **`let` 的作用域是"词法块"**：`let Defs = [...] in def 8r : ...` 只影响紧随其后的那个 def；`multiclass` 内的 `let` 在被 `defm` 实例化时才求值，所以同一个 multiclass 能生成字段不同的多个 def（这正是 `Mul` 能一次产出 8/16/32/64 位变体的原因）。

### 3.2 backend：一个函数 + 一个自注册的选项

`llvm/utils/TableGen/TableGenBackends.h:18-45` 用注释把 backend 的契约写死了：

> A TableGen backend is a function that looks like `EmitFoo(RecordKeeper &RK, raw_ostream &OS)` … The RecordKeeper is just a top-level container for an in-memory representation of the data encoded in the TableGen file.

也就是说：**解析 `.td` 是通用工作，生成什么完全由 backend 决定**。backend 用静态对象自注册成命令行选项，`llvm/utils/TableGen/InstrInfoEmitter.cpp` 末尾就是全部注册代码：

```cpp
// llvm/utils/TableGen/InstrInfoEmitter.cpp:1468-1469
static TableGen::Emitter::OptClass<InstrInfoEmitter>
    X("gen-instr-info", "Generate instruction descriptions");
```

同类注册在 `llvm/utils/TableGen/DAGISelEmitter.cpp:218-219`（`"gen-dag-isel"`）、`RegisterInfoEmitter.cpp:2141`（`"gen-register-info"`，选项分类在 `:53`）。而"通用部分"自己的选项表在 `llvm/utils/TableGen/Basic/TableGen.cpp:58-70`（`print-records`、`dump-json`、`print-enums`…），入口是 `:72 tblgen_main`。这个 `static Opt X[]` 的写法是 LLVM 里"静态自注册"的标准套路：新增 backend 不改任何中央表。

常见 `-gen-*` 及其产物（全部能在 `build-dbg/lib/Target/X86/` 下找到实物）：

| backend 选项 | 生成文件 | 用途 |
|---|---|---|
| `-gen-instr-info` | `X86GenInstrInfo.inc` | 指令编码/操作数/隐式寄存器表 |
| `-gen-dag-isel` | `X86GenDAGISel.inc` | SelectionDAG 指令选择器的匹配表 |
| `-gen-register-info` | `X86GenRegisterInfo.inc` | 寄存器与寄存器类 |
| `-gen-asm-matcher` / `-gen-asm-writer` | `X86GenAsmMatcher.inc` / `X86GenAsmWriter.inc` | 汇编解析与打印 |
| `-gen-disassembler` | `X86GenDisassemblerTables.inc` | 反汇编表 |
| `-gen-global-isel` | `X86GenGlobalISel.inc` | GlobalISel 选择器 |
| `-gen-attrs` | `include/llvm/IR/Attributes.inc` | 属性枚举与字符串表 |
| `-gen-intrinsic-enums` / `-gen-intrinsic-impl` | `IntrinsicEnums.inc` / `IntrinsicImpl.inc` | intrinsic 的 ID 与签名表 |

本机实测：`build-dbg` 下共有 **1097 个 `.inc`**（`find build-dbg -name '*.inc' | wc -l`），仅 `build-dbg/lib/Target/X86/` 就有 20 多个 `X86Gen*.inc`。

### 3.3 用法 A：后端描述（target description）

X86 后端不是一个文件，而是一棵 `.td` 树。顶层 `llvm/lib/Target/X86/X86.td` 在 `:910` 一行 `include "X86InstrInfo.td"` 把指令描述接进来，`:2327` 定义 target 本体：

```td
// llvm/lib/Target/X86/X86.td:2327-2334
def X86 : Target {
  // Information about the instructions...
  let InstructionSet = X86InstrInfo;
  let AssemblyParserVariants = [ATTAsmParserVariant, IntelAsmParserVariant];
  let AssemblyWriters = [ATTAsmWriter, IntelAsmWriter];
  let AllowRegisterRenaming = 1;
}
```

而 `X86InstrInfo.td` 本身几乎全是 `include`（99 行里绝大部分是 include 列表，`:17` 起是 `X86InstrFragments.td`、`X86InstrFragmentsSIMD.td`、`X86InstrPredicates.td`、`X86InstrOperands.td`…）：`X86InstrFormats.td`（指令格式）、`X86InstrArithmetic.td`（算术指令）、`X86InstrSSE.td` / `X86InstrAVX512.td`（SIMD）。`llvm/lib/Target/X86/` 下共 65 个 `.td`，这是"一个 target 的指令集描述"的真实规模。

真正的指令用 `multiclass` 批量定义。`llvm/lib/Target/X86/X86InstrArithmetic.td:80` 的 `Mul` 一次生成 8 位/16 位/32 位/64 位 × 寄存器/内存 × 普通/NF 变体共十几条指令：

```td
// llvm/lib/Target/X86/X86InstrArithmetic.td:80-91（节选，原文含 FIXME 注释）
multiclass Mul<bits<8> o, string m, Format RegMRM, Format MemMRM, SDPatternOperator node> {
  let Defs = [AL, EFLAGS, AX], Uses = [AL] in
    def 8r : MulDivOpR<o, RegMRM, m, Xi8, WriteIMul8,
                       [(set AL, EFLAGS, (node AL, GR8:$src1))]>;
  let Defs = [AX, DX, EFLAGS], Uses = [AX] in
    def 16r : MulDivOpR<o, RegMRM, m, Xi16, WriteIMul16, []>, OpSize16;
  let Defs = [EAX, EDX, EFLAGS], Uses = [EAX] in
    def 32r : MulDivOpR<o, RegMRM, m, Xi32, WriteIMul32, []>, OpSize32;
  let Defs = [RAX, RDX, EFLAGS], Uses = [RAX] in
    def 64r : MulDivOpR<o, RegMRM, m, Xi64, WriteIMul64, []>;
}
```

注意这里面同时编码了四类信息：**机器码格式**（`o`、`Format`）、**隐式读写寄存器**（`Defs`/`Uses`，直接影响寄存器分配与调度屏障）、**调度模型资源**（`WriteIMul8`）、**SelectionDAG 匹配模式**（`[(set ...)]`）。手写这些还要保证四者一致，是人类不擅长的活。

### 3.4 用法 B：声明式定义（IR 层与前端）

不是只有后端用 TableGen。IR 里的属性表就是典型：

```td
// llvm/include/llvm/IR/Attributes.td:51-61, 82, 99, 256（节选）
class Attr<string S, AttrProperty I, list<AttrProperty> P> {
  string AttrString = S;            // 在 IR 文本里的写法
  list<AttrProperty> Properties = P # [I];
}
class EnumAttr<string S, AttrProperty I, list<AttrProperty> P> : Attr<S, I, P>;
def Alignment   : IntAttr<"align", IntersectCustom, [ParamAttr, RetAttr]>;
def AlwaysInline: EnumAttr<"alwaysinline", IntersectPreserve, [FnAttr]>;
def NoUnwind    : EnumAttr<"nounwind", IntersectAnd, [FnAttr]>;
```

生成的 `build-dbg/include/llvm/IR/Attributes.inc` 用的是 LLVM 标志性的**多包含（multi-include）**模式：

```text
// build-dbg/include/llvm/IR/Attributes.inc（生成物，节选）
#ifdef GET_ATTR_NAMES
#undef GET_ATTR_NAMES
#ifndef ATTRIBUTE_ALL
#define ATTRIBUTE_ALL(FIRST, SECOND)
#endif
ATTRIBUTE_ENUM(AlwaysInline,alwaysinline)
ATTRIBUTE_ENUM(Cold,cold)
...
```

一个 `.inc` 文件里塞了 N 张表，靠 `#define GET_ATTR_NAMES` 之类的"模式宏"选择要展开哪一张。这和 `PassRegistry.def` 是同一个思想（见第 04 篇），代价也一样：IDE 跳转失效、报错位置难读。

intrinsic 同理：`llvm/include/llvm/IR/Intrinsics.td:794` 的 `class Intrinsic<list<LLVMType> ret_types, list<LLVMType> param_types, list<IntrinsicProperty> intr_properties, ...>` 是所有 `def int_*` 的模板，生成 `IntrinsicEnums.inc`（ID 枚举）与 `IntrinsicImpl.inc`（签名/属性表）。

再往上一层是 Clang 的诊断信息。先纠正两个常见错误：

1. **LLVM 侧没有 `Diagnostics.td`**：诊断表在 Clang 侧，是 `clang/include/clang/Basic/Diagnostic.td`（元模型 + include 清单）加上 **13 个** `Diagnostic*Kinds.td`（`DiagnosticSemaKinds.td`、`DiagnosticDriverKinds.td`…）。
2. **`AllDiagnosticKinds.inc` 不是生成物**：生成它的是 **`clang-tblgen`**（不是 `llvm-tblgen`），按组件切分各出一个文件——`clang-tblgen -gen-clang-diags-defs -clang-component=Sema ... Diagnostic.td` → `DiagnosticSemaKinds.inc`。本机 `build-dbg/tools/clang/include/clang/Basic/` 下正好 **14 个** 组件产物（Sema、Parse、Driver、Lex、AST、Comment、Common、CrossTU、Frontend、InstallAPI、Refactoring、Serialization、Trap、Analysis）。而 `clang/include/clang/Basic/AllDiagnosticKinds.inc` 签入源码树、只有 1482 字节，是**手写的 14 行 `#include` 汇总清单**（顺序敏感，故有 `// clang-format off`）。

完整链条：**`Diagnostic.td` + 13 个 `*Kinds.td` → `clang-tblgen`（14 个组件各一出）→ `Diagnostic*Kinds.inc`（构建目录）→ `AllDiagnosticKinds.inc`（手写汇总，源码树）→ `DiagnosticIDs`**。这是"声明式定义"规模最大的一处：几千条诊断文本、级别、`%0` 参数个数全部由构建期生成，运行期只查表。

### 3.5 构建期数据流：一条真实的 `llvm-tblgen` 命令行

不要相信"大概是这样的"，直接看 Ninja 里生成的命令（`build-dbg/build.ninja:36750-36751`，原文）：

```text
build lib/Target/X86/X86GenInstrInfo.inc: CUSTOM_COMMAND bin/llvm-tblgen /home/admin/llvm/llvm/lib/Target/X86/X86.td
  COMMAND = cd /home/admin/llvm/build-dbg/lib/Target/X86 && \
    /home/admin/llvm/build-dbg/bin/llvm-tblgen -gen-instr-info \
      -instr-info-expand-mi-operand-info=0 \
      -I/home/admin/llvm/llvm/lib/Target/X86 -I/home/admin/llvm/build-dbg/include \
      -I/home/admin/llvm/llvm/include -I /home/admin/llvm/llvm/lib/Target \
      /home/admin/llvm/llvm/lib/Target/X86/X86.td \
      --write-if-changed -o X86GenInstrInfo.inc -d X86GenInstrInfo.inc.d
```

五个细节值得学：

1. **一条命令一个 backend**。同一个 `X86.td` 会被跑 20 多次，每次换一个 `-gen-*`——DSL 只解析一遍的成本被摊到 N 个产物上（每次仍重新解析，但源码只有一份）。
2. **`--write-if-changed`**：内容没变就不更新时间戳，避免"改一行注释导致半个 target 重编"。
3. **`-d ...d` depfile**：把 `.td` 的 include 依赖写进 `.d`，Ninja 才知道 `X86InstrSSE.td` 改了要重跑 tblgen。没有这一步就只能 glob 全部 `.td`。
4. **`-I` 同时指向源码与 build 目录**：`build-dbg/include` 里放着"上一轮生成的头"，因为生成物之间也互相依赖。
5. **`bin/llvm-tblgen` 是构建产物**：整棵树里最先被构建的东西之一，`|| bin/llvm-min-tblgen bin/llvm-tblgen` 是它的 order-only 依赖。

CMake 侧对应的是 `llvm/cmake/modules/TableGen.cmake:7 function(tablegen project ofn)`：`:141 add_custom_command` 负责拼命令，`:162` 把产物路径写回 `TABLEGEN_OUTPUT`（`PARENT_SCOPE`），`:168 add_public_tablegen_target` 把这些产物包成一个目标，供别的库 `DEPENDS`。**这就是为什么 `MyResearch` 的 `CMakeLists.txt` 里要写 `DEPENDS intrinsics_gen`**——保证 `IntrinsicEnums.inc` 在我编译之前已经生成（注：`MyResearch` / `my-mark` / `my-stats` 是本仓库为教学新增的实验 pass，**上游 LLVM 23.1.7 没有**）。

### 3.6 读生成物的三个技巧

`.inc` 是几百 KB 的宏展开，直接读会崩。经验做法：

1. **先用 `grep -n '^#ifdef GET_'` 找出它支持哪几张表**，再决定看哪一张。`Attributes.inc`、`Intrinsics.inc` 都是这个结构。
2. **对照 `.td` 的 record 名与 `.inc` 的条目名**：`def NoUnwind` → `ATTRIBUTE_ENUM(NoUnwind,nounwind)`，一一对应，看不出来就是某处 `let` 改写了字段。
3. **用 `llvm-tblgen -print-records` 直接看"record 图"**（`llvm/utils/TableGen/Basic/TableGen.cpp:58-70` 里的选项）：它输出所有 record 及其字段，是排查"生成的表为什么缺一条"的最快手段。

### 3.7 CMake 组织：monorepo 的骨架

本机的源码树 `/home/admin/llvm` 是**单个 project 目录 + 兄弟目录平铺**（`llvm/`、`clang/`、`mlir/`、`bolt/`…），顶层**没有** `CMakeLists.txt`——`cmake -S llvm` 直接指向 `llvm/`。所以"monorepo 的顶层配置"其实在 `llvm/CMakeLists.txt`（1635 行）里：

| 机制 | 位置 | 作用与代价 |
|---|---|---|
| `LLVM_ENABLE_PROJECTS` | `llvm/CMakeLists.txt:147`（CACHE STRING），合法值来自 `:138 set(LLVM_ALL_PROJECTS ...)` | 决定编译哪些兄弟项目；本机实测 `clang;clang-tools-extra;mlir`（`build-dbg/CMakeCache.txt:1038`）。代价：选项一改就要重新 configure，且不同组合的 CI 矩阵爆炸 |
| `LLVM_TARGETS_TO_BUILD` | `llvm/CMakeLists.txt:640`，默认 `"all"` | 决定编哪些后端；本机只编 `X86`（`CMakeCache.txt:1343`）。这是**最省时间的开关**：一个 target 后端动辄几十万行 |
| `add_llvm_component_library(name ...)` | `llvm/cmake/modules/AddLLVM.cmake:1002` | 定义一个"LLVM 组件库"：自动处理安装、导出、`LLVM_COMPONENT_NAME`，并支持 `ADD_TO_COMPONENT` 反向登记。它就是 `add_llvm_library`（`:1029`）的薄封装 |
| `LINK_COMPONENTS` | 同上的 `cmake_parse_arguments` 消费 | 声明"我这个库依赖哪些组件"；构建系统据此生成链接行与依赖图，`opt` 最终链 658 个 `.a` |
| `LLVM_LINK_LLVM_DYLIB` | `llvm/CMakeLists.txt:1007`（`cmake_dependent_option`，默认 OFF） | 把几百个 `.a` 合成一个 `libLLVM.so`，工具只链它一个。代价：全量重链一次很贵、符号可见性/ABI 更难控；好处：工具链接时间从分钟级掉到秒级、磁盘占用大降 |

`MyResearch` 的 CMake 是最小可用样例（`llvm/lib/Transforms/MyResearch/CMakeLists.txt`，14 行；**本机新增目录，上游 23.1.7 没有**）：`add_llvm_component_library(LLVMMyResearch MyResearch.cpp ADDITIONAL_HEADER_DIRS ... DEPENDS intrinsics_gen LINK_COMPONENTS Analysis Core Support)`。三条信息缺一不可：源文件、生成头依赖、链接依赖。

### 3.8 超大 C++ 工程的构建现实（本机实测）

| 指标 | 实测值 | 取证命令 |
|---|---|---|
| 构建目录体积 | **328G** | `du -sh build-dbg` |
| `bin/opt` 单文件 | **1,927,339,440 B ≈ 1.80 GiB** | `stat -c '%s' build-dbg/bin/opt` |
| `build-dbg/lib` 静态库 | **658 个 `.a`，57G** | `ls build-dbg/lib/*.a \| wc -l` |
| `bin/` 下条目 | **212 个**（含 19 个符号链接；其中 regular+executable 193 个） | `ls build-dbg/bin \| wc -l`；`find build-dbg/bin -maxdepth 1 -type f -executable \| wc -l` = 193；`-type l` = 19 |
| `llvm/lib` 规模 | **3,444,489 行 / 4638 个 `.cpp`/`.h`/`.td`** | `find llvm/lib -name '*.cpp' -o -name '*.h' -o -name '*.td' \| xargs cat \| wc -l` |
| 生成期 `.inc` | **1097 个** | `find build-dbg -name '*.inc' \| wc -l` |
| `build.ninja` 里 `llvm-tblgen` 出现次数 | **4931 行** | `grep -c llvm-tblgen build-dbg/build.ninja` |
| 并行度 / 链接并行 | 20 核；`LLVM_PARALLEL_LINK_JOBS=2`（`CMakeCache.txt:1313`） | `nproc` |

由这些数字推出的四条工程结论（都能在本机配置里找到对应开关）：

1. **必须用 `RelWithDebInfo`**（`CMakeCache.txt:399`）。`Debug` 下 `opt` 会有几十 G 的调试信息、跑测试慢十倍；`Release` 又没有断言（`LLVM_ENABLE_ASSERTIONS=ON`，`:908`），而 LLVM 的 IR 不变式几乎全靠 `assert` 兜底。`RelWithDebInfo + assertions` 是唯一能同时"跑得快"和"错得早"的组合。
2. **必须用 lld + 限制链接并行**。链接 1.8G 的 `opt` 用 `ld.bfd` 是分钟级且吃光内存；本机 `CMakeCache.txt:1752 LLVM_USE_LINKER=lld`，同时 `LLVM_PARALLEL_LINK_JOBS=2`（`:1313`）防止 20 个链接任务同时抢内存（注意 `LLVM_ENABLE_LLD=OFF`(:990) 是另一个老开关，实际生效的是 `LLVM_USE_LINKER`）。
3. **必须用 ccache**（`CMakeCache.txt:415 CMAKE_CXX_COMPILER_LAUNCHER=ccache`）。改一个 pass、反复 `ninja opt` 的场景下命中率极高；但 ccache 对 `-g` 大文件有体积代价（缓存目录会长到几十 G）。
4. **"改一个头文件重编半个 LLVM"是头文件耦合的直接后果，不是配置问题**。`llvm/lib` 里 63 万行头文件被上千个 TU 包含，`PassManager.h` 这种核心头一改，`Passes`、`Transforms`、`CodeGen` 全线重编。这也是 LLVM 到处用 `extern template`（`PassManager.h:258`、`:267`）、前向声明、pimpl 的原因。TableGen 自己也没躲过：`llvm/utils/TableGen/TableGenBackends.h:47-55` 有一段官方 FIXME，直说"碰任何一个 emitter 都会导致所有依赖 TableGen 的东西重编（包括所有 target）"——这是构建期代码生成的真实代价。

---

## 4. 一次真实执行路径：`X86GenInstrInfo.inc` 从哪来、到哪去

1. `cmake` 配置阶段：`llvm/lib/Target/X86/CMakeLists.txt` 调用 `tablegen(LLVM X86GenInstrInfo.inc -gen-instr-info)`（`TableGen.cmake:7` 的函数），`:141` 生成一条 `add_custom_command`，`:162` 把产物登记到 `TABLEGEN_OUTPUT`，`:168` 把它挂进 `public` 目标。
2. `ninja` 阶段：先构建 `bin/llvm-tblgen`（它自己依赖 `LLVMTableGen`、`LLVMTableGenBasic`、`LLVMSupport` 等）；然后执行第 3.5 节那条命令，读 `X86.td`（递归 include 65 个 `.td`），写出 `X86GenInstrInfo.inc` 与依赖文件 `.d`。
3. 编译阶段：`llvm/lib/Target/X86/X86InstrInfo.cpp` 里 `#include "X86GenInstrInfo.inc"`，宏展开成一堆 `static const` 表与 `switch` 分支；生成物的任何变化都会触发这个 TU 重编。
4. 使用阶段：`X86InstrInfo::getInstSizeInBytes()`、编码器、反汇编器都查这些表。你在 `opt` 里看到的每条 X86 指令行为，源头都是 `.td` 里的一个 record。
5. 出错时：`.td` 语法错误由 `llvm-tblgen` 报（带文件行号，通常可读）；语义错误（例如 `Defs` 里的寄存器不在寄存器类里）由各 backend 自己 `PrintFatalError`，报错信息往往只有一句 "Cannot find register"，**这就是"报错难读"的具体表现**。

---

## 5. 为什么这样设计：候选方案对比

### 5.1 被否决的方案与代价

**方案 A：全部手写 C++ 表（LLVM 早期的做法）**

- 代价：一条 X86 指令要在 5 个地方手写（编码表、反汇编表、汇编打印、ISel 模式、调度资源），改一处漏四处，且错误只在运行期暴露（生成错误机器码）。
- 实测规模的对照：X86 后端 65 个 `.td`、生成 20 多个 `.inc`。如果手写，这部分会是几十万行难以 review 的表。
- 这就是 TableGen 存在的第一性理由：**把"必须保持一致的多处手写"变成"一处声明 + 生成"**。

**方案 B：用 C++ 宏 + X-macro `.def` 文件**

- LLVM 确实在部分场景保留了这条路：`PassRegistry.def`（第 04 篇）、`DiagnosticOptions.def` 之类。
- 代价：宏没有类型系统、没有继承、没有 `multiclass` 展开、没有跨文件 include 语义；更致命的是**生成不了"表驱动 + 模式匹配"这种结构**（`X86GenDAGISel.inc` 里的匹配树是算法产物，不是宏能表达的）。
- 结论：`.def` 适合"扁平的字符串/枚举清单"（几百行以内），`.td` 适合"带结构、要算法生成"的场景。

**方案 C：用 Python 脚本在构建期生成**

- 代价：需要引入额外的运行时依赖（LLVM 已有 Python 用于 lit，但不想让它参与核心构建）；无法复用 LLVM 自己的 `RecordKeeper` 数据模型；每个 target 的生成逻辑要重复实现；增量依赖需要自己维护 depfile。
- 但注意：**小项目这个方案是对的**。生成逻辑 < 300 行、只有一张表时，Python + `--write-if-changed` 的成本远低于引入一门 DSL。

**方案 D：运行期反射/自注册表（不用代码生成）**

- 代价：所有表进二进制，启动时构建哈希表；无法做编译期校验（例如"这条指令的 pattern 引用了不存在的 SDNode"）；二进制体积更大。
- LLVM 的选择：能在构建期算完的绝不留到运行期。

### 5.2 TableGen 的真实代价（四条，都有出处）

1. **多一门语言**：语法小但语义怪（`let` 的覆盖顺序、`multiclass` 的 `defm` 名字拼接、`dag` 的操作符），新人上手成本真实存在。
2. **报错难读**：错误可能来自 backend 的 `PrintFatalError`，也可能是生成出来的 `.inc` 编译失败——此时报错指向 `.inc` 的某一行，你要反推是哪个 record 产生的。
3. **IDE 支持差**：`.inc` 里的符号没有定义跳转，`X86GenInstrInfo.inc` 里的表名只能靠 grep。
4. **增量构建耦合**：`TableGenBackends.h:47-55` 的 FIXME 原文承认——改 emitter 会导致所有 target 重编。对一个 target 都要编十几分钟的工程，这是几小时的代价。

### 5.3 如果重来一次，LLVM 会改什么

从这段 FIXME 与 `TableGen/index.md` 的演进方向看，两件事最可能变：

- **把"生成声明"和"生成实现"拆成两条独立依赖边**。现在改一个 emitter 的实现会连带所有声明重生成，导致全量重编；如果 emitter 的 ABI（输入 record 集合 + 输出文件名）稳定，可以让"实现变化"只触发 `.inc` 所在 TU 重编。
- **给 `.td` 加结构化错误位置**。现在语义错误只能报一句字符串，因为 `Record` 已经丢失了源位置（`llvm/utils/TableGen/` 里有记录位置的机制，但 backend 侧用得少）。

这两点对自研 DSL 的启示：**生成器的接口稳定性比生成器的实现质量更重要**，因为它决定了增量构建的粒度。

---

## 6. 可迁移到你自己项目的结论

### 6.1 什么时候该上代码生成

**判据：同一份信息需要在 ≥3 处保持一致，且其中至少一处是"表/枚举/switch"，就该考虑生成。**

| 场景 | 建议 | 理由 |
|---|---|---|
| 枚举 + 字符串名 + 解析函数三处同步（配置项、错误码、协议字段） | 上（X-macro `.def` 或脚本） | 一致性错误最贵，生成成本最低 |
| 一张 200 行的静态表，一年改一次 | 别上 | 一次性脚本或手写更快 |
| 需要"从声明推导算法结构"（匹配树、状态机、序列化代码） | 上（认真设计 DSL 或模板） | 手写无法维护，这是 TableGen 的核心价值区 |
| 只有 2 处需要一致 | 别上 | 加一层间接（一个 `constexpr` 数组 + 一个 `static_assert`）就够 |
| 团队 < 5 人、无专人维护构建 | 别上 DSL，用 Python 脚本 + CI 校验 | DSL 的维护成本是长期的 |

### 6.2 轻量版 TableGen：20 行 Python 就够的场合

```text
# gen_config.py：把 config.yaml 生成 config.inc（多包含模式，和 Attributes.inc 同构）
import sys, yaml
items = yaml.safe_load(open("config.yaml"))
out = ["// generated by gen_config.py, do not edit"]
out += [f'CONFIG_ITEM("{k}", {v["default"]!r}, "{v["help"]}")' for k, v in items.items()]
text = "\n".join(out) + "\n"
old = open("config.inc").read() if __import__("os").path.exists("config.inc") else ""
if text != old:                       # 等价于 --write-if-changed
    open("config.inc", "w").write(text)
```

配套三件事就能达到 TableGen 80% 的收益：**多包含模式**（一个 `.inc` 展开多张表）、**内容不变不写文件**（保护增量构建）、**CI 里跑一次生成并 `git diff --exit-code`**（防止有人手改生成物）。

### 6.3 构建系统层面值得抄的四条

1. **组件化静态库 + 显式依赖声明**（`add_llvm_component_library` + `LINK_COMPONENTS`）。收益：链接图可推导、并行度天然高、可以只重链受影响的部分。
2. **一个"生成期产物"目标，让所有消费者 `DEPENDS` 它**（`intrinsics_gen` 模式）。收益：不用给每个文件单独写依赖。
3. **`--write-if-changed` + depfile**：前者防抖动，后者保证正确性，两者缺一不可。
4. **把"最小编译单元"当性能开关**：`LLVM_TARGETS_TO_BUILD=X86` 一个选项就把构建时间砍掉一大半。你的项目里的等价物是"可选模块 / feature flag 控制 `add_subdirectory`"。

## 源码锚点

| 文件:行号 | 看什么 |
|---|---|
| **A. TableGen 语言与 backend 契约** | |
| `llvm/docs/TableGen/ProgRef.rst` | TableGen 语法权威参考（注意是 `.rst`） |
| `llvm/docs/TableGen/BackEnds.rst` | 所有 backend 与 `-gen-*` 选项说明 |
| `llvm/utils/TableGen/TableGenBackends.h:18-45` | backend 的契约：一个 `EmitFoo(RecordKeeper&, raw_ostream&)` 函数 |
| `llvm/utils/TableGen/TableGenBackends.h:47-55` | 官方 FIXME：改 emitter 导致全部 target 重编 |
| `llvm/utils/TableGen/Basic/TableGen.cpp:58-70` | 通用选项的静态自注册表 `static Opt X[]` |
| `llvm/utils/TableGen/Basic/TableGen.cpp:72` | `tblgen_main` 入口 |
| `llvm/utils/TableGen/InstrInfoEmitter.cpp:1468-1469` | `-gen-instr-info` 的 `OptClass` 自注册 |
| `llvm/utils/TableGen/DAGISelEmitter.cpp:218-219` | `-gen-dag-isel` 的自注册 |
| `llvm/utils/TableGen/RegisterInfoEmitter.cpp:2141` | `-gen-register-info` 的自注册 |
| **B. 后端描述：X86 的 .td 树** | |
| `llvm/lib/Target/X86/X86.td:910` | `include "X86InstrInfo.td"`：把指令树接进 target |
| `llvm/lib/Target/X86/X86.td:2327` | `def X86 : Target { ... }` 的完整字段 |
| `llvm/lib/Target/X86/X86InstrInfo.td:17-28` | `include` 列表：一个 target 的 .td 树如何组织 |
| `llvm/lib/Target/X86/X86InstrArithmetic.td:80` | `multiclass Mul`：一次生成十几条指令 |
| **C. 声明式定义：属性 / intrinsic / 诊断** | |
| `llvm/include/llvm/IR/Attributes.td:51-61` | `class Attr` / `EnumAttr` / `IntAttr` 元模型 |
| `llvm/include/llvm/IR/Attributes.td:256` | `def NoUnwind : EnumAttr<...>` 一条真实属性 |
| `llvm/include/llvm/IR/Intrinsics.td:794` | `class Intrinsic<...>` 的字段清单 |
| `build-dbg/include/llvm/IR/Attributes.inc:1-16` | 生成物的多包含模式（`GET_ATTR_NAMES`） |
| `clang/include/clang/Basic/AllDiagnosticKinds.inc` | **手写**汇总清单（1482 字节，14 个 `#include`） |
| `clang/include/clang/Basic/Diagnostic.td` | Clang 诊断的元模型与 include 清单 |
| **D. 从 .td 到 .inc：命令与 CMake** | |
| `build-dbg/build.ninja:36751` | 真实 `llvm-tblgen -gen-instr-info` 命令行 |
| `llvm/cmake/modules/TableGen.cmake:7` | `function(tablegen project ofn)` |
| `llvm/cmake/modules/TableGen.cmake:141` / `:162` / `:168` | 生成命令、产物登记、目标包装 |
| `llvm/cmake/modules/AddLLVM.cmake:1002` | `add_llvm_component_library` 定义 |
| **E. 工程规模的开关** | |
| `llvm/CMakeLists.txt:138` / `:147` | `LLVM_ALL_PROJECTS` 与 `LLVM_ENABLE_PROJECTS` |
| `llvm/CMakeLists.txt:640` | `LLVM_TARGETS_TO_BUILD` 默认 `all` |
| `llvm/CMakeLists.txt:1007` | `LLVM_LINK_LLVM_DYLIB` 的权衡开关 |
| `build-dbg/CMakeCache.txt:399` / `:415` / `:990` / `:1313` / `:1752` | `RelWithDebInfo`、ccache、lld 与链接并行度的真实配置 |
| `llvm/lib/Transforms/MyResearch/CMakeLists.txt:1` | 最小的 `add_llvm_component_library` + `DEPENDS intrinsics_gen`（本仓库教学新增） |
