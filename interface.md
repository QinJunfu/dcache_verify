# DCacheUT 接口与验证驱动

下文的“当前环境”记录基础版两个 Agent 的实现。扩展回归的驱动、覆盖组和用例入口见新版验证计划第 3 节。[功能点与测试点映射](verify.md#3-从验证计划定位测试)

`DCacheUT` 是香山 L1 数据缓存的独立仿真顶层。它封装 `DCacheWrapper`，上接 LSU，下接两组 TileLink 接口。`dcache_verify` 通过 Picker 生成的 `DUTDCacheUT` 访问 RTL 端口，由 Toffee 驱动上层请求，由 Python `Channel` 模拟下游 L2。本文的方向和位宽以当前生成的顶层为准。 [DCacheUT.scala](../XiangShan/src/test/scala/top/DCacheUT.scala) · [DCacheUT.sv](../XiangShan/build/dcache/rtl/DCacheUT.sv) · [bench.py](bench.py)

```mermaid
flowchart LR
    T["Toffee 用例"] --> L["LoadAgent · reader.load"]
    T --> S["StoreAgent · writer.store"]
    L <-->|"io_lsu_load_0_*"| D["DCacheUT"]
    S <-->|"io_lsu_store_*"| D
    D <-->|"l2_0_0_*"| C0["L2 Channel 0"]
    D <-->|"l2_1_0_*"| C1["L2 Channel 1"]
    C0 <--> M["共享的模拟 L2 memory"]
    C1 <--> M
```

## 上层 LSU 接口

表中的输入和输出均以 DCacheUT 为参照。带 `valid/ready` 的接口在两者同为 1 的时钟沿传输。发送方等待握手时保持请求有效及字段稳定。只带 `valid` 的响应由接收方在有效拍采样。

| 端口前缀 | 用途 | 当前验证环境 |
| --- | --- | --- |
| `io_lsu_load_{0,1,2}_` | 三条读流水线，各自有请求、S1 地址和 S2 响应 | `LoadAgent` 绑定端口 0 |
| `io_lsu_sta_{0,1}_` | Store 地址流水线接口 | 当前 RTL 将两个端口的 `req_ready` 和 `resp_valid` 固定为 0 |
| `io_lsu_store_` | Store Buffer（Sbuffer）向 DCache 主流水线发送行级写入 | `StoreAgent` 绑定此端口 |
| `io_lsu_atomics_` | 原子操作请求和响应 | `test_amoadd_d` 直接绑定此端口并驱动一次命中的 `AMOADD.D` |
| `io_lsu_loadWakeup_*`、`io_lsu_release_*` | 带 MSHR 编号的 Load 唤醒、用于 LSU 读读违例检查的缓存行释放提示 | Agent 通过 LSU 响应与 L2 事件判断进度 |
| `io_lsu_forward_D_*`、`io_lsu_forward_mshr_*`、`io_lsu_forward_mshrStData_*` | LSU 查询 D 通道回填、MSHR 数据或 MSHR 中的 Store 数据 | 当前用例让这些查询输入保持空闲 |

### Load 端口

下表使用 `io_lsu_load_0_` 后缀，例如 `req_valid` 对应 `io_lsu_load_0_req_valid`。

| 阶段 | 信号后缀 | 方向与位宽 | 含义 |
| --- | --- | --- | --- |
| S0 | `req_valid`、`req_ready` | 输入、输出，各 1 位 | 接收读请求 |
| S0 | `req_bits_vaddr`、`req_bits_vaddr_dup` | 输入，各 50 位 | 两份虚拟地址 |
| S0 | `req_bits_mask`、`is128Req` | 输入，16 位、1 位 | Agent 设为 `0xffff` 和 1，发起 128 位读 |
| S0 | `req_bits_id`、`req_bits_isFirstIssue` | 输入，6 位、1 位 | 请求编号及首次发射标记 |
| S0 | `req_bits_replayCarry_valid`、`req_bits_replayCarry_real_way_en` | 输入，1 位、4 位 | 重试时携带前一次响应给出的缓存路信息 |
| S1 | `s1_paddr_dup_lsu`、`s1_paddr_dup_dcache` | 输入，各 48 位 | S0 握手后的下一拍提供两份物理地址 |
| S1、S2 | `s1_kill`、`s2_kill` | 输入，各 1 位 | 取消对应阶段的请求，当前 Agent 保持为 0 |
| S2 | `resp_valid`、`resp_ready` | 输出、输入，各 1 位 | 响应有效及 LSU 接收状态。LoadPipe 要求有效拍的 LSU 已就绪，环境将 `resp_ready` 常置 1 |
| S2 | `resp_bits_miss`、`resp_bits_replay`、`s2_hit` | 输出，各 1 位 | 判断是否缺失、是否需要重试，以及流水线命中状态 |
| S2 | `resp_bits_data`、`resp_bits_id` | 输出，128 位、6 位 | Agent 在成功命中时取数据。当前生成 RTL 将响应 ID 固定为 0 |
| S2 | `resp_bits_replayCarry_valid`、`resp_bits_replayCarry_real_way_en` | 输出，1 位、4 位 | Agent 将这两个字段带入下一次重试 |

一条缓存行有 64 字节。当前 Agent 每次读取一个 16 字节对齐的数据块。整行读回由 `read_line()` 按行内偏移 `0、16、32、48` 发起四次读。 [LoadPipe.scala](../XiangShan/src/main/scala/xiangshan/cache/dcache/loadpipe/LoadPipe.scala) · [test_dcache.py](test_dcache.py)

### Store 端口

下表使用 `io_lsu_store_` 后缀。Sbuffer 请求把地址、数据和字节掩码放在同一次握手中。

| 信号后缀 | 方向与位宽 | 含义 |
| --- | --- | --- |
| `req_valid`、`req_ready` | 输入、输出，各 1 位 | 接收行级写请求 |
| `req_bits_cmd` | 输入，5 位 | 普通 Store 使用 `M_XWR = 1` |
| `req_bits_vaddr`、`req_bits_addr` | 输入，50 位、48 位 | 虚拟地址、物理地址。当前用例传入同一个 64 字节对齐的行首地址 |
| `req_bits_data`、`req_bits_mask` | 输入，512 位、64 位 | 整行数据及逐字节写使能。`mask[i] = 1` 写入从行首起第 `i` 个字节 |
| `req_bits_id` | 输入，6 位 | 请求编号，响应会回送该编号 |
| `main_pipe_hit_resp_valid`、`main_pipe_hit_resp_bits_{miss,replay,id}` | 输出，1 位、1 位、1 位、6 位 | `miss=0` 表示写命中。`miss=1` 表示写 miss 已被 Miss Queue 中的 MSHR 接收，数据随后回填。两种响应的 `replay` 都为 0 |
| `replay_resp_valid`、`replay_resp_bits_{miss,replay,id}` | 输出，1 位、1 位、1 位、6 位 | `miss=1, replay=1` 时要求重新提交原请求 |

两类 Store 响应均为 `ValidIO`，只有 `valid` 和负载。两类响应中的 `bits_data` 在当前 RTL 中固定为 0。MSHR（Miss Status Holding Register）跟踪等待下游响应和回填的请求。顶层的 `io_mshr_store_empty` 输出表示 Miss Queue 的条目及请求流水级都已没有待处理的 Store miss。 [DCacheWrapper.scala](../XiangShan/src/main/scala/xiangshan/cache/dcache/DCacheWrapper.scala) · [MainPipe.scala](../XiangShan/src/main/scala/xiangshan/cache/dcache/mainpipe/MainPipe.scala) · [MissQueue.scala](../XiangShan/src/main/scala/xiangshan/cache/dcache/mainpipe/MissQueue.scala)

## 下层 L2 接口

两组 TileLink 端口的前缀分别为 `l2_0_0_` 和 `l2_1_0_`，每组都有 A、B、C、D、E 五个子通道。下表的方向指 `valid` 和 `bits`，`ready` 由接收方驱动。比如 `l2_0_0_d_valid` 是 L2 输入给 DCacheUT 的响应，`l2_0_0_d_ready` 是 DUT 返回的就绪信号。

| 子通道 | 方向 | 用途及当前 L2 模型行为 |
| --- | --- | --- |
| A | DCache → L2 | `AcquireBlock (6)` 取整行数据和权限，模型排入两拍 `GrantData`。`AcquirePerm (7)` 申请权限，模型排入一拍 `Grant` |
| B | L2 → DCache | `Probe` 用于一致性探测。模型保持 `b_valid=0` |
| C | DCache → L2 | `Release (6)` 一拍，不带数据。`ReleaseData (7)` 两拍，模型拼成整行，与参考模型比对后写入模拟 L2。两类事务均由 `ReleaseAck` 确认。TileLink 的 Probe 响应也由 C 返回 |
| D | L2 → DCache | `Grant (4)`、`GrantData (5)`、`ReleaseAck (6)`。模型使用队首响应驱动，只有 `d_valid && d_ready` 才出队 |
| E | DCache → L2 | `GrantAck` 确认收到授权。模型按 `sink` 找到对应行地址并记录确认 |

A、B、C 的 `address` 为 48 位，A 到 D 的 `source` 为 6 位，D 和 E 的 `sink` 为 8 位。A/B/C/D 的 `size` 为 3 位，`size=6` 表示整笔事务是 `2⁶ = 64` 字节。数据总线每拍传 256 位（32 字节），带整行数据的 `GrantData` 和 `ReleaseData` 各用两拍。模型按小端序处理数据，低地址的 32 字节在前。

模型各用一个 `Channel` 绑定一组端口。每组独立维护 D 响应队列、写回拼接状态和 `sink` 到行地址的映射，两组共享 `memory`。模型在建环境时拉高 `a_ready`、`c_ready`、`e_ready`。Grant 响应沿用请求的 `source`，由模型分配 `sink`，并授予 `toT` 权限。D 响应默认入队后等待 2 个仿真周期才可发出。Replay 用例将 `release_ack_delay` 设为 50，让对被替换行的新请求遇到仍在等待确认的写回队列条目。 [bench.py](bench.py) · [test_dcache.py](test_dcache.py)

`io_l2_hint_{0,1}_*` 是顶层单独的 L2 hint 输入，包含 `valid`、`sourceId` 和 `isKeyword`。当前环境保持 hint 空闲，D 通道的 `denied` 和 `corrupt` 也保持为 0。 [DCacheUT.sv](../XiangShan/build/dcache/rtl/DCacheUT.sv)

## Toffee 驱动设计

### 共用环境与时钟

每个用例由 `@toffee_test.fixture` 创建一个 `DCacheEnv(Env)`。环境持有 DUT、两个 Agent、两组 L2 `Channel` 和 `DCacheModel`。`bind()` 用 `Bundle.from_prefix()` 将 RTL 端口映射为 Python 信号，例如 `reader.bundle.req_valid` 驱动 `io_lsu_load_0_req_valid`。环境先将 DUT 输入清零，再配置各端口的空闲值、复位并等待缓存元数据初始化。 [bench.py](bench.py) · [test_dcache.py](test_dcache.py)

`request()` 拉高请求 `valid`，等待 `ready`，推进一个周期完成握手，再拉低 `valid`。`tick()` 先驱动两组 L2 的 D 响应并刷新组合逻辑，再采样覆盖点和 L2 握手，最后推进一个时钟周期。两个 Agent 都由用例逐笔 `await`，共用 `cycle`、`req_id` 和 L2 事件记录。单次等待最多推进 250 拍，每笔读写最多尝试 30 次。

### LoadAgent

`await cache.reader.load(addr, cold=False)` 返回最终命中的 16 字节。合法的测试地址按 16 字节对齐。每笔逻辑读复用一个 6 位请求 ID，Agent 按顺序采样响应。

1. S0 将 `addr` 填入两份虚拟地址，设置 128 位读取模式和掩码。首次发射置 `isFirstIssue=1`。S0 握手后的 S1，将同一个 `addr` 填入两份物理地址。
2. 等待 S2 的 `resp_valid`。若 `miss=0, replay=0`，检查 `s2_hit=1`，把 `resp_bits_data` 按小端序转成 16 字节并完成此笔读。
3. 若收到 miss 或 replay，保存 `replayCarry` 给下一次 S0 请求，并将 `isFirstIssue` 清零。`miss=1, replay=0` 时，Agent 等本行新增一个 L2 `GrantAck`。需要重试的分支随后都再等 6 拍，用原地址重新发射。
4. `cold=True` 要求本次至少看到一次 miss，且本行的新增计数为 1 次 A 请求、2 拍 `GrantData`、1 次 `GrantAck`。`cold=False` 要求全程没有 miss，三个计数的增量都为 0。`cold` 是用例对预期行为的指定。

### StoreAgent

`await cache.writer.store(addr, data, mask)` 接受行首地址、64 字节数据和 64 位掩码。Agent 把 `data` 按小端序打包到 512 位端口，以同一个 ID 重试同一笔写入。

1. 提交写请求后，等待 `main_pipe_hit_resp_valid` 或 `replay_resp_valid`。
2. 收到 `replay_resp` 时，检查响应 ID 与 `replay=1`，跨过当前响应拍后重发原请求。
3. 收到 `main_pipe_hit_resp` 时，检查响应 ID 与 `replay=0`。如果 `miss=0`，跨过响应拍后返回。
4. 如果 `miss=1`，记录当前行的 GrantAck 计数并跨过响应拍，再等待该行新增一个 `GrantAck`，随后等待 `io_mshr_store_empty=1` 才返回。E 通道携带的是对 TileLink 授权的确认，主流水线还需要完成数据回填。这样用例可以在 `store()` 返回后立即发起命中读检查。

### 参考数据与写回检查

`DCacheModel` 通过 `self.attach(self.model)` 挂到 `Env`。`@driver_hook("reader.load")` 根据参考行和行内偏移给出期望的 16 字节，Toffee 与 `LoadAgent` 的返回值比较。`@driver_hook("writer.store", sche_order="dut_first", priority=0)` 在 `StoreAgent` 完成后，按字节掩码更新参考行。

`model.lines` 记录从 LSU 观察到的期望数据，`memory` 记录模拟 L2 持有的数据。两者首次访问某行时使用同一个 `initial_line()` 生成初值。普通写入完成时更新参考行。脏行逐出时，L2 模型收到两拍 `ReleaseData` 后用参考行校验 64 字节，再更新 `memory`。随后重新取回该行时，L2 从 `memory` 取数据。 [bench.py](bench.py)
