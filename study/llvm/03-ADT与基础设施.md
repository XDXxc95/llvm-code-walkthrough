# 03 ADT 与基础设施：可以被业务代码直接抄走的那一层

## 1. 一句话定位

`llvm/ADT` 和 `llvm/Support` 是**没有一行编译器逻辑的库**——它们只解决"在 C++17 里，怎么让字符串参数不拷贝、怎么让错误不被忽略、怎么让 RTTI 不依赖 `dynamic_cast`、怎么让短 vector 不碰堆"。这一篇是全套手册里唯一可以整段搬进业务代码的部分。

读完这一篇，应该能回答五个问题：

1. `StringRef` 和 `std::string_view` 有什么区别？什么时候 `StringRef` 反而更危险？
2. `SmallVector<T>` 的"内联容量"到底内联在哪、什么时候会失效、默认容量是怎么算出来的？
3. `isa`/`cast`/`dyn_cast` 在 `-fno-rtti` 下靠什么工作？`classof` 的返回值有几种合法形态？
4. `Expected<T>` 的"必须检查"是靠什么强制的？为什么它的构造函数里有一条 `= delete`？
5. `Twine` 的生命周期陷阱具体长什么样？

---

## 2. 架构图

### 2.1 Casting 机制：从 `isa` 到机器码

```mermaid
flowchart TB
  subgraph USER["用户代码"]
    A["isa<X>(V)"] --> B["cast<X>(V)"]
    A --> C["dyn_cast<X>(V)"]
  end
  subgraph CORE["Casting.h 的分派层"]
    D["isa_impl<To, From, Enabler>"]
    E["isa_impl_cl<To, From*>"]
    F["isa_impl_wrap<To, From, FromTy>"]
    G["cast_retty<To, From>"]
    H["cast_convert_val<To, From, FromTy>"]
  end
  subgraph TARGET["被检查的类"]
    I["static bool classof(const From*)"]
  end
  A --> D
  C --> E
  E --> F
  F --> D
  B --> G
  G --> H
  D --> I
```

关键点是**全部在编译期解析**：`isa_impl` 的主模板（`llvm/include/llvm/Support/Casting.h:63`）只有一句调用：

```cpp
template <typename To, typename From, typename Enabler = void>
struct isa_impl {
  static inline bool doit(const From &Val) { return To::classof(&Val); }
};
```

`isa_impl_cl`（`:73`）负责剥掉指针/引用/const，`isa_impl_wrap`（`:123`）负责处理"`From` 是基类"的特例——对于 `std::is_base_of_v<To, From>` 成立的情况（`:69`），直接返回 `true`，一次调用都不生成。

### 2.2 各层负责什么

| 层 | 声明处 | 职责 |
|---|---|---|
| `isa_impl` | `Casting.h:63` | 调用 `To::classof` |
| `isa_impl<To,From,enable_if is_base_of>` | `Casting.h:69` | 向上转型恒真，编译期消掉 |
| `isa_impl_cl` | `Casting.h:73` | 指针/引用归一 |
| `isa_impl_wrap` | `Casting.h:123` | 处理多继承下的指针调整 |
| `cast_retty` | `Casting.h:145` | 决定 `cast` 的返回类型（`To*` / `const To&` …） |
| `cast_convert_val` | `Casting.h:202` | 真正做 `static_cast` |

因为这条链上没有一次虚调用，`isa<BinaryOperator>(I)` 在 Release 下编译成**一次整数比较**（比 `Value::getValueID()` 落在某区间）。这是 `dynamic_cast` 完全做不到的——后者要走 `type_info` 查表，且需要 RTTI 打开。

---

## 3. 关键抽象

### 3.1 视图类：`ArrayRef` / `StringRef`

`StringRef` 就是 `{const char *Data; size_t Length;}` 两个字段，全部方法 `constexpr`。三个构造函数值得注意：

```cpp
// llvm/include/llvm/ADT/StringRef.h:94
/*implicit*/ constexpr StringRef(const char *Str LLVM_LIFETIME_BOUND)
    : Data(Str), Length(Str ? std::char_traits<char>::length(Str) : 0) {}

// :98  显式给长度，不调 strlen
constexpr StringRef(const char *data, size_t length)

// :107 从 std::string_view 隐式转换
/*implicit*/ constexpr StringRef(std::string_view Str)
```

**`LLVM_LIFETIME_BOUND`**（`:94`）是 Clang 的 `[[clang::lifetimebound]]` 属性。它让编译器在 `StringRef s = getTempString();` 这种"绑定到临时对象"的场景下报警。这是 `StringRef` 相对裸 `const char*` 的唯一安全增益，也是它相对 `std::string_view` 的主要区别——`string_view` 在 C++17 没有这个属性。

**什么时候 `StringRef` 更危险**：它**不保证以 `\0` 结尾**。`StringRef("abc", 2)` 传给 `printf("%s")` 会读出界。所以 LLVM 内部凡是要交给 C API 的地方一律 `S.c_str()`（`std::string`）或 `S.str()`——后者是一次堆分配，是 `StringRef` 最贵的操作，看到它就该想"能不能不转"。

`ArrayRef<T>`（`llvm/include/llvm/ADT/ArrayRef.h`）是同一思路的泛型版：`{const T *Data; size_t Length;}`。最常用的是切片：

```cpp
// llvm/include/llvm/ADT/ArrayRef.h:185
ArrayRef<T> slice(size_t N, size_t M) const {
  assert(N + M <= size() && "Invalid specifier");   // 断言文本就长这样
  return ArrayRef<T>(data() + N, M);
}
// :194
ArrayRef<T> drop_front(size_t N = 1) const { ... }
```

`slice` 返回的是**新视图**，不拷贝元素。代价是它指向原数组，原数组一改/一销毁，视图就悬空——所以 `ArrayRef` 的成员函数（如 `vec()` 之外的）都不返回 `ArrayRef` 指向临时。

### 3.2 带内联存储的容器：`SmallVector` / `SmallPtrSet`

```cpp
// llvm/include/llvm/ADT/SmallVector.h:592
template <typename T>
class SmallVectorImpl : public SmallVectorTemplateBase<T> { ... };
```

注意 `SmallVectorImpl` **没有 `N` 参数**——这正是它能当"任意内联容量的 SmallVector 的公共接口"的原因：函数签名写 `SmallVectorImpl<T> &`，既能接 `SmallVector<T, 4>` 也能接 `SmallVector<T, 0>`。类型阶梯是 `SmallVectorBase`（`:57`，三个指针）→ `SmallVectorTemplateCommon<T>`（`:125`，元素地址计算）→ `SmallVectorTemplateBase<T>`（`:338`，POD/非 POD 的 grow 分派）→ `SmallVectorImpl<T>`（`:592`）。

内存布局（`N=4`，`T` 是 8 字节）：

```text
+----------------------+  <-- 对象起始
| BeginX  (T*)         |  \
| EndX    (T*)         |   > SmallVectorBase，:57
| CapacityX (T*)       |  /
+----------------------+
| InlineElts[0..3]     |  <-- 4*8 = 32 字节，就在对象内部
+----------------------+
```

`BeginX` 在构造时指向 `InlineElts`。元素数超过 `N` 时 `grow()` 会 `malloc` 一块新内存、把 `BeginX` 改成指向堆——**从此 `InlineElts` 变成死区，但仍然占着对象空间**。所以 `SmallVector<T, 0>` 是合法的（纯堆分配，等价 `std::vector`），`MapVector` 的默认参数就用它（`llvm/include/llvm/ADT/MapVector.h:36`）。

**默认容量是算出来的，不是拍脑袋的。** `llvm/include/llvm/ADT/SmallVector.h:1169`：

```cpp
template <typename T> struct CalculateSmallVectorDefaultInlinedElements {
  static constexpr size_t kPreferredSmallVectorSizeof = 64;   // :1178
  static constexpr size_t value =
      detail::FirstInlinedCapacity<...>::value;               // :1234 附近
};
```

目标是**内联部分的总字节数不超过 64**。所以 `SmallVector<int>` 默认内联 16 个，`SmallVector<void*>` 默认 8 个。`SmallVector<T, N>` 显式给 `N` 时以 `N` 为准。

**什么时候不要用**：元素大（内联 64 字节的目标会让 `N` 变成 1，毫无意义）、元素数稳定大于 64 字节、或者对象会被大量拷贝（`SmallVector` 的拷贝构造要判断源是否内联，比 `std::vector` 多一个分支）。

`SmallPtrSet`（`llvm/include/llvm/ADT/SmallPtrSet.h:58`）是同样思路的哈希集合，但它的内联存储是**两个数组交替使用**：`SmallStorage` 和 `SmallSize` 一起构成"当前用哪块"。扩容时从内联数组切到堆数组，`:262` 的 `swap` 要处理两边状态。它只支持指针 key（直接用地址哈希），所以比 `DenseSet<void*>` 省一次哈希计算。

### 3.3 开放寻址哈希：`DenseMap` / `DenseSet` / `StringMap`

`DenseMap`（`llvm/include/llvm/ADT/DenseMap.h:831`）是**单数组开放寻址**，没有链表、没有节点分配。它的三个关键设计——注意本版本和很多老博客写的"哨兵 key + 墓碑"已经不是一回事：

1. **桶数组 + `Used` 位图**。`llvm/include/llvm/ADT/DenseMap.h:63` 定义 `using UsedT = uint32_t;`，每 bit 标记一个桶是否在用（`:72` 的 `used()`、`:75` 的 `setUsed()`、`:76` 的 `unsetUsed()`），位图和桶数组在同一块分配里（`:96`–`:105`）。因此 **key 不需要哨兵值，也不需要默认构造**：桶是裸内存，插入时 `placement new` 构造。
2. **删除用 Knuth Algorithm R 回移填补**。`eraseFromFilledBucket`（`:580`）沿探测链把后面的元素前移到空洞，**不留墓碑**；所以反复 insert/erase 不会像老实现那样让探测链越积越长。
3. **哈希质量仍是命门**。开放寻址对哈希质量极度敏感，一次坏哈希就退化成 O(n)；迭代顺序按桶下标扫描，扩缩容后会变。

`DenseSet` 是 `DenseMap<T, std::nullptr_t>` 的薄包装。`SmallDenseMap`（`:972`）在内联 `N` 个桶后切到堆。

**`StringMap`**（`llvm/include/llvm/ADT/StringMap.h:125`）解决"key 是视图、map 要长期持有"的生命周期问题：它**把 key 拷贝进自己管理的 `StringMapEntry`**，条目本身用 `StringMapEntryBase **TheTable`（`:39`）的桶数组 + 每个条目的变长尾部存字符串。于是 key 的所有权归 map，`operator[]` 传入的临时 `StringRef` 不会悬空。`StringRef` 本身其实可以做 `DenseMap` 的 key（`llvm/include/llvm/ADT/StringRef.h:959` 提供了 `DenseMapInfo<StringRef>`），但 map 不会替你延长 key 的寿命。

**什么时候不要用 `DenseMap`**：key 的哈希函数很差、需要稳定迭代顺序（顺序随扩缩容变化）、或者 key 是 `std::string`（每次查找都要构造临时对象，应该用 `StringMap`）。

### 3.4 双容器：`MapVector` / `SetVector`

```cpp
// llvm/include/llvm/ADT/MapVector.h:36
template <typename KeyT, typename ValueT,
          typename MapType = DenseMap<KeyT, unsigned>,
          typename VectorType = SmallVector<std::pair<KeyT, ValueT>, 0>>
class MapVector { ... };
```

结构是"`DenseMap<key, index>` + `SmallVector<pair<key,value>>`"。查找走 map（O(1)），迭代走 vector（稳定插入顺序）。代价是**内存翻倍**、**插入比 `DenseMap` 多一次 push_back**、**删除会打洞**（它不支持 erase，只能重建）。

`SetVector`（`llvm/include/llvm/ADT/SetVector.h:57`）同理，`set_type` + `vector_type`（`:70`/`:71`）。典型用途：pass 的 worklist——既要"去重"（集合语义），又要"按发现顺序处理"（确定性输出）。

**什么时候不要用**：你不需要顺序时，纯 `DenseMap` 更省；你需要频繁删除时，这两个都不能用。

### 3.5 侵入式容器：`ilist`

`ilist` 的细节见 02 篇 3.3 节。这里只补一句选型判据：**`ilist` 只在"节点必须在容器里、且节点自己要能 O(1) 摘除自己"时用**。业务代码里的对应场景是"可取消的任务队列"、"订阅者列表"，不是"临时收集一堆结果"。

`IntrusiveRefCntPtr`（`llvm/include/llvm/ADT/IntrusiveRefCntPtr.h:98`）是另一类侵入式设施：

```cpp
void Retain() const { ++RefCount; }              // :98
void Release() const { if (--RefCount == 0) delete this; }  // :100
```

被管理的类自己提供 `Retain`/`Release`（`:55` 的注释写明这是唯一要求）。因此**没有 `make_shared` 那种合并分配**，但也没有 `weak_ptr`。多线程版本是 `ThreadSafeRefCountedBase`（`:108`），`Retain` 用 `fetch_add(1, relaxed)`（`:131`）。

`:145` 的注释特意说明：任何有 `Retain`/`Release` 的类型都能套进来——这是 LLVM 对 `shared_ptr` 的"最小替代"，用于 `LLVMContext` 之外的少量共享对象。日常 IR 里不用它（见 02 篇 3.1 节）。

### 3.6 `APInt` / `APFloat`：任意精度数值

`APInt` 的内存模型就一条判据（`llvm/include/llvm/ADT/APInt.h:323`）：

```cpp
bool isSingleWord() const { return BitWidth <= APINT_BITS_PER_WORD; }
```

`APINT_BITS_PER_WORD`（`:86`）在 64 位平台是 64。所以 `i32`、`i64` 的常量**完全内联**在一个 `uint64_t` 里（`:132` 的 `U.VAL = val`），超过 64 位的（`i128`、`i256`）才会 `new WordType[]`，析构时 `delete[] U.pVal`（`:193`）。

这个设计让 `i64` 的加减和原生 `int64_t` 一样快，只在真的需要大整数时才付堆代价。代价是**每个 `APInt` 都要判 `isSingleWord()`**——`:375`/`:382`/`:391`/`:407` 全是这种分支。

`APFloat`（`llvm/include/llvm/ADT/APFloat.h:1056`，`:150` 是它的公共基类 `APFloatBase`）复用同一套 `fltSemantics` 描述符：`semIEEEsingle`（`:270`）、`semIEEEdouble`、`x87DoubleExtended`、`semPPCDoubleDouble` 等。`:163`/`:164` 的 `S_IEEEsingle`/`S_IEEEdouble` 是**语义参数表**，把"指数位宽、尾数位宽、是否支持 NaN 载荷"抽成数据，于是 `APFloat` 的加减乘除代码只写一份，跑遍所有 float 格式。

`:109`–`:124` 的注释解释了 NaN 的编码：significand 的高位放 quiet/signaling 位，不用 `std::isnan`——因为 LLVM 要能表达 x87 的 pseudo-NaN 和 Apple 的 special NaN。

### 3.7 RTTI：`classof` 的两种合法形态

`isa` 最终落到 `To::classof(&Val)`（`Casting.h:64`）。`classof` 必须能被这样调用，因此签名只有两种常见形态：

| 形态 | 例子 | 适用 |
|---|---|---|
| `static bool classof(const T *)` | `Instruction::classof` | 绝大多数类，参数是最终基类指针 |
| 模板化 `classof` | `ExtensibleRTTI.h:145` 的 `template <typename T> static bool classof(const T *R)` | 开放类层次，转发给 `isA<ThisT>()` |

注意 "值类型用 `classof(const T &)`" 并不是 LLVM 的约定：`Casting.h` 的 `isa_impl` 永远传地址，引用形态的 `classof` 在全树几乎不存在，不要照搬。

`isa_impl_wrap`（`Casting.h:123`）负责"`From` 比 `To` 更底层"的情况：它先手工做 `static_cast<const FromTy*>` 把指针调整到 `classof` 期望的类型，再调 `classof`。这就是多继承下 `cast` 仍然正确的原因——`static_cast` 会调整 `this` 偏移。

`cast_convert_val`（`:202`）做最后一步：`static_cast<To*>(Val)`。**它不检查**，所以 `cast` 在 `NDEBUG` 下完全不做验证；`dyn_cast` 才走 `isa` 判断后返回 `nullptr`。

`dyn_cast_or_null` 是 `dyn_cast` 的变体：值为 `nullptr` 时直接返回 `nullptr` 而不崩。新版还有 `cast_if_present`（语义接近 `dyn_cast_or_null` 但断言非空），选型见 3.12 的表。

### 3.8 错误处理：`Error` / `Expected<T>` / `ErrorOr<T>`

LLVM 全局关闭异常（`LLVM_ENABLE_EH=OFF`）。理由有三：编译器的错误必须**带上下文**（哪个文件第几行），而 `std::exception` 的 `what()` 只有一个字符串；异常会在热路径上插 `landingpad`，破坏优化；跨 DSO 传播异常依赖 ABI，发行版怕。

`Error` 的核心是"**必须被检查**"。实现靠三处：

```cpp
// llvm/include/llvm/Support/Error.h:240
explicit operator bool() {
  setChecked(getPtr() == nullptr);   // 成功态 = 已检查；失败态反而清位
  return getPtr() != nullptr;        // true 表示"这是错误"
}

// :232  析构函数
~Error() { assertIsChecked(); }

// :268  assertIsChecked 的函数体
void assertIsChecked() {
#if LLVM_ENABLE_ABI_BREAKING_CHECKS
  if (LLVM_UNLIKELY(!getChecked() || getPtr()))
    fatalUncheckedError();
#endif
}
```

`getChecked()` 这一位记录"是否已检查"：**成功态**调用 `operator bool` 会自动置位，**失败态**调用反而清位（错误对象还没被处理）。析构时 `assertIsChecked()` 只要看到"未检查"或"负载还在"（`getPtr()` 非空）就 `fatalUncheckedError()` 终止进程。真正让错误对象通过检查的是**消费负载**：`consumeError`（`:1106`）、`toString(Error)`、`handleAllErrors` 最终都走私有 `takePayload()`（`:314`），那里才 `setChecked(true)`。所以 must-check 的强制力不是"必须看一眼 bool"，而是"必须把负载拿走"。

**`Expected<T>` 的 `= delete`**：`llvm/include/llvm/Support/Error.h:521` 有一条

```cpp
Expected(ErrorSuccess) = delete;
```

它挡住的是 `Expected<Foo> E = Error::success();` 这种写法——那会让"成功但没值"和"失败"两种状态混在同一个构造路径上。必须显式写 `Expected<Foo> E(Foo{...})` 或 `E = Foo{...}`。这是用**删除重载**在类型层面消灭歧义，比运行时 assert 强。

`ErrorOr<T>`（`llvm/include/llvm/Support/ErrorOr.h:56`）是更老的接口，携带 `std::error_code` 而不是 `Error`。`operator bool`（`:145`）、`getError()`（`:152`）。新代码一律用 `Expected`；`ErrorOr` 只出现在 `MemoryBuffer`、文件系统这些老 API 里。

**不会检查怎么办**：`consumeError`（`Error.h:1106`）。它明确表示"我知道这是错误，我选择丢弃"，是显式放弃检查的唯一合法写法。看到 `consumeError` 就说明这里在吞错误——review 时该问为什么。

### 3.9 字符串与输出：`Twine` / `raw_ostream` / `formatv`

`Twine`（`llvm/include/llvm/ADT/Twine.h:82`）是一棵**延迟拼接的表达式树**：

```cpp
class Twine {
  Child LHS, RHS;                    // :157 / :161
  NodeKind LHSKind = EmptyKind,      // :166
           RHSKind = EmptyKind;
};
```

`Twine("a") + Twine(1) + Twine("b")` 在栈上建三个节点，**一个字节都没分配**。真正拼成字符串发生在 `Twine::str()` 或 `raw_ostream::operator<<(const Twine&)`。`:55`–`:80` 的注释解释了节点种类：`NullKind`/`EmptyKind`/`TwineKind`（嵌套）/`CStringKind`/`StdStringKind`/`PtrAndLengthKind`/`StringLiteralKind`/`FormatvObjectKind`。

**生命周期陷阱**：`Twine` 只持有**指针**，不持有数据。所以

```cpp
Twine bad() {
  std::string S = compute();
  return Twine(S);          // S 在 return 时销毁，Twine 悬空
}
raw_ostream &out = ...;
out << (Twine("x") + Twine(computeTemp()));   // 临时 std::string 活到语句末，安全
```

规则：**`Twine` 只能活在单个完整表达式内**，绝不能存进变量、不能跨语句、不能作为返回值。这是它换"零分配拼接"付的唯一代价。

`raw_ostream`（`llvm/include/llvm/Support/raw_ostream.h`）是 LLVM 的输出基类，`operator<<` 有大量重载（`:204` char、`:225` StringRef、`:254` const char*、`:274`–`:277` 各整数）。它不格式化、不带 locale，比 `iostream` 快一个数量级。

`formatv`（`llvm/include/llvm/Support/FormatVariadic.h:247`）补上格式化：`formatv("{0} {1} {0}", "a", "bb")`（`:213` 的注释给了这个例子），位置参数可以重复引用。它返回一个可写进 `raw_ostream` 的对象，不返回 `std::string`，所以也不分配。

`StringExtras.h` 是一堆小工具：`toStringRef(bool)`（`:56`）把 bool 转成 `"true"/"false"` 的 `StringRef`（不分配），`toHex(ArrayRef<uint8_t>, ...)`（`:196`）做十六进制编码。

### 3.10 命令行与调试设施

**`cl::opt`**（`llvm/include/llvm/Support/CommandLine.h:1470`）：

```cpp
class opt : public Option, public opt_storage<DataType, ExternalStorage, isClass> {
  ParserClass Parser;
  ...
};
```

它是一个**全局对象**——在静态初始化期注册到全局 `cl` 注册表，`main()` 里调 `cl::ParseCommandLineOptions` 统一解析，解析结果直接写回 `opt` 对象的存储。所以写法是：

```cpp
static cl::opt<bool> Verbose("v", cl::desc("verbose"), cl::cat(MyCat));
// 之后任意位置直接读 Verbose（隐式转换到 bool）
```

代价：**全局构造顺序问题**（所以 `cl::opt` 的构造必须不依赖别的全局）、**不能在库的单元测试里随便用**（`Parser` 会在静态期注册，测试进程会拿到一堆无关选项）、**没有"每个子命令独立选项集"**（LLVM 用 `cl::SubCommand` 补救）。`OptionCategory`（`:181`）只影响 `--help` 的分组显示。

**`STATISTIC`**（`llvm/include/llvm/ADT/Statistic.h:168`）：注意它在 `ADT/` 不在 `Support/`。这是一个**指针链式的全局统计注册**：每个 `STATISTIC(X, "desc")` 展开出一个 `TrackingStatistic`，构造时把自己挂到链表头，`-stats` 时统一打印。

**`LLVM_DEBUG`**（`llvm/include/llvm/Support/Debug.h:74`）：

```cpp
#define LLVM_DEBUG(X) do { if (::llvm::DebugFlag && ::llvm::isCurrentDebugType(TYPE, 1)) { X; } } while (false)
```

`TYPE` 来自 `#define DEBUG_TYPE "my-pass"`（`:13`/`:15` 的注释要求每个文件自己定义）。`isCurrentDebugType`（`:45`）比对 `-debug-only=` 给的字符串。`NDEBUG` 下它直接定义成 `(false)`（`:80`），整个分支被编译器删掉。

**`llvm_unreachable`**（`llvm/include/llvm/Support/ErrorHandling.h:164`）在断言构建下调 `llvm_unreachable_internal`（`:141`）打印文件行号并 abort；`NDEBUG` 下由 `-DLLVM_UNREACHABLE_OPTIMIZE` 决定是给优化器一个 `__builtin_unreachable` 提示（默认，让代码更快但一旦到达就是 UB）还是 `__builtin_trap`（`:145`–`:163` 的注释在讲这个取舍）。

**`report_fatal_error`**（`:63`）是"已知不可恢复"的显式出口，比 `assert(false)` 好在：Release 下仍有效、错误信息进入诊断系统。

### 3.11 ADT 选型决策表

| 场景 | 该用哪个 | 为什么 |
|---|---|---|
| 只读字符串参数 | `StringRef` | 零拷贝，隐式接受 `const char*`/`std::string`/`string_view` |
| 需要存储/返回字符串 | `std::string` | `StringRef` 不拥有数据 |
| 只读数组参数 | `ArrayRef<T>` | 同时接受 `vector`/`array`/C 数组/initializer_list |
| 元素数 <16 且生命周期短 | `SmallVector<T>` | 免堆分配，默认内联 64 字节 |
| 元素数不确定且很大 | `std::vector<T>` | `SmallVector` 的内联区会白占栈 |
| 小集合去重、只看"在不在" | `SmallPtrSet` / `SmallDenseSet` | 内联哈希，无节点分配 |
| 大 map、key 是整数/指针 | `DenseMap` | 开放寻址，无节点分配 |
| key 是字符串且要存下来 | `StringMap` | key 拷贝进条目，无悬空 |
| 需要稳定迭代顺序的 map | `MapVector` | map 查 + vector 顺序 |
| 需要去重又要保序的列表 | `SetVector` | 同上，集合语义 |
| 在遍历中可能删除元素 | `make_early_inc_range`（`STLExtras.h:633`） | 解引用前已推进 |
| 可失败的操作 | `Expected<T>` | 必须检查，携带上下文 |
| 老 API 的错误码 | `ErrorOr<T>` | 只读兼容，不要新增 |
| 条件转换类型 | `dyn_cast<T>` / `dyn_cast_or_null` | 失败返回 null，不崩 |
| 确定类型、失败即 bug | `cast<T>` | 零开销，NDEBUG 下不检查 |
| 构造后不再变的共享对象 | `IntrusiveRefCntPtr` | 无 `weak_ptr`，计数可非原子 |
| 延迟拼接日志 | `Twine`（仅限单表达式） | 零分配，但不拥有数据 |

---

## 4. 一次真实执行路径

以 `opt -passes=instcombine -debug-only=instcombine in.ll` 为例，这条路径把本篇所有设施串起来。

### 4.1 命令行解析

```cpp
// llvm/tools/opt/opt.cpp 顶部
static cl::opt<std::string> PassPipeline("passes", cl::desc("..."));   // CommandLine.h:1470
static cl::opt<std::string> InputFilename(cl::Positional, ...);
```

`main()` 里 `cl::ParseCommandLineOptions(argc, argv, "...")`。解析器按注册顺序匹配，`-passes=` 的值写进 `PassPipeline` 的存储。

### 4.2 错误传播（错误路径）

```cpp
// 大致形状，真实代码在 llvm/tools/opt/opt.cpp
Expected<std::unique_ptr<Module>> M = parseAssemblyFile(InputFilename);
if (!M) {
  errs() << "parse error: " << toString(M.takeError()) << "\n";
  return 1;
}
```

`parseAssemblyFile` 返回 `Expected<...>`（`llvm/include/llvm/AsmParser/Parser.h:50`）。`if (!M)` 触发 `Expected::operator bool`（`Error.h:574`），内部把 `Checked` 置位。`takeError()`（`:612`）把 `Error` 摘出来，`toString(Error)` 把它渲染成字符串——这一步消费了 `Error`，析构时 `assertIsChecked` 才会通过。**少写 `takeError()` 直接返回，进程会在析构时 abort**，这就是 must-check 的强制力。

### 4.3 调试输出

```cpp
// llvm/lib/Transforms/InstCombine/InstructionCombining.cpp
#define DEBUG_TYPE "instcombine"
...
LLVM_DEBUG(dbgs() << "IC: Visiting: " << I << "\n");
```

`-debug-only=instcombine` 让 `isCurrentDebugType("instcombine")` 返回 true，`LLVM_DEBUG` 的条件成立，`dbgs()`（一个全局 `raw_ostream`）把指令打印出来。`<< I` 走的是 `Instruction` 的 `operator<<`，后者内部用 `raw_string_ostream` + `AsmWriter`。

### 4.4 统计

```cpp
STATISTIC(NumCombined, "Number of insts combined");
```

`-stats` 时统一输出。`TrackingStatistic` 的构造发生在静态初始化期，所以 `opt` 启动时统计项已全部注册。

### 4.5 打印

`-S` 时走 `Module::print`（`llvm/lib/IR/AsmWriter.cpp:5115`），`raw_ostream` 把文本写到 `outs()` 或文件。

这条链说明一件事：**ADT/Support 不是"底层工具"，它就是程序骨架**。`opt` 的 main 里几乎每一行都是本篇的某个设施。

---

## 5. 为什么这样设计

### 5.1 候选方案 A：用 `std::string_view` 代替 `StringRef`

`string_view` 在 C++17 已经能覆盖 90% 的 `StringRef` 场景（`StringRef.h:107` 就是为互操作加的隐式转换）。**被否决的理由**：`StringRef` 还有 `equals_insensitive`（`:170`）、`starts_with(StringRef)`（`:258`）等几十个便利方法；更重要的是 `LLVM_LIFETIME_BOUND`（`:94`）——在 C++17 时代 `string_view` 没有这个属性，悬空检测能力上 `StringRef` 更强。等到 LLVM 升到 C++20+ 才可能考虑合并，但那时 `StringRef` 已经渗透到 ABI 里了。

### 5.2 候选方案 B：用 `std::variant<Error, T>` 代替 `Expected<T>`

`std::variant` 语义上完全够用。**被否决的理由**：`variant` 不强制检查——`Expected` 的析构断言（`Error.h:232`/`268`）是 `variant` 给不了的；而且 `Expected` 提供 `takeError()`、`moveInto()` 这些 ergonomic 接口，`variant` 需要手写 `visit`。代价是 `Expected` 不能作为 `constexpr` 类型、不能用 `= default` 拷贝（它故意删掉了一些构造，见 `:521`）。

### 5.3 候选方案 C：用 `folly::small_vector` 那类"编译期算内联容量"的成熟实现

`CalculateSmallVectorDefaultInlinedElements`（`SmallVector.h:1169`）的逻辑和 folly 的几乎一样。**如果 LLVM 是今天从零开始，大概率会直接用 `llvm::SmallVector` 之外的第三方实现**。实际没这么做，原因是 `SmallVector` 从 2008 年就在，它的 API 形状（`SmallVectorImpl<T>` 作为"引用任意 SmallVector 的基类"，`:592`）被大量代码依赖——这个 `Impl` 基类是 LLVM 特有的设计，允许函数签名写 `SmallVectorImpl<T>&` 从而同时接受不同内联容量的 `SmallVector<T, N>`。第三方实现没有这个。

### 5.4 候选方案 D：用 `std::error_code` 统一错误处理（即全部走 `ErrorOr`）

C++ 标准库风格。**被否决的理由**：`error_code` 只有一个整数，装不下"第 3 行第 7 列遇到了意外的 `}`"这种上下文。LLVM 需要 `Error` 的 `ErrorInfo` 载荷（`Error.h:354`）来携带任意结构。代价是 `Error` 必须在错误路径上分配（`ErrorInfo` 是堆对象），所以 LLVM 的错误处理**不能用于热路径**——这也是为什么 `isa`/`cast` 不用 `Expected` 而用 assert。

### 5.5 这套设计的代价

**代价一：`StringRef` 的隐式构造是双刃剑。** `void f(StringRef)` 能接受 `std::string` 临时对象，而 `f` 内部如果存下这个 `StringRef`，就悬空了。`LLVM_LIFETIME_BOUND` 只能在 Clang 下报警，GCC 用户拿不到保护。LLVM 的缓解办法是"函数参数一律 `StringRef`，类的成员一律 `std::string`"，靠纪律而非类型系统。

**代价二：`SmallVector` 的对象体积大。** 一个 `SmallVector<int>` 占 24（头部）+ 64（内联）= 88 字节，不管里面装了几个元素。所以**不要把它放在会被大量复制的结构体里**，也不要放在递归深度大的栈帧里。

**代价三：`DenseMap` 的 `erase` 是搬运，不是打标记。** 删除会沿探测链把后续元素前移（Knuth R），链越长搬得越多；大批量删除后 `clear()` 还可能触发 `shrink_and_clear()`（`DenseMap.h:202`）重新分配。LLVM 的对策是"能不 erase 就不 erase，批量重算时直接重建 map"。业务代码里如果确实要频繁删，用 `std::unordered_map` 更稳（代价是节点分配）。

**代价四：`Twine` 的生命周期规则没有编译期检查。** `LLVM_LIFETIME_BOUND` 同样只能覆盖一部分。真正安全的做法是"只在 `<<`/`str()` 的实参位置构造 Twine"，绝不赋给变量。

---

## 6. 可迁移到你自己项目的结论

> 副标题：把这些抄进你的业务代码。

四条可以立刻落地的规则，每条给正反例。

### 6.1 参数用 `StringRef`，成员用 `std::string`

```cpp
// 反例：调用方必须构造 std::string，哪怕手里只有一个字面量
void set_name(const std::string &name);        // set_name("abc") 分配一次

// 反例：模板化会炸出 N 份实例
template <typename S> void set_name(const S &name);

// 正例
void set_name(llvm::StringRef name);           // 字面量/string/view 全免费
std::string Name;                              // 存下来的一定是 std::string
```

判据很简单：**函数体内不越过当前语句的字符串，用 `StringRef`；要存进对象或跨线程，用 `std::string`**。

### 6.2 `ArrayRef<T>` 代替 `const std::vector<T>&`

```cpp
// 反例：调用方有 std::array 或 C 数组时被迫拷贝进 vector
void process(const std::vector<Item> &items);

// 正例：vector / array / 裸数组 / initializer_list 全部零成本
void process(llvm::ArrayRef<Item> items);
```

`ArrayRef` 的代价是它**不拥有数据**，所以函数不能返回它指向参数的视图给外部；也不能在函数里 `push_back` 到参数上（没有 `push_back`）。

### 6.3 `Expected<T>` 代替异常或 `bool + out 参数`

```cpp
// 反例：错误被静默忽略，调用方忘了检查
bool parse(const std::string &in, Config &out);

// 反例：异常在 embedded / -fno-exceptions 下不可用
Config parse(const std::string &in);           // throws

// 正例：不检查 = 析构时 abort，强制力来自类型
llvm::Expected<Config> parse(llvm::StringRef in);

auto C = parse(text);
if (!C) return C.takeError();                  // 必须消费
use(*C);
```

要注意两点：`Expected<T>` 的错误路径**会分配**，不要用在对延迟敏感的地方；`Expected<void>` 不合法，无返回值的失败用 `llvm::Error`。

### 6.4 `SmallVector` 代替短生命周期 vector

```cpp
// 反例：热循环里每次迭代分配一次
for (auto &BB : F)
  std::vector<Instruction *> Worklist;         // malloc/free 各一次

// 正例：绝大多数基本块里待处理指令不超过 8 条
for (auto &BB : F) {
  llvm::SmallVector<Instruction *, 8> Worklist;
  ...
}
```

判据：**元素数有经验上界（哪怕只是 95% 分位）、生命周期在一个作用域内、元素数大于 0**。反过来，如果容器要 `return` 给调用方、或者元素数可能到几千，用 `std::vector`——`SmallVector` 的内联区会被浪费，且它的 `grow` 策略比 `std::vector` 保守。

### 6.5 一条额外的纪律：`llvm_unreachable` 只用于"逻辑上不可能"

```cpp
switch (Kind) {
case Kind::A: return 1;
case Kind::B: return 2;
}
llvm_unreachable("unknown Kind");             // 枚举加值时这里会 abort，正是想要的
```

不要用它代替"输入不合法"的检查——那是 `report_fatal_error` 或 `Expected` 的职责。`llvm_unreachable` 在 `NDEBUG` 下是 UB 提示，用它处理可达路径等于埋雷。

---

## 源码锚点

> 按主题分组。每组回答一个读者问题；同一组内按"先常用后冷门"排。

| 文件:行号 | 看什么 |
|---|---|
| **A. StringRef / ArrayRef：零拷贝视图** | |
| `llvm/include/llvm/ADT/StringRef.h:94` | `LLVM_LIFETIME_BOUND` 的隐式构造，悬空检测的入口 |
| `llvm/include/llvm/ADT/StringRef.h:98` | 显式给长度的构造，避开 strlen |
| `llvm/include/llvm/ADT/StringRef.h:107` | 从 `std::string_view` 隐式转换（互操作） |
| `llvm/include/llvm/ADT/ArrayRef.h:185` | `slice(N, M)` 返回新视图，不拷贝 |
| **B. SmallVector / SmallPtrSet：内联存储** | |
| `llvm/include/llvm/ADT/SmallVector.h:57` | `SmallVectorBase`：三个指针就是全部状态 |
| `llvm/include/llvm/ADT/SmallVector.h:125` | `SmallVectorTemplateCommon<T>`：元素地址计算 |
| `llvm/include/llvm/ADT/SmallVector.h:338` | `SmallVectorTemplateBase<T>`：POD/非 POD 的 grow 分派 |
| `llvm/include/llvm/ADT/SmallVector.h:592` | `SmallVectorImpl<T>`（无 `N`），可作函数参数统一不同内联容量 |
| `llvm/include/llvm/ADT/SmallVector.h:1177` | `kPreferredSmallVectorSizeof = 64`，默认容量的来历 |
| `llvm/include/llvm/ADT/SmallPtrSet.h:58` | `SmallPtrSetImplBase`：内联/堆两套存储交替使用 |
| `llvm/include/llvm/ADT/SmallPtrSet.h:262` | `swap` 要同时处理两边的内联状态 |
| **C. DenseMap / StringMap / MapVector / SetVector：哈希与组合** | |
| `llvm/include/llvm/ADT/DenseMap.h:63` | `UsedT` 位图：桶是否占用靠位标记，不再用哨兵 key |
| `llvm/include/llvm/ADT/DenseMap.h:831` | 开放寻址主实现 |
| `llvm/include/llvm/ADT/DenseMap.h:972` | `SmallDenseMap` 的内联桶 |
| `llvm/include/llvm/ADT/DenseMap.h:580` | `eraseFromFilledBucket`：Knuth R 回移，删除不留墓碑 |
| `llvm/include/llvm/ADT/DenseMap.h:202` | `shrink_and_clear`：稀疏时整表缩容 |
| `llvm/include/llvm/ADT/DenseMapInfo.h:51` | `DenseMapInfo` 主模板：只要求 hash / isEqual |
| `llvm/include/llvm/ADT/DenseMapInfo.h:58` | 指针特化：直接对地址做 mix |
| `llvm/include/llvm/ADT/StringRef.h:959` | `DenseMapInfo<StringRef>`：视图也能当 key |
| `llvm/include/llvm/ADT/StringMap.h:125` | `StringMap`：key 拷贝进条目的实现 |
| `llvm/include/llvm/ADT/StringMap.h:39` | `TheTable`：桶数组，条目带变长尾部 |
| `llvm/include/llvm/ADT/MapVector.h:38` | map + vector 的组合方式 |
| `llvm/include/llvm/ADT/SetVector.h:57` | 去重 + 保序 |
| **D. 侵入式容器与引用计数** | |
| `llvm/include/llvm/ADT/IntrusiveRefCntPtr.h:98` | `Retain`/`Release` 的最小契约 |
| `llvm/include/llvm/ADT/IntrusiveRefCntPtr.h:108` | `ThreadSafeRefCountedBase`：原子计数版本 |
| `llvm/include/llvm/ADT/IntrusiveRefCntPtr.h:145` | 注释：任何有 Retain/Release 的类型都能套 |
| **E. APInt / APFloat：任意精度数值** | |
| `llvm/include/llvm/ADT/APInt.h:323` | `isSingleWord`：内联/堆的分界 |
| `llvm/include/llvm/ADT/APInt.h:193` | 大整数析构时 `delete[] U.pVal` |
| `llvm/include/llvm/ADT/APFloat.h:1056` | `APFloat` 本体（`:150` 是公共基类 `APFloatBase`） |
| `llvm/include/llvm/ADT/APFloat.h:163` | float 格式抽成数据表 |
| **F. Casting / RTTI** | |
| `llvm/include/llvm/Support/Casting.h:64` | `isa_impl::doit` 只有一句 `classof` |
| `llvm/include/llvm/Support/Casting.h:69` | 基类→派生的编译期特化，零调用 |
| `llvm/include/llvm/Support/Casting.h:123` | `isa_impl_wrap`：多继承的指针调整 |
| `llvm/include/llvm/Support/Casting.h:202` | `cast_convert_val`：`cast` 的真实动作，不检查 |
| `llvm/include/llvm/Support/ExtensibleRTTI.h:145` | 模板 `classof` 转发给 `isA<ThisT>()` |
| **G. Error / Expected / ErrorOr：错误处理** | |
| `llvm/include/llvm/Support/Error.h:232` | `~Error()` 只能靠 `assertIsChecked` 兜底 |
| `llvm/include/llvm/Support/Error.h:240` | `operator bool`：成功置 checked，失败清 checked |
| `llvm/include/llvm/Support/Error.h:268` | must-check 的实现（`getChecked()` 位 + `fatalUncheckedError`） |
| `llvm/include/llvm/Support/Error.h:314` | `takePayload`：取走负载时才 `setChecked(true)` |
| `llvm/include/llvm/Support/Error.h:521` | `Expected(ErrorSuccess) = delete`：删除重载消灭歧义 |
| `llvm/include/llvm/Support/Error.h:1106` | `consumeError`：显式吞错误的唯一合法写法 |
| `llvm/include/llvm/Support/ErrorOr.h:56` | 老接口，携带 `std::error_code` |
| **H. 字符串与输出** | |
| `llvm/include/llvm/ADT/Twine.h:159` | `Child LHS` / `RHS`：只存指针，不存数据 |
| `llvm/include/llvm/ADT/Twine.h:55` | 注释：Twine 为什么最多只有两个 child |
| `llvm/include/llvm/Support/raw_ostream.h:225` | `operator<<(StringRef)`：不经过 `std::string` |
| `llvm/include/llvm/Support/FormatVariadic.h:247` | `formatv` 的位置参数格式 |
| **I. 调试、统计与命令行** | |
| `llvm/include/llvm/ADT/Statistic.h:168` | `STATISTIC` 宏；注意在 ADT 不在 Support |
| `llvm/include/llvm/Support/Debug.h:74` | `LLVM_DEBUG` 宏体，两个条件的与 |
| `llvm/include/llvm/Support/Debug.h:80` | `NDEBUG` 下定义成 `(false)` |
| `llvm/include/llvm/Support/ErrorHandling.h:141` | `llvm_unreachable_internal` 声明 |
| `llvm/include/llvm/Support/ErrorHandling.h:151` | 注释：`LLVM_UNREACHABLE_OPTIMIZE` 的两种取舍 |
| `llvm/include/llvm/Support/CommandLine.h:1470` | `cl::opt` 的双基类结构 |
| `llvm/include/llvm/ADT/STLExtras.h:577` | `early_inc_iterator_impl` 的实现 |
| `llvm/include/llvm/ADT/STLExtras.h:633` | `make_early_inc_range`：遍历中删除的安全做法 |
