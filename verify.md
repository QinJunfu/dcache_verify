# XiangShan DCache UT 功能点与测试设计

本文依据当前仓库 `src/main/scala/xiangshan/cache/dcache/` 的实现整理，面向 `src/test/scala/top/DCacheUT.scala` 暴露的 `DCacheWrapper` 顶层，供后续使用 Toffee + Picker 编写 UT。DCache 是带有 LSU、StoreBuffer、MissQueue、TileLink L1-L2、控制器等外部接口的缓存子系统。验证时应在 DUT 外构造简化的 L2/内存模型和请求驱动/响应检查器。实际参数以运行时配置为准，默认配置未必开启下文所有可选项。

## 1. 代码模块与边界

| 模块 | 主要职责 | UT 关注点 |
| --- | --- | --- |
| `DCacheWrapper.scala` | 参数、顶层接口、Load/Store Pipe、MainPipe、MissQueue、ProbeQueue、WritebackQueue、Uncache 等的连接 | 顶层请求路由、并发与接口协议 |
| `loadpipe/LoadPipe.scala` | load/prefetch 查 tag、数据读取、命中返回、miss/replay、转发/错误路径 | load 命中、缺失、字节/字宽、重放、异常地址时序 |
| `storepipe/StorePipe.scala` | Store Address 阶段查 tag，命中/缺失响应，必要时发 store prefetch/miss 请求 | store hit/miss、kill、请求握手 |
| `mainpipe/MainPipe.scala` | StoreBuffer 写入、AMO/LRSC、Probe、miss refill、替换、数据/tag/meta 更新 | 写入与一致性状态变化、仲裁和背压 |
| `mainpipe/MissQueue.scala` | MSHR 分配、同块请求合并、Acquire/Grant/refill、释放、SpecMiss | miss 生命周期、合并、资源耗尽、协议回压 |
| `mainpipe/Probe.scala` | 接收 L2 Probe 并提交 MainPipe | Probe 状态降级、响应数据、冲突阻塞 |
| `mainpipe/WritebackQueue.scala` | 替换/Probe 的 Release 或 ProbeAck | 数据/无数据响应、多 beat、回压、ACK |
| `mainpipe/AMOALU.scala`, `AtomicsReplayUnit.scala` | 原子运算与重放 | 算术/逻辑/比较交换、失败及重放 |
| `Uncache.scala` | 非缓存/MMIO 请求队列、合并与返回 | uncached load/store、错误、flush、并发 outstanding |
| `data/`, `meta/` | SRAM 数据/tag/meta 阵列及 ECC | byte mask、bank/way、ECC 错误与注入 |
| `CtrlUnit.scala` | cache controller 寄存器和伪错误注入控制 | 错误注入寄存器与错误上报 |
| `loadpipe/MissTrack.scala`, `mainpipe/SpecMissReservation.scala` | 命中跟踪和 speculative miss 资源管理 | 候选查询、占位、安装/失效/冲突 |

## 2. 功能点与建议测试点

### 2.1 基本 load 路径

- 冷启动 load miss：向未缓存地址发 load，检查 L2 AcquireBlock 的地址/权限，按 beat 返回 GrantData，检查响应值、line 安装及后续同地址 load 命中。
- 命中：先通过 miss/refill 建立 cache line，再测同一 line 不同 word/byte offset，检查值和无额外 Acquire。
- 访问尺寸与符号扩展：覆盖 byte、halfword、word、doubleword，以及 signed/unsigned load；对齐地址和 ISA/LSU 支持的非对齐场景分别测。检查数据提取、符号扩展和 mask。
- line 边界：line 首尾 word、跨 bank、跨 line 访问。确认上游是否会拆分跨 line load，DCache 输入若不支持则作为接口约束验证，不要假设单请求可跨 line。
- 多 load pipeline：同周期多端口访问不同 set、同 set、同 bank 和不同 bank。检查每条请求响应顺序/ID、bank conflict 的正确重放或延迟，以及无重复/丢失响应。
- 地址翻译时序：在 s1 更新物理地址、`s1_kill`/nack 情况下检查 tag 匹配使用正确物理地址，kill 请求不产生架构可见响应或错误的 miss。
- load fast wakeup：改变 `disable_ld_fast_wakeup` 与数据阵列可用时序，检查 fast wakeup 仅在数据就绪时发生。

### 2.2 Store 与 StoreBuffer 路径

- Store hit：先填充 line，提交不同大小/byte mask 的 store，再 load 回读，检查被写 byte 更新、未选 byte 保持。
- 同一 line 多次部分写：随机 mask/data 序列，参考模型按 byte 更新；覆盖相邻地址、相同 word 和不同 word。
- Store miss/prefetch：测试 StorePipe 的 hit/miss 响应、配置 `EnableStorePrefetchAtIssue` 开关对应行为。检查 miss hint 进入 MissQueue 后获得权限、StoreBuffer 后续写入最终可见。
- StoreBuffer forwarding：store 尚未写入 cache 或 refill 尚未完成时，对重叠/不重叠 byte 发 load，检查转发优先级、byte mask 合并及最终一致性。
- kill/cancel：分别在 s1 TLB/exception kill 和 s2 MMIO/access-fault kill 下发 store，检查不修改 cache、不发有效 miss/acquire，并验证取消字段。
- 背压：压低 miss_req.ready、阵列写 ready 或下游响应 ready，验证 valid/bits 稳定直到 fire，且请求不重复提交。
- 同地址 load/store 竞争：并发安排同一 line 的 load、store、refill，检查旧值/新值边界按接口时序定义，最终值必须等于串行参考模型。

### 2.3 MissQueue、MSHR 与 TileLink A/D

- MSHR 分配与耗尽：对不同 cache line 并发 miss，逐步填满 MSHR，再发新 miss，检查 backpressure/replay；释放一个 entry 后请求可继续前进。
- 同 block miss 合并：在首个 Acquire 未发出、已发出但未 Grant、refill 进行中等阶段，为同 line 发 load/store/AMO。检查 secondary 请求合并，不额外发多余 Acquire，所有请求最终正确完成。
- 不同 block miss：检查可并行占用多个 MSHR，返回乱序 Grant 时数据和 source/entry 匹配正确。
- Acquire 类型：覆盖需要共享读权限的 AcquireBlock、写权限提升/AcquirePerm、整行覆盖可免读旧数据的优化路径。检查 opcode、param、address、size/source 与权限转换正确。
- Acquire 背压：A 通道 ready 拉低多周期，保持 valid/bits 稳定并最终只握手一次。
- Grant/GrantData：按 TL beat 大小逐拍返回，检查 beat 顺序、last、source、sink、denied/corrupt 等响应处理；覆盖 Grant 与 ReleaseAck 的交错及不同 MSHR 乱序完成。
- refill 安装：refill 完成后检查 tag/data/coherence meta 一致，后续 load hit。对 miss 被 Probe、替换或 kill/取消干扰的时序检查不安装过期状态。
- 同 set 替换：配置 associativity 后填满同 set 的 way，再访问新 tag，检查 victim 选择符合 replacer 策略、dirty victim 数据正确写回，且新 line 安装正确。
- MSHR 存储转发：miss 中的 store 与后续 load 同 line，检查 pending store 数据合并到 load/refill 可见结果。
- 空闲/释放与复用：完成 Grant 和后续必要 ReleaseAck 后立即复用 entry，检查状态/source 不串扰。
- 双内存通道（仅 `numMemChannels=2` 配置）：构造落到两个 channel 的地址，检查按地址选择、各自独立 A/D 与 Release 通道、同一事务不串道。默认单通道时跳过。

### 2.4 Cache coherence、Probe 与 Writeback

- Probe 到无效行：不产生数据响应，按 TL param 返回合法 ProbeAck，meta 保持无效。
- Probe 到 clean/shared line：分别覆盖可降级到 B/Invalid 的 Probe param，检查 coherence state 更新以及 ProbeAck/ProbeAckData 类型。
- Probe 到 dirty/独占 line：检查需要时返回整行数据，数据内容与最新 store 相符，状态正确降级/失效。
- Probe 与 load/store/refill 冲突：在同一 line 操作重叠时发 Probe，检查排队、阻塞或重放符合实现，不能丢失写入，也不能返回过期数据。
- Probe 队列容量：填满 ProbeQueue 后继续送 Probe，检查 B 通道 backpressure，entry 释放后可继续接收。
- victim writeback：制造 dirty eviction，检查 ReleaseData 的 line 地址、beat 顺序、数据和 param，收到 ReleaseAck 后 entry 释放。
- clean eviction：检查实现选择的无数据 Release/无需 Release 行为，避免将 clean data 当 dirty 写回。
- writeback 与 Probe 合并/竞争：检查 WritebackQueue 对 ProbeAck 与 voluntary Release 的并发仲裁及同地址协调。
- C 通道背压：拉低 ready 跨越完整多 beat 传输，确保 payload 稳定、beat 不重复，释放后状态正确。

### 2.5 原子操作与 LR/SC

- AMO 命中：至少覆盖 swap、add、xor、and、or、signed/unsigned min/max 及 word/dword 宽度（按 ISA/配置支持项）；核对返回旧值和写回新值。
- AMO miss：先 miss/refill，再执行原子操作，检查原子请求在权限取得后重放/继续，结果与内存原子参考模型一致。
- CAS：比较相等时写入新值，不等时保持原值；分别覆盖命中与 miss、比较宽度和边界值。
- LR/SC：LR 建立 reservation；同地址 SC 成功后写入；无 LR、地址不同、reservation 被 Probe/其他失效操作清除时 SC 失败且不写入。覆盖 LR/SC 之间发生 Probe 的阻塞/竞态。
- AMO replay 与队列：资源冲突或 miss 时产生 replay，释放冲突后能重试一次并完成，不重复执行副作用。
- 原子操作与普通 load/store 并发：相同地址串行化检查，独立地址并行正常。

### 2.6 Uncache/MMIO 路径

- uncached load/store：通过 uncached 接口请求，检查不分配 DCache line，TileLink 请求地址/操作/byte mask 正确，响应返回到正确 LSQ ID。
- outstanding 配置：`enableOutstanding` 开关下分别测单请求和多 outstanding；制造不同地址乱序响应，检查 ID 关联正确。
- 相同 word uncached store 合并：在允许合并窗口内发多个 byte mask store，核对 data/mask 合并及地址对齐；已发出/inflight 后同地址请求按实现排队或另分 entry。
- 同地址 uncached load/store 次序：覆盖旧数据转发/新数据等待返回的状态转换，按实现定义检查。
- 下游 denied/corrupt：检查 `nderr`、data error 等状态映射及上游响应。
- flush：请求 flush 后等待队列清空，检查 `empty` 时序和未完成事务不被错误丢弃。
- WFI/暂停：若该接口参与配置场景，检查 WFI 对 outstanding uncache 请求的阻塞/排空行为。

### 2.7 预取、MissTrack 与 SpecMiss

- 软件/硬件 prefetch hit：命中已有 line 时不产生无意义 refill，检查相应统计/来源字段（若测试接口可观测）。
- prefetch miss：检查进入 MissQueue 的请求来源、权限及 refill 安装；对被丢弃或 late prefetch 场景确认不会覆盖 demand 请求。
- demand 合并 prefetch：prefetch 尚未发 Acquire 或已经在途时由 demand 访问同 line，检查合并后 demand 正确完成、来源/优先级更新。
- prefetch 与 demand 资源竞争：填满 MSHR 后检查低优先级预取被拒绝/延迟，不阻塞 demand 进展。
- `MissTrack`：普通 load 命中训练、pending miss 安装、失效/Probe 清除、同 idx 不同 way、hash 冲突和表项替换；检查 lookup 不返回已失效或错误 way。
- `SpecMissReservation`：对候选 miss 进行 reserve、正式 miss 转换、reserve 取消/淘汰、与现有 MSHR 同地址冲突、容量接近满时的资源拒绝。观察 speculative A 请求必须能被对应正式事务正确接管或回收。
- 测试说明：MissTrack/SpecMiss 属于优化路径，应通过顶层可见的 Acquire/latency 或专用 sideband 接口检查，不要把“预测命中”作为架构数据正确性的前提。

### 2.8 ECC、错误注入、cache controller

- ECC 正常读写：在配置启用 tag/data ECC 时填充并回读，确认编码/解码正常且无误报。
- 单 bit / 多 bit 错误：对 tag 和 data 分别注入可纠正及不可纠正错误（以所选 ECC code 能力为准），检查错误上报、读数据/重放/修复或 flush 策略符合 RTL。
- 错误作用范围：验证错误只影响指定 set/way/bank/word，其他地址访问仍正确。
- 伪错误注入控制：通过 cache controller 寄存器配置 bank、mask、delay，再触发访问，检查注入完成标志与错误报告；验证读写权限和寄存器复位值。
- 默认参数通常关闭 ECC/controller 地址可选项，相关用例需单独配置并重新生成 DUT，不能据默认 UT 宣称已覆盖。

### 2.9 替换策略、阵列映射与存储组织

- set/index/tag 解码：访问同 set 不同 tag、相邻 set、相邻 line，确认无别名错误；覆盖虚拟索引/物理 tag 地址组合和 alias 配置边界。
- way 覆盖：填充各 way 后检查命中 way 和替换结果；控制访问次序验证 PLRU 等替换器状态更新规则。
- bank/row 映射：对 bank 边界、row 边界及同 bank 访问施压，检查数据不串位、mask 不偏移，bank conflict 时正确停顿/重放。
- reset：复位后所有有效位/元数据处于无效状态，首次读表现为 miss；复位中途/队列繁忙时按支持的 reset 约束测试。
- 多 SRAM port 同周期读写：安排同地址冲突，验证阵列仲裁/旁路或延迟规则，不能将未定义的 read-during-write 行为当作固定值。

## 3. Toffee + Picker UT 建议组织

1. 以 `DCacheUT` 为 DUT 顶层，保留其 `DCacheIO`、TileLink manager、SpecMiss bridge、uncache control 接口。先检查当前配置实际生成了哪些端口和字段。
2. 实现可配置的简化 L2 agent：维护以 cache line 为单位的 backing memory；处理 AcquireBlock/AcquirePerm，按 TL beat 回 Grant/GrantData；接收 Release/ProbeAck；可以设置 A/D/B/C 通道 ready 延迟、Grant 乱序、denied/corrupt 和 Probe 注入。
3. 实现 LSU agent 和 byte-addressable reference memory。对每个 load/store/AMO 更新参考状态，记录请求 ID、地址、mask、数据和预期完成时机。对 StoreBuffer 转发与 miss 合并，参考模型按已提交请求序列维护顺序。
4. 每个 Decoupled 接口都验证 valid/ready/fire 规则：valid 未握手期间 bits 保持稳定；一次 fire 对应一次事务；下游长时间 backpressure 不丢请求、不重复响应。
5. 每个场景既检查架构结果，也检查协议侧作用。例如 load miss 除数据正确外，还需检查只发出预期 Acquire，Grant 完成后 line 命中；dirty eviction 除新 line 正确外，还需检查旧 line 被写回。
6. 分层实现：先做 load/store hit 与 miss，再做 MSHR/合并和替换，然后做 Probe/Release，再做原子、uncache、prefetch 与 ECC。每个定向测试后增加受限随机序列和可复现 seed。
7. 建议功能覆盖点：请求类型 × hit/miss × cache state × backpressure；load/store size × offset × byte mask；MSHR occupancy × merge stage；Probe param × line state；AMO op × hit/miss；TL channel backpressure × beat index；ECC kind × error type。覆盖点需基于实际配置筛选。

## 4. 分阶段验收清单

### 基础正确性

- 冷 miss/refill/hit、所有支持的 load/store 大小、byte mask、store 后读回。
- dirty eviction/writeback 和替换后旧/新 line 数据检查。
- A/D/C/B 通道基本握手和至少一次多周期 backpressure。

### 并发与一致性

- 同 line miss 合并、多 MSHR 乱序 refill、MSHR 满/释放。
- Probe 对 invalid/clean/dirty line，Probe 与 store/refill 并发。
- StoreBuffer forwarding、load/store 竞争、重复访问与 replay。

### 扩展功能

- 原子操作和 LR/SC、uncache/MMIO、prefetch/SpecMiss、ECC/controller、双通道（按配置启用）。

每个用例记录 DUT 配置、随机种子、输入请求、TL 事务、预期/实际响应和失败时的波形文件。随机测试要保留 seed，确保失败可复现。

## 5. 源码入口

- `src/test/scala/top/DCacheUT.scala`
- `src/main/scala/xiangshan/cache/dcache/DCacheWrapper.scala`
- `src/main/scala/xiangshan/cache/dcache/loadpipe/LoadPipe.scala`
- `src/main/scala/xiangshan/cache/dcache/storepipe/StorePipe.scala`
- `src/main/scala/xiangshan/cache/dcache/mainpipe/MainPipe.scala`
- `src/main/scala/xiangshan/cache/dcache/mainpipe/MissQueue.scala`
- `src/main/scala/xiangshan/cache/dcache/mainpipe/Probe.scala`
- `src/main/scala/xiangshan/cache/dcache/mainpipe/WritebackQueue.scala`
- `src/main/scala/xiangshan/cache/dcache/mainpipe/AMOALU.scala`
- `src/main/scala/xiangshan/cache/dcache/mainpipe/AtomicsReplayUnit.scala`
- `src/main/scala/xiangshan/cache/dcache/Uncache.scala`
- `src/main/scala/xiangshan/cache/dcache/data/` 与 `src/main/scala/xiangshan/cache/dcache/meta/`

## 6. 范围说明

这里的“功能点”指 DCache 顶层功能类别及主要可观测行为，不等同于逐条 RTL 分支清单。部分场景受 XiangShan LSU、StoreBuffer、TL manager 或特定参数约束，应以 `DCacheWrapper` 当前端口定义及生成配置校验刺激是否合法。建议先从顶层架构可见行为建立 UT，再针对 LoadPipe、MissQueue、Probe 等模块编写独立模块级测试来定位内部边界条件。
