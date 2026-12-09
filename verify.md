# XiangShan DCache UT 功能点、测试点与用例设计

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

## 2. 功能点与测试点

本节按可观察行为组织测试点。每个用例至少检查 LSU 响应数据或状态，并检查对应的 TileLink 事务；只检查最终读值不足以证明 miss 合并、回写或握手行为正确。所有随机序列应记录 seed、请求序列和波形。

### 2.1 基础读与填充

| 功能点 | 测试点 | 主要检查 |
| --- | --- | --- |
| 冷读 miss | 未缓存行首次读，回填后再次读 | 一次 AcquireBlock、两拍 GrantData、一次 GrantAck；回填数据正确；后续命中不再发 Acquire |
| 行内访问 | 逐个访问四个 16B 偏移、行首和行尾 | 返回对应字节，行内偏移无错位 |
| 邻接行隔离 | 访问相邻 cache line | 独立 miss 和数据，地址/tag 不混淆 |
| 多读与冲突 | 同组、同 bank、不同 bank 多端口请求 | 响应不丢失或重复，冲突按实现重放/延迟 |
| 地址时序与 kill | s1 物理地址更新、s1/s2 kill | 使用正确物理地址，kill 不产生架构响应或副作用 |
| 尺寸与符号 | byte/half/word/dword、有符号/无符号及合法非对齐访问 | 数据选择、符号扩展和接口支持边界 |

### 2.2 Store 与可见性

| 功能点 | 测试点 | 主要检查 |
| --- | --- | --- |
| Store hit | 已缓存行执行不同 byte mask 写入后回读 | 选中字节更新，未选中字节保持 |
| Store miss | 未缓存行执行写入，随后读整行 | 权限请求、miss 完成、写入最终可见 |
| 部分写累积 | 同行同 word/跨 word 多次部分写 | byte 参考模型与最终整行一致 |
| StoreBuffer 转发 | 未排空 store 后重叠/不重叠 load | 转发数据、mask 合并及最终一致性 |
| 取消与竞争 | s1/s2 kill，同地址 load/store/refill 交叠 | 取消无副作用，竞争结果满足接口顺序 |

### 2.3 MissQueue、MSHR 与 TL

| 功能点 | 测试点 | 主要检查 |
| --- | --- | --- |
| 多 MSHR | 不同 line miss 并发及乱序返回 | source/entry 与数据匹配，entry 正确释放复用 |
| 同行合并 | 首 Acquire 前、在途、refill 阶段加入 load/store/AMO | 无冗余 Acquire，所有请求完成 |
| 资源满 | 填满 MSHR 后提交新 miss，释放资源后重试 | backpressure/replay 和恢复进展 |
| Acquire 类型 | 读权限、写权限提升、整行覆盖 | opcode、param、size、address、source 符合实现 |
| 通道握手 | A/D 多周期背压、Grant 多 beat、错误响应 | valid/bits 稳定、beat 顺序正确、错误上报 |
| refill | Grant 完成后访问安装行 | tag/data/meta 一致，后续命中正确 |

### 2.4 一致性与替换

| 功能点 | 测试点 | 主要检查 |
| --- | --- | --- |
| 替换 | 同 set 超过 way 数，包含 dirty victim | victim 策略、ReleaseData 地址/内容、多 beat 和 ACK |
| clean eviction | 替换 clean line | 不错误写回脏数据，Release 行为符合 RTL |
| Probe | invalid/clean/dirty 行及不同 param | ProbeAck 类型、状态降级、需要时返回最新整行数据 |
| 冲突与容量 | Probe 与 store/refill 冲突、ProbeQueue 满 | 阻塞/重放、背压、无丢写和过期数据 |
| 通道竞争 | Release 与 ProbeAck 并发，C ready 拉低 | 仲裁、payload 稳定、beat 不重发 |

### 2.5 原子、Uncache 与扩展路径

| 功能点 | 测试点 | 主要检查 |
| --- | --- | --- |
| AMO | 支持的算术/逻辑/比较操作，命中与 miss | 返回旧值、写回新值、权限和 replay |
| CAS、LR/SC | 相等/不等比较；reservation 成功、失败和失效 | 写入条件、返回状态、Probe 清除 reservation |
| Uncache/MMIO | load/store、多 outstanding、乱序响应、flush | ID 关联、mask、错误映射、队列排空 |
| Prefetch | hit/miss、与 demand 合并、MSHR 紧张 | 来源、优先级、无效预取不覆盖 demand |
| MissTrack/SpecMiss | 训练、失效、冲突、占位转换和回收 | sideband/Acquire 与正式事务协调 |
| ECC/controller | ECC 正常与错误注入、寄存器控制 | 可纠正/不可纠正错误范围及上报 |
| 阵列映射/reset | index/tag/way/bank/row 边界、复位 | 无别名串扰，复位后首次访问 miss |

## 3. 从验证计划定位测试

第 4 节是验收清单。下表中编号末尾的数字对应所在小节的项目顺序，用例名省略 `test_`。pytest 的参数是测试点的一部分。例如 `secondary_miss[between_D]` 要求第二次请求出现在两拍 GrantData 之间。DCacheUT 使用三条 LoadPipe、四路、64B 行、32B TL beat、16 个 MSHR 和按行地址分流的两个 L2 端口。测试按当前配置解释 way、bank、资源满以及误码行为。

| 第 4 节 | 可执行测试 | 判定依据 |
| --- | --- | --- |
| 4.1.1、2 | `cold_refill_and_hit`、`line_offsets_and_adjacent_lines` | 独立参考行；检查每行新增的 A/D/E 数量与全部 16B 切片 |
| 4.1.3、4 | `scalar_load`、`lsu_integer_format` | 检查 1/2/4/8B 对齐、非对齐、跨 16B 和跨行访问的掩码与数据。跨界请求按 LSU 约束拆开。符号与零扩展通过真实 LSU 格式化逻辑的独立 UT 检查 |
| 4.1.5 | `parallel_loads` | 三端口同拍握手，检查各 lane 的 debug ROB ID、响应次数、冲突重试与数据。当前普通 load 响应的 id 端口恒为零 |
| 4.1.6、7 | `translation_cancel`、`load_nack_retry`、`lsu_fast_wakeup` | S0 VA 与 S1 PA 使用不同 tag；分别检查 S1/S2 kill 对响应和 A 的影响。LoadNackUT 对顶层固定为 0 的 nack 单独做拒绝与重试；通过真实 bank 冲突触发 S1 disable 与 S2 replay |
| 4.2.1、2 | `store_size_offset`、`masked_store`、`repeated_partial_stores`、`random_store_bytes` | 大小 × 行首尾 × 冷热；固定 seed 的数据和掩码，按 byte 更新独立参考行 |
| 4.2.3、5 | `store_address_pipe`、`store_permission`、`store_miss_then_load` | StorePipe 独立生成 issue-prefetch 开/关配置，驱动 tag/coh、STA、S1/S2 kill，核对 hit/miss、hint 和 cancel；顶层另验 Sbuffer 写缺失取得权限后的数据 |
| 4.2.4 | `storebuffer_forward_priority`、`mshr_store_forward` | Sbuffer 两次重叠写后查询、MSHR store 尚未回填时查询；检查选中 byte 的来源、mask、同块不重叠与异块 |
| 4.2.6、7 | `store_address_pipe`、`storebuffer_forward_priority`、`concurrent_read_write`、`refill_competitor` | tag 阵列忙、miss hint 的 ready 拉低时检查 valid/bits 持续到握手、Sbuffer 排出端背压、同行/异行读写竞争、最终整行数据 |
| 4.3.1、3、10 | `outstanding_misses`、`full_resource_priority`、`load_replay`、`store_replay` | 收集不同 source；16 个占满，附加请求重放；只释放一个时复用指定 source；另一场景逆序完成所有 grant 并回读 |
| 4.3.2、7、9 | `secondary_miss`、`refill_competitor`、`probe_conflict`、`refill_with_eviction`、`mshr_store_forward`、`mshr_data_forward` | Acquire 前、D 前、两拍 D 间分别送 load/store/AMO；检查 A 次数、重放后结果、refill 与 probe/替换交叠、已到/未到半行的转发有效性 |
| 4.3.4、5、6 | `store_permission`、`tl_backpressure`、`refill_bus_error`、`grant_release_ack_interleaving` | AcquireBlock/Perm、NtoB/NtoT/BtoT；按 source 送 D、按 sink 收 E；改变 A/E ready 及 D 延迟；错误位传到 LSU，ReleaseAck 与新 grant 共用 D 链路 |
| 4.3.8、11 | `clean_plru`、`dirty_release_channels`、`outstanding_misses`、`store_permission` | 实测四个 way 后按访问次序预测 PLRU victim；两通道分别检查 A、C、D、E 的地址、数据与事务配对 |
| 4.4.1～3 | `probe_transition`、`probe_keep_exclusive` | invalid/shared/exclusive/dirty × toB/toN，以及 toT 取数据；检查 C opcode、shrink/report 参数、整行数据及后续命中/缺失 |
| 4.4.4、5 | `probe_conflict`、`probe_queue_pressure` | 同行 load/store/refill 时送 B；阻塞 C，连续发送至观察到 B 背压，放开后逐地址核对每个 ProbeAck |
| 4.4.6～9 | `dirty_replacement`、`clean_plru`、`probe_during_release`、`stall_each_probe_data_beat` | 脏行写回重取、clean victim、同/异地址 Probe 与 Release 竞争；分别停住第一拍和第二拍 C 后拼回整行 |
| 4.5.1、2、5 | `atomic_alu`、`atomics_replay`、`refill_competitor` | 9 种算术/逻辑命令 × W/D × 冷热；比较带符号/无符号结果、旧值、权限与完整写回；ReleaseAck 延迟期间重放 ADD 检查仅加一次 |
| 4.5.3、4 | `cas`、`lr_sc`、`lr_sc_expiry` | B/H/W/D/Q CAS 相等/不等 × 冷热；同块 SC、无 LR、异块、Probe 介入、reservation 到期；比较状态和写入条件 |
| 4.5.6 | `concurrent_read_write`、`atomic_store_serialization` | 普通 load/store 与 AMO 同地址或不同地址重叠；按实际旧值选择合法串行顺序，核对最终数据 |
| 4.6.1～4 | `uncache[mmio_read/mmio_write/serial/outstanding/merge/inflight_store/same_addr_load/forward/forward_new]` | 在 UncacheUT 驱动 LSQ，检查 Get/Put 的大小、mask、数据、mid→sid 与响应；独立地址反序返回、未发 store 合并、已发同地址排队、读后观察前一笔写的数据 |
| 4.6.5～7 | `uncache[denied/corrupt/flush/wfi]` | 检查 nderr/error 区分；flush 时阻止新请求并清空全部响应；WFI 对已发请求排空，对新 TL A 暂停，撤销 WFI 后恢复 |
| 4.7.1～4 | `prefetch_and_demand`、`full_resource_priority` | 分别从软件 load 命令和硬件 prefetch 口送读/写意图；命中无新 A、缺失填充、在途与 A 前合并、source、满载时 demand 进展 |
| 4.7.5 | `miss_track`、`spec_allocation_policy[resident]` | 对生成的 MissTrack 直接做训练、安装、pending owner 释放、指定 set/way 失效、同 VA/hash 碰撞和表满替换；从 spec lookup 检查抑制/产生候选与多命中拒绝 |
| 4.7.6、7 | `spec_reservation`、`spec_existing_block`、`spec_stale_prediction`、`spec_allocation_policy`、`full_resource_priority` | 按 lane/id 配对 candidate 与 resolve；commit 由模拟 fabric 发一笔授权，取消后复用；同时候选同块、已有 MSHR、仅剩一个及资源满；检查普通 A 与推测事务没有重复 |
| 4.8.1、2 | `ecc_decode`、`ecc_injection` | 用当前配置的 tag/data SECDED 解码器比较完好、单错纠正、双错检测；在 DCacheUT 经控制寄存器注入并观察错误地址、来源及后续读值 |
| 4.8.3～5 | `ecc_bank_scope`、`controller_registers`、`ecc_injection` | 对 bank 0/9/31 独立编程，检查不同切片、同 set 的其他 way 和其他行；读写已映射寄存器、保留位、复位值、延迟及一次性注入完成。当前生成配置已有 CtrlUnit 和 ECC |
| 4.9.1～3 | `translation_cancel`、`parallel_loads`、`clean_plru`、`scalar_load`、`store_size_offset` | 地址 hash、同组不同 tag、四个 way、bank/行边界、数据与 mask，以及虚拟索引加物理 tag |
| 4.9.4、5 | `reset_invalidates`、`concurrent_read_write`、`atomic_store_serialization` | 空闲与未返回 Grant 时对两端同步复位；所有旧行重新 miss；多端口同拍访问按合法顺序或 replay 检查 |

### 运行与解释报告

```bash
cd /home/junfu/unitychip
source venv/bin/activate
cd dcache_verify
make build        # 重新生成 Picker 包；DCacheUT/MissTrack 使用已有 DCache RTL
make run          # 全部顶层及模块级测试
make func-report  # 功能覆盖 HTML 和 JSON
make report       # 另含 DCacheUT Verilator 代码覆盖率
```

用例入口为 `test_dcache.py`、`test_load_store.py`、`test_missqueue.py`、`test_coherence.py`、`test_atomics.py`、`test_extensions.py` 和 `test_units.py`。每个 node 有独立 DUT。普通回归波形在 `build/waveform/<node.name>.fst`，报告回归波形在当次报告目录的 `waveform/`。`dcache_cases.json` 按 node ID 记录实际模型的 SHA-256、参数（含 seed）和波形相对路径。随机 seed、配置分支和输入组合在参数化 node 名中。可用 `pytest --collect-only -q` 查询精确名称，用 `pytest -v '<文件>::<node>'` 重现。

报告按九个功能组汇总。同一组可以同时接收 DCacheUT 和所属模块的数据，例如 StorePipeOn 与 StorePipeOff 使用不同的 STA 观察点。握手、错误和协议状态按周期采样；跨周期测试点在比较完响应、数据或次数后采样。协议稳定性监视器记录实际变化的字段，允许握手继续完成，最终使相应用例失败。**命中的 bin 和通过的断言是两个独立结果。**

`ctrl_0` 是缓存控制寄存器接口。LSQ Uncache、Sbuffer、整数扩展逻辑及两种 StorePipe 配置通过独立真实 RTL 测试；DCacheUT 上验证各自与 DCache 交界处可见的行为。LoadPipe S2 响应要求 LSU ready 恒高；D.ready 和 B.ready 由 DUT 驱动。Controller 按 bank/mask 注入，目标 set/way 由触发该次读取的地址选择。L2 模型通过延迟/分拍送 D、填满 Probe 队列等方式施加压力。第 4 节中涉及内部阵列、LSU 拆分以及纠错分类的结论，分别以对应接口或模块的观测为准。

## 4. 详细功能说明

### 4.1 基本 load 路径

- 冷启动 load miss：向未缓存地址发 load，检查 L2 AcquireBlock 的地址/权限，按 beat 返回 GrantData，检查响应值、line 安装及后续同地址 load 命中。
- 命中：先通过 miss/refill 建立 cache line，再测同一 line 不同 word/byte offset，检查值和无额外 Acquire。
- 访问尺寸与符号扩展：覆盖 byte、halfword、word、doubleword，以及 signed/unsigned load；对齐地址和 ISA/LSU 支持的非对齐场景分别测。检查数据提取、符号扩展和 mask。
- line 边界：line 首尾 word、跨 bank、跨 line 访问。确认上游是否会拆分跨 line load，DCache 输入若不支持则作为接口约束验证，不要假设单请求可跨 line。
- 多 load pipeline：同周期多端口访问不同 set、同 set、同 bank 和不同 bank。检查每条请求响应顺序/ID、bank conflict 的正确重放或延迟，以及无重复/丢失响应。
- 地址翻译时序：在 s1 更新物理地址、`s1_kill`/nack 情况下检查 tag 匹配使用正确物理地址，kill 请求不产生架构可见响应或错误的 miss。
- load fast wakeup：改变 `disable_ld_fast_wakeup` 与数据阵列可用时序，检查 fast wakeup 仅在数据就绪时发生。

### 4.2 Store 与 StoreBuffer 路径

- Store hit：先填充 line，提交不同大小/byte mask 的 store，再 load 回读，检查被写 byte 更新、未选 byte 保持。
- 同一 line 多次部分写：随机 mask/data 序列，参考模型按 byte 更新；覆盖相邻地址、相同 word 和不同 word。
- Store miss/prefetch：测试 StorePipe 的 hit/miss 响应、配置 `EnableStorePrefetchAtIssue` 开关对应行为。检查 miss hint 进入 MissQueue 后获得权限、StoreBuffer 后续写入最终可见。
- StoreBuffer forwarding：store 尚未写入 cache 或 refill 尚未完成时，对重叠/不重叠 byte 发 load，检查转发优先级、byte mask 合并及最终一致性。
- kill/cancel：分别在 s1 TLB/exception kill 和 s2 MMIO/access-fault kill 下发 store，检查不修改 cache、不发有效 miss/acquire，并验证取消字段。
- 背压：压低 miss_req.ready、阵列写 ready 或下游响应 ready，验证 valid/bits 稳定直到 fire，且请求不重复提交。
- 同地址 load/store 竞争：并发安排同一 line 的 load、store、refill，检查旧值/新值边界按接口时序定义，最终值必须等于串行参考模型。

### 4.3 MissQueue、MSHR 与 TileLink A/D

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

### 4.4 Cache coherence、Probe 与 Writeback

- Probe 到无效行：不产生数据响应，按 TL param 返回合法 ProbeAck，meta 保持无效。
- Probe 到 clean/shared line：分别覆盖可降级到 B/Invalid 的 Probe param，检查 coherence state 更新以及 ProbeAck/ProbeAckData 类型。
- Probe 到 dirty/独占 line：检查需要时返回整行数据，数据内容与最新 store 相符，状态正确降级/失效。
- Probe 与 load/store/refill 冲突：在同一 line 操作重叠时发 Probe，检查排队、阻塞或重放符合实现，不能丢失写入，也不能返回过期数据。
- Probe 队列容量：填满 ProbeQueue 后继续送 Probe，检查 B 通道 backpressure，entry 释放后可继续接收。
- victim writeback：制造 dirty eviction，检查 ReleaseData 的 line 地址、beat 顺序、数据和 param，收到 ReleaseAck 后 entry 释放。
- clean eviction：检查实现选择的无数据 Release/无需 Release 行为，避免将 clean data 当 dirty 写回。
- writeback 与 Probe 合并/竞争：检查 WritebackQueue 对 ProbeAck 与 voluntary Release 的并发仲裁及同地址协调。
- C 通道背压：拉低 ready 跨越完整多 beat 传输，确保 payload 稳定、beat 不重复，释放后状态正确。

### 4.5 原子操作与 LR/SC

- AMO 命中：至少覆盖 swap、add、xor、and、or、signed/unsigned min/max 及 word/dword 宽度（按 ISA/配置支持项）；核对返回旧值和写回新值。
- AMO miss：先 miss/refill，再执行原子操作，检查原子请求在权限取得后重放/继续，结果与内存原子参考模型一致。
- CAS：比较相等时写入新值，不等时保持原值；分别覆盖命中与 miss、比较宽度和边界值。
- LR/SC：LR 建立 reservation；同地址 SC 成功后写入；无 LR、地址不同、reservation 被 Probe/其他失效操作清除时 SC 失败且不写入。覆盖 LR/SC 之间发生 Probe 的阻塞/竞态。
- AMO replay 与队列：资源冲突或 miss 时产生 replay，释放冲突后能重试一次并完成，不重复执行副作用。
- 原子操作与普通 load/store 并发：相同地址串行化检查，独立地址并行正常。

### 4.6 Uncache/MMIO 路径

- uncached load/store：通过 uncached 接口请求，检查不分配 DCache line，TileLink 请求地址/操作/byte mask 正确，响应返回到正确 LSQ ID。
- outstanding 配置：`enableOutstanding` 开关下分别测单请求和多 outstanding；制造不同地址乱序响应，检查 ID 关联正确。
- 相同 word uncached store 合并：在允许合并窗口内发多个 byte mask store，核对 data/mask 合并及地址对齐；已发出/inflight 后同地址请求按实现排队或另分 entry。
- 同地址 uncached load/store 次序：覆盖旧数据转发/新数据等待返回的状态转换，按实现定义检查。
- 下游 denied/corrupt：检查 `nderr`、data error 等状态映射及上游响应。
- flush：请求 flush 后等待队列清空，检查 `empty` 时序和未完成事务不被错误丢弃。
- WFI/暂停：若该接口参与配置场景，检查 WFI 对 outstanding uncache 请求的阻塞/排空行为。

### 4.7 预取、MissTrack 与 SpecMiss

- 软件/硬件 prefetch hit：命中已有 line 时不产生无意义 refill，检查相应统计/来源字段（若测试接口可观测）。
- prefetch miss：检查进入 MissQueue 的请求来源、权限及 refill 安装；对被丢弃或 late prefetch 场景确认不会覆盖 demand 请求。
- demand 合并 prefetch：prefetch 尚未发 Acquire 或已经在途时由 demand 访问同 line，检查合并后 demand 正确完成、来源/优先级更新。
- prefetch 与 demand 资源竞争：填满 MSHR 后检查低优先级预取被拒绝/延迟，不阻塞 demand 进展。
- `MissTrack`：普通 load 命中训练、pending miss 安装、失效/Probe 清除、同 idx 不同 way、hash 冲突和表项替换；检查 lookup 不返回已失效或错误 way。
- `SpecMissReservation`：对候选 miss 进行 reserve、正式 miss 转换、reserve 取消/淘汰、与现有 MSHR 同地址冲突、容量接近满时的资源拒绝。观察 speculative A 请求必须能被对应正式事务正确接管或回收。
- 测试说明：MissTrack/SpecMiss 属于优化路径，应通过顶层可见的 Acquire/latency 或专用 sideband 接口检查，不要把“预测命中”作为架构数据正确性的前提。

### 4.8 ECC、错误注入、cache controller

- ECC 正常读写：在配置启用 tag/data ECC 时填充并回读，确认编码/解码正常且无误报。
- 单 bit / 多 bit 错误：对 tag 和 data 分别注入可纠正及不可纠正错误（以所选 ECC code 能力为准），检查错误上报、读数据/重放/修复或 flush 策略符合 RTL。
- 错误作用范围：验证错误只影响指定 set/way/bank/word，其他地址访问仍正确。
- 伪错误注入控制：通过 cache controller 寄存器配置 bank、mask、delay，再触发访问，检查注入完成标志与错误报告；验证读写权限和寄存器复位值。
- 默认参数通常关闭 ECC/controller 地址可选项，相关用例需单独配置并重新生成 DUT，不能据默认 UT 宣称已覆盖。

### 4.9 替换策略、阵列映射与存储组织

- set/index/tag 解码：访问同 set 不同 tag、相邻 set、相邻 line，确认无别名错误；覆盖虚拟索引/物理 tag 地址组合和 alias 配置边界。
- way 覆盖：填充各 way 后检查命中 way 和替换结果；控制访问次序验证 PLRU 等替换器状态更新规则。
- bank/row 映射：对 bank 边界、row 边界及同 bank 访问施压，检查数据不串位、mask 不偏移，bank conflict 时正确停顿/重放。
- reset：复位后所有有效位/元数据处于无效状态，首次读表现为 miss；复位中途/队列繁忙时按支持的 reset 约束测试。
- 多 SRAM port 同周期读写：安排同地址冲突，验证阵列仲裁/旁路或延迟规则，不能将未定义的 read-during-write 行为当作固定值。

## 5. Toffee + Picker UT 建议组织

1. 以 `DCacheUT` 为 DUT 顶层，保留其 `DCacheIO`、TileLink manager、SpecMiss bridge、uncache control 接口。先检查当前配置实际生成了哪些端口和字段。
2. 实现可配置的简化 L2 agent：维护以 cache line 为单位的 backing memory；处理 AcquireBlock/AcquirePerm，按 TL beat 回 Grant/GrantData；接收 Release/ProbeAck；可以设置 A/D/B/C 通道 ready 延迟、Grant 乱序、denied/corrupt 和 Probe 注入。
3. 实现 LSU agent 和 byte-addressable reference memory。对每个 load/store/AMO 更新参考状态，记录请求 ID、地址、mask、数据和预期完成时机。对 StoreBuffer 转发与 miss 合并，参考模型按已提交请求序列维护顺序。
4. 每个 Decoupled 接口都验证 valid/ready/fire 规则：valid 未握手期间 bits 保持稳定；一次 fire 对应一次事务；下游长时间 backpressure 不丢请求、不重复响应。
5. 每个场景既检查架构结果，也检查协议侧作用。例如 load miss 除数据正确外，还需检查只发出预期 Acquire，Grant 完成后 line 命中；dirty eviction 除新 line 正确外，还需检查旧 line 被写回。
6. 分层实现：先做 load/store hit 与 miss，再做 MSHR/合并和替换，然后做 Probe/Release，再做原子、uncache、prefetch 与 ECC。每个定向测试后增加受限随机序列和可复现 seed。
7. 建议功能覆盖点：请求类型 × hit/miss × cache state × backpressure；load/store size × offset × byte mask；MSHR occupancy × merge stage；Probe param × line state；AMO op × hit/miss；TL channel backpressure × beat index；ECC kind × error type。覆盖点需基于实际配置筛选。

## 6. 分阶段验收清单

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

## 7. 源码入口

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

## 8. 范围说明

这里的“功能点”指 DCache 顶层功能类别及主要可观测行为，不等同于逐条 RTL 分支清单。部分场景受 XiangShan LSU、StoreBuffer、TL manager 或特定参数约束，应以 `DCacheWrapper` 当前端口定义及生成配置校验刺激是否合法。建议先从顶层架构可见行为建立 UT，再针对 LoadPipe、MissQueue、Probe 等模块编写独立模块级测试来定位内部边界条件。
