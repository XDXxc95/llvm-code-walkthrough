# 科研工位：在 LLVM 里加一个自己的 Pass

> 目标：把「改 IR」变成一个 3 分钟就能跑完的循环。
> 工位已经在 `study` 分支上建好，`opt` 里可以直接用 `-passes=my-stats` / `-passes=my-mark`。

## 一、工人位由 6 个触点组成

```
llvm/include/llvm/Transforms/MyResearch/MyResearch.h     ← 分析 + Pass 的声明
llvm/lib/Transforms/MyResearch/MyResearch.cpp            ← 实现
llvm/lib/Transforms/MyResearch/CMakeLists.txt            ← 编成 LLVMMyResearch 组件
llvm/lib/Transforms/CMakeLists.txt                       ← add_subdirectory(MyResearch)
llvm/lib/Passes/PassRegistry.def                         ← 登记名字（Pass 一行、分析一行）
llvm/lib/Passes/PassBuilder.cpp                          ← #include 头文件（名字才进 opt）
llvm/lib/Passes/CMakeLists.txt                           ← LINK_COMPONENTS 里加 MyResearch
llvm/test/Transforms/MyResearch/*.ll                     ← lit 测试
```

少任何一个都会失败，且报错位置和真正原因往往不在同一处：

| 漏掉哪一步 | 症状 |
|---|---|
| `add_subdirectory` | CMake 根本不编你的 .cpp，`ninja opt` 显示 "no work" |
| `PassRegistry.def` 的 `FUNCTION_PASS` | `opt: unknown pass name 'my-stats'` |
| `PassRegistry.def` 的 `FUNCTION_ANALYSIS` | 运行断言 `This analysis pass was not registered prior to being queried` |
| `PassBuilder.cpp` 的 include | 编译期报 `MyStatsPass` 未声明 |
| `LINK_COMPONENTS` | 链接期大量 undefined reference |
| lit 测试 | 改了行为没人发现 |

## 二、工位里已有的两个 Pass

### `my-stats`（只读，演示「拿分析」）

```bash
cd ~/llvm/build-dbg
./bin/opt -passes=my-stats -disable-output ../llvm/test/Transforms/MyResearch/stats.ll
# [my-stats] simple: blocks=1 insts=3 calls=0
# [my-stats] with_call: blocks=2 insts=5 calls=1
```

它做的事：从 `FunctionAnalysisManager` 取 `FunctionStatsAnalysis` 的结果，打印到 stderr，返回 `PreservedAnalyses::all()`。

### `my-mark`（改写，演示「改 IR + 声明失效」）

```bash
./bin/opt -passes=my-mark -my-mark-threshold=2 -S ../llvm/test/Transforms/MyResearch/mark.ll | tail -3
# attributes #0 = { "my-research"="marked" }
```

它做的事：基本块数 ≥ `-my-mark-threshold` 的函数加一个自定义属性；改了 IR 所以返回 `PreservedAnalyses::none()`。

## 三、写新 Pass 的固定套路

1. 在 `MyResearch.h` 里加声明：

   ```cpp
   class MyLoopPass : public PassInfoMixin<MyLoopPass> {
   public:
     PreservedAnalyses run(Loop &L, LoopAnalysisManager &AM,
                           LoopStandardAnalysisResults &AR, LPMUpdater &U);
   };
   ```

2. 在 `MyResearch.cpp` 里写实现，最后三选一返回：

   ```cpp
   return PreservedAnalyses::all();                       // 没改
   PreservedAnalyses PA; PA.preserve<DominatorTreeAnalysis>(); return PA;  // 改了但某些分析仍有效
   return PreservedAnalyses::none();                      // 改得比较狠
   ```

3. 在 `PassRegistry.def` 对应段落加一行（模块/函数/循环/…各有自己的宏）：

   ```cpp
   FUNCTION_PASS("my-loop", MyLoopPass())
   ```

4. 加一个 lit 测试（见下一节），`ninja opt` + `llvm-lit` 验证。

5. 加命令行旋钮：

   ```cpp
   static cl::opt<bool> Aggressive("my-aggressive", cl::init(false), cl::Hidden,
                                   cl::desc("开启激进模式"));
   ```

   用 `-my-aggressive` 传入；`cl::Hidden` 让 `opt --help` 保持干净，`-help-hidden` 能看到。

## 四、测试怎么写

`llvm/test/Transforms/MyResearch/stats.ll` 的做法（只读 Pass，输出在 stderr）：

```llvm
; RUN: opt -passes=my-stats -disable-output < %s 2>&1 | FileCheck %s
; CHECK: [my-stats] simple: blocks=1 insts=3 calls=0
```

`mark.ll` 的做法（改写 Pass，检查 IR）：

```llvm
; RUN: opt -passes=my-mark -my-mark-threshold=2 -S < %s | FileCheck %s
; CHECK: attributes #{{[0-9]+}} = { {{"?}}my-research{{"?}}="marked" }
```

跑：

```bash
cd ~/llvm/build-dbg
./bin/llvm-lit -sv ../llvm/test/Transforms/MyResearch/          # 只跑这一组，0.3 秒
./bin/llvm-lit -sv ../llvm/test/Transforms/InstCombine/add.ll   # 单个文件
```

## 五、日常循环（改代码 → 验证）

```bash
source ~/llvm/notes/scripts/env.sh && llvm-on

# 1. 改 MyResearch.cpp
ninja -C ~/llvm/build-dbg -j 8 opt        # 增量重编 + 链接，约 1–3 分钟
# 2. 跑测试
~/llvm/build-dbg/bin/llvm-lit -sv ~/llvm/llvm/test/Transforms/MyResearch/
# 3. 手动看输出
~/llvm/build-dbg/bin/opt -passes=my-stats -disable-output your.ll
```

**只想看某个 Pass 干了什么**（不用改代码）：

```bash
opt -passes='function(my-stats,my-mark)' -print-after=my-mark -disable-output your.ll
opt -passes=default<O2> -print-changed -disable-output your.ll    # 只打印变化点
opt -passes='default<O2>' -stats -disable-output your.ll          # 看 STATISTIC 计数
```

## 六、踩过的两个坑

1. **分析不能放匿名 namespace**。`FUNCTION_ANALYSIS("name", X())` 要让 `PassBuilder` 能引用到 `X`，匿名 namespace 里的类型无法在 `PassRegistry.def` 里写；结果是编译过、运行时断言 `This analysis pass was not registered prior to being queried`。
2. **`FUNCTION_PASS` 与 `FUNCTION_ANALYSIS` 必须写在对的段落**。`PassRegistry.def` 是「用宏切开的一段段列表」，在 `FUNCTION_PASS` 段里写 `FUNCTION_ANALYSIS` 会报 `'FUNCTION_ANALYSIS' was not declared in this scope`（因为它那段已经被 `#undef`）。

## 七、下一步可以玩什么

- 把 `my-stats` 换成真实分析（如 `DominatorTree`、`ScalarEvolution`、`LoopInfo`），它自带缓存，重复查询免费。
- 用 `STATISTIC(...)` + `-stats` 量化你的优化命中率。
- 想看 Pass 前后 IR 差异：`-print-changed` 比 `-print-after-all` 干净得多。
- 要跑到「插件」形态（不改源码树）：把同样的类编成 `MyPass.so`，用 `opt -load-pass-plugin=` 加载，`-passes=my-stats` 照样能用。
