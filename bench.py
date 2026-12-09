from collections import deque
from importlib import import_module
from pathlib import Path
import sys
import warnings

from toffee import *
from dcache_coverage import make_coverage

# 将 build/ 加入导入路径，下面的 DUTDCacheUT 由 Picker 生成。
sys.path.insert(0, str(Path(__file__).resolve().parent / 'build'))


def load_dut_class(name):
    # 每个 Picker 包都带有 SWIG 辅助类型。只在导入绑定期间过滤这三个类型的弃用提示。
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"^builtin type (SwigPyPacked|SwigPyObject|swigvarlink) has no __module__ attribute$",
            category=DeprecationWarning,
        )
        module = import_module(name)
    return getattr(module, "DUT" + name)


DUTDCacheUT = load_dut_class("DCacheUT")


def initial_line(address):
    # 每个字节由行地址和行内位置决定，方便检查读错位置或回填顺序颠倒。
    return bytes((address // 64 + address // 4096 + i * 37) & 255 for i in range(64))


def bind(dut, prefix):
    # 按端口前缀建立 Toffee 信号组。例如 ld.req_valid 对应 io_lsu_load_0_req_valid。
    bundle = Bundle.from_prefix(prefix, dut).bind(dut)
    # 写 .value 立即驱动输入；时钟由 tick 统一推进。
    bundle.set_write_mode(WriteMode.Imme)
    return bundle


# 一个 Channel 模拟一组下游 L2 端口。DCache 发出取行和写回请求，由 Python 应答。
class Channel:
    def __init__(self, bench, index):
        self.bench = bench
        self.index = index
        self.bus = bind(bench.dut, f'l2_{index}_0_')
        self.bus.a_ready.value = self.bus.c_ready.value = self.bus.e_ready.value = 1
        # pending 保存待发的 D 响应拍，release 拼接写回数据，grants 按 sink 编号记录待确认的授权。
        self.pending = deque()
        self.release = {}
        self.grants = {}
        self.next_sink = 0
        self.release_ack_delay = 2
        self.grant_delay = 2
        self.beat_gap = 0
        self.shared_reads = False
        self.acknowledged = set()
        self.permissions = {}
        self.errors = {}  # address -> (denied, corrupt)
        self.probe_acks = []
        self.a_log = []
        self.sources = []
        self.aliases = {}
        self.c_log = []
        self.stalled = {}
        self.violations = []
        self.payload = {
            lane: [(name, pin) for name, pin in vars(bench.dut).items()
                   if name.startswith(f'l2_{index}_0_{lane}_bits_') and hasattr(pin, 'mIOType')]
            for lane in 'abcde'
        }

    def drive(self):
        valid = bool(self.pending and self.pending[0][0] <= self.bench.cycle)
        self.bus.d_valid.value = int(valid)
        if valid:
            _, opcode, source, sink, data = self.pending[0]
            self.bus.d_bits_opcode.value = opcode
            # size 用字节数的二进制对数编码。6 表示整笔事务传输 64 字节。
            self.bus.d_bits_size.value = 6
            self.bus.d_bits_source.value = source
            self.bus.d_bits_sink.value = sink
            self.bus.d_bits_param.value = self.permissions[sink] if opcode != 6 else 0
            addr = self.grants.get(sink) if opcode != 6 else None
            denied, corrupt = self.errors.get(addr, (0, 0))
            self.bus.d_bits_denied.value = denied
            self.bus.d_bits_corrupt.value = corrupt
            self.bus.d_bits_data.value = data

    def enqueue(self, opcode, source, sink=0, data=0, delay=2):
        self.pending.append((self.bench.cycle + delay, opcode, source, sink, data))

    def sample(self):
        b, env = self.bus, self.bench
        for lane, pins in self.payload.items():
            valid = getattr(b, lane + '_valid').value
            ready = getattr(b, lane + '_ready').value
            if valid or lane in self.stalled:
                bits = tuple(pin.value for _, pin in pins)
                if lane in self.stalled:
                    previous = self.stalled[lane]
                    if not valid or bits != previous:
                        changes = [(name, old, new) for (name, _), old, new in zip(pins, previous, bits)
                                   if old != new]
                        self.violations.append(
                            f'{lane.upper()} changed before handshake, valid={valid}, '
                            f'changes={changes}, {env.context()}')
                if not ready:
                    self.stalled[lane] = bits
                else:
                    self.stalled.pop(lane, None)
        if b.a_valid.value and b.a_ready.value:
            addr, src, op = b.a_bits_address.value, b.a_bits_source.value, b.a_bits_opcode.value
            assert op in (6, 7) and b.a_bits_size.value == 6 and addr % 64 == 0, env.context()
            assert self.index == (addr // 64) % len(env.channels), env.context()
            self.sources.append(b.a_bits_user_reqSource.value)
            self.a_log.append((addr, op, b.a_bits_param.value, src))
            self.aliases[addr] = b.a_bits_user_alias.value
            env.record('A', self.index, addr, src)
            env.acquires.append(addr)
            self.grant(addr, src, op, b.a_bits_param.value)
        if b.c_valid.value and b.c_ready.value:
            addr, src, op = b.c_bits_address.value, b.c_bits_source.value, b.c_bits_opcode.value
            assert op in (4, 5, 6, 7) and b.c_bits_size.value == 6, (env.context(), op, b.c_bits_size.value, addr, b.b_valid.value)
            assert self.index == (addr // 64) % len(env.channels), env.context()
            env.record('C', self.index, addr, src)
            if op in (5, 7):  # ProbeAckData or ReleaseData
                line = self.release.setdefault((src, addr), bytearray())
                line.extend(b.c_bits_data.value.to_bytes(32, 'little'))
                if len(line) < 64:
                    return self.sample_responses()
                # 写回的 64 字节先与参考行比较，校验后再更新 L2，以便下次回填。
                env.compare(addr, bytes(line), env.model.expected(addr))
                env.memory[addr] = bytes(line)
                del self.release[src, addr]
                if op == 7:
                    env.writebacks.append(addr)
            self.c_log.append((addr, op, b.c_bits_param.value))
            if op in (4, 5):
                self.probe_acks.append((addr, op, b.c_bits_param.value))
                return self.sample_responses()
            self.enqueue(6, src, delay=self.release_ack_delay)  # ReleaseAck
        self.sample_responses()

    def grant(self, addr, src, op, grow):
        sink = self.next_sink
        self.next_sink = (sink + 1) % 256
        assert sink not in self.grants, self.bench.context()
        self.grants[sink] = addr
        self.permissions[sink] = int(self.shared_reads and grow == 0)
        if op == 7:  # AcquirePerm -> Grant
            self.enqueue(4, src, sink, delay=self.grant_delay)
        else:  # AcquireBlock -> two GrantData beats
            line = self.bench.memory.get(addr, initial_line(addr))
            # 每个 D 数据拍传 32 字节。先发低地址部分，两拍组成一条缓存行。
            for offset in (0, 32):
                self.enqueue(5, src, sink, int.from_bytes(line[offset:offset+32], 'little'),
                             delay=self.grant_delay + (offset // 32) * self.beat_gap)

    def sample_responses(self):
        b, env = self.bus, self.bench
        # D 的 ready 由 DUT 控制，只有握手后才能弹出队首，发下一拍。
        if b.d_valid.value and b.d_ready.value:
            _, op, src, sink, _ = self.pending.popleft()
            env.record('D', self.index, self.grants.get(sink), src)
            if op == 5:
                env.beats.append(self.grants[sink])
        if b.e_valid.value and b.e_ready.value:
            sink = b.e_bits_sink.value
            assert sink in self.grants and sink not in self.acknowledged, env.context()
            self.acknowledged.add(sink)
            addr = self.grants[sink]
            env.record('E', self.index, addr, b.e_bits_sink.value)
            env.acks.append(addr)
        # The DUT can acknowledge the first beat. Keep the mapping until the
        # final D beat as well, including when a gap separates the two beats.
        for sink in tuple(self.acknowledged):
            if not any(op in (4, 5) and target == sink for _, op, _, target, _ in self.pending):
                del self.grants[sink], self.permissions[sink]
                self.acknowledged.remove(sink)


class DCacheModel(Model):
    def __init__(self):
        super().__init__()
        self.lines = {}

    def expected(self, line):
        return self.lines.get(line, initial_line(line))

    @driver_hook("reader.load")
    def read(self, addr, *, cold=False):
        # 根据请求地址预测 16 字节读值。Toffee 会和 LoadAgent 的返回值比较。
        offset = addr % 64
        return self.expected(addr - offset)[offset:offset + 16]

    @driver_hook("writer.store", sche_order="dut_first", priority=0)
    def write(self, addr, data, mask):
        # 写驱动确认成功后更新参考行；同一周期内优先于下一笔读的预测。
        prior = self.expected(addr)
        self.lines[addr] = bytes(data[i] if mask >> i & 1 else prior[i] for i in range(64))


class DCacheEnv(Env):
    def __init__(self, waveform_filename=None):
        super().__init__()
        self.dut = DUTDCacheUT()
        if waveform_filename is not None:
            if self.dut.GetWaveFormat() != "fst":
                self.dut.Finish()
                raise RuntimeError("当前 DUT 未启用 FST 波形，请在 dcache_verify 目录执行 make build。")
            self.dut.SetWaveform(str(waveform_filename))
        # 把未使用端口也置为空闲状态，防止其他请求端口意外拉高 valid。
        for pin in vars(self.dut).values():
            if hasattr(pin, 'mIOType') and pin.mIOType == pin.In:
                pin.SetWriteMode(pin.Imme)
                pin.value = 0
        self.dut.InitClock('clock')
        self.reader = LoadAgent(self, bind(self.dut, 'io_lsu_load_0_'))
        self.writer = StoreAgent(self, bind(self.dut, 'io_lsu_store_'))
        self.amo = bind(self.dut, 'io_lsu_atomics_')
        self.channels = [Channel(self, i) for i in range(2)
                         if hasattr(self.dut, f'l2_{i}_0_a_valid')]
        # memory 表示下游可读到的数据，model 单独维护按写请求推算的正确值。
        self.memory = {}
        self.model = DCacheModel()
        self.attach(self.model)
        self.acquires, self.beats, self.acks, self.writebacks = [], [], [], []
        self.loads = [self.reader.bundle] + [bind(self.dut, f'io_lsu_load_{i}_') for i in (1, 2)]
        for port in self.loads:
            port.resp_ready.value = 1
        self.prefetch = bind(self.dut, 'io_prefetch_req_')
        self.ctrl = bind(self.dut, 'ctrl_0_')
        self.errors = []
        self.checked = set()
        self.spec_events = []
        self.reservations = {}
        self.responses = [[] for _ in self.loads]
        self.history = deque(maxlen=10)
        self.cycle = self.req_id = self.address = 0
        self.reader.bundle.resp_ready.value = 1
        self.coverage = make_coverage(self)
        self.dut.reset.value = 1
        for group in self.coverage:
            group.sample()
        self.dut.Step(8)
        self.dut.reset.value = 0
        self.dut.Step(300)  # 等待复位后各组元数据初始化
        start_clock(self.dut)

    def context(self):
        return f'cycle={self.cycle} addr={self.address:#x} id={self.req_id} recent={list(self.history)}'

    def record(self, name, channel, addr, src):
        self.history.append((self.cycle, name, channel, hex(addr) if addr is not None else None, src))

    def compare(self, addr, actual, expected):
        assert actual == expected, f'{self.context()} checked={addr:#x} expected={expected.hex()} actual={actual.hex()}'

    # 一个周期内依次驱动输入、刷新组合逻辑、记录本拍握手，再推进时钟。
    async def tick(self):
        for c in self.channels:
            c.drive()
        self.dut.RefreshComb()
        # Emulate the external speculative A buffer. A resolved commit produces
        # one manager request in the reserved slot, without a second ordinary A.
        for lane in self.reservations:
            d = self.dut
            prefix = f'spec_resolve_{lane}_'
            getattr(d, f'spec_committed_{lane}').value = (
                getattr(d, prefix+'valid').value and getattr(d, prefix+'bits_commit').value)
        self.dut.RefreshComb()
        # 与 L2 监视器在同一时刻采样本拍握手，随后等待时钟沿。
        for group in self.coverage:
            group.sample()
        if self.dut.io_error_valid.value:
            d = self.dut
            self.errors.append((d.io_error_bits_paddr.value, d.io_error_bits_source_tag.value,
                                d.io_error_bits_source_data.value, d.io_error_bits_source_l2.value))
        for lane in range(len(self.loads)):
            d = self.dut
            p = self.loads[lane]
            if p.resp_valid.value and p.resp_ready.value:
                self.responses[lane].append((p.resp_bits_miss.value, p.resp_bits_replay.value,
                                             p.resp_bits_data.value))
            prefix = f'spec_resolve_{lane}_'
            if getattr(d, prefix+'valid').value:
                slot, pa, channel, grow, alias = self.reservations.pop(lane)
                assert slot == getattr(d, prefix+'bits_id').value, self.context()
                commit = getattr(d, prefix+'bits_commit').value
                self.spec_events.append(('commit' if commit else 'cancel', lane, slot))
                if commit:
                    assert channel == (pa // 64) % len(self.channels)
                    c = self.channels[channel]
                    c.grant(pa, slot, 6, grow)
                    c.aliases[pa] = alias
                    self.acquires.append(pa)
            prefix = f'spec_candidate_{lane}_'
            if getattr(d, prefix+'valid').value and getattr(d, prefix+'ready').value:
                assert lane not in self.reservations
                slot = tuple(getattr(d, prefix+'bits_'+key).value for key in
                             ('id','paddr','channel','grow','alias'))
                self.reservations[lane] = slot
                self.spec_events.append(('candidate', lane, slot[0]))
        self.checked.clear()
        for c in self.channels:
            c.sample()
        await self.reader.bundle.step()
        for lane in range(len(self.loads)):
            getattr(self.dut, f'spec_committed_{lane}').value = 0
        self.cycle += 1

    async def until(self, pred, what):
        for _ in range(250):
            self.dut.RefreshComb()
            if pred():
                return
            await self.tick()
        raise AssertionError(f'timeout waiting for {what}: {self.context()}')

    async def request(self, port):
        # 保持请求有效，等 ready 后跨过接收请求的时钟沿，再撤掉 valid。
        port.req_valid.value = 1
        await self.until(lambda: port.req_ready.value, 'req_ready')
        self.record('LSU', '-', self.address, self.req_id)
        await self.tick()
        port.req_valid.value = 0

    def begin(self, addr):
        self.address = addr
        self.req_id = (self.req_id + 1) % 64


class LoadAgent(Agent):
    def __init__(self, bench, bundle):
        self.bench = bench
        super().__init__(bundle)

    @driver_method()
    async def load(self, addr, *, cold=False):
        bench = self.bench
        bench.begin(addr)
        # 清零地址最低 6 位得到行首，用 offset 找出本次 16 字节读取对应的参考数据。
        line = addr & ~63
        offset = addr - line
        assert offset % 16 == 0
        before = (bench.acquires.count(line), bench.beats.count(line), bench.acks.count(line))
        p = self.bundle
        p.req_bits_vaddr.value = p.req_bits_vaddr_dup.value = addr
        p.req_bits_cmd.value = 0
        p.req_bits_id.value = bench.req_id
        p.req_bits_mask.value = 0xffff
        p.is128Req.value = 1
        p.req_bits_replayCarry_valid.value = 0
        saw_miss = False
        for attempt in range(30):
            p.req_bits_isFirstIssue.value = int(attempt == 0)
            await bench.request(p)
            # 上一拍 S0 已接收虚拟地址，本拍 S1 提供两份物理地址。测试让虚拟地址等于物理地址。
            p.s1_paddr_dup_lsu.value = p.s1_paddr_dup_dcache.value = addr
            await bench.until(lambda: p.resp_valid.value, 'S2 load response')
            miss, replay = p.resp_bits_miss.value, p.resp_bits_replay.value
            saw_miss |= bool(miss)
            if not miss and not replay:
                assert p.s2_hit.value, bench.context()
                actual = p.resp_bits_data.value.to_bytes(16, 'little')
                await bench.tick()
                break
            assert cold or not miss, bench.context()
            # 下一次重试带上 DUT 返回的预测信息，以便重新选择缓存路。
            p.req_bits_replayCarry_valid.value = p.resp_bits_replayCarry_valid.value
            p.req_bits_replayCarry_real_way_en.value = p.resp_bits_replayCarry_real_way_en.value
            await bench.tick()
            if miss and not replay:
                await bench.until(lambda: bench.acks.count(line) > before[2], 'GrantAck')
            for _ in range(6):
                await bench.tick()
        else:
            raise AssertionError('load never hit: ' + bench.context())
        if cold:
            await bench.until(lambda: bench.acks.count(line) > before[2], 'cold refill')
        # 比较本次读取新增的取行、回填数据拍和确认数。冷读预期 (1,2,1)，命中读预期 (0,0,0)。
        after = (bench.acquires.count(line), bench.beats.count(line), bench.acks.count(line))
        assert saw_miss == cold and tuple(a-b for a,b in zip(after,before)) == ((1,2,1) if cold else (0,0,0)), bench.context()
        return actual


class StoreAgent(Agent):
    def __init__(self, bench, bundle):
        self.bench = bench
        super().__init__(bundle)

    @driver_method()
    async def store(self, addr, data, mask):
        bench = self.bench
        bench.begin(addr)
        p = self.bundle
        p.req_bits_cmd.value = 1
        p.req_bits_addr.value = p.req_bits_vaddr.value = addr
        p.req_bits_id.value = bench.req_id
        p.req_bits_mask.value = mask
        p.req_bits_data.value = int.from_bytes(data, 'little')
        for _ in range(30):
            await bench.request(p)
            await bench.until(lambda: p.main_pipe_hit_resp_valid.value or p.replay_resp_valid.value, 'store response')
            if p.main_pipe_hit_resp_valid.value:
                assert p.main_pipe_hit_resp_bits_id.value == bench.req_id, bench.context()
                assert not p.main_pipe_hit_resp_bits_replay.value, bench.context()
                # MSHR 接收的写 miss 也通过此端口确认；数据随后才回填到缓存。
                handled_miss = p.main_pipe_hit_resp_bits_miss.value
                grants_before = bench.acks.count(addr)
                await bench.tick()
                if handled_miss:
                    await bench.until(lambda: bench.acks.count(addr) > grants_before, 'store miss GrantAck')
                    await bench.until(lambda: bench.dut.io_mshr_store_empty.value, 'store refill completion')
                return
            assert p.replay_resp_bits_id.value == bench.req_id, bench.context()
            assert p.replay_resp_bits_replay.value, bench.context()
            await bench.tick()
        raise AssertionError('store never completed: ' + bench.context())
