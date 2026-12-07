import asyncio
from pathlib import Path
import toffee_test
from toffee_test.reporter import set_func_coverage, set_line_coverage
from bench import DCacheEnv, bind

BASE = 0x80000000


# Toffee fixture 为每个带 cache 参数的用例新建环境；yield 交给用例，finally 在用例结束时关闭仿真。
@toffee_test.fixture
async def cache(request):
    waveform_dir = Path(__file__).resolve().parent / "build" / "waveform"
    waveform_dir.mkdir(parents=True, exist_ok=True)
    bench = DCacheEnv(waveform_filename=waveform_dir / f"{request.node.name}.fst")
    coverage_file = None
    try:
        if request.config.getoption("--toffee-report"):
            report_dir = Path(request.config.option.report[0]).resolve().parent
            coverage_file = report_dir / f"{request.node.name}.dat"
            bench.dut.SetCoverage(str(coverage_file))
        yield bench
    finally:
        # 用例断言提前退出时，先停下 Toffee 时钟，再释放底层仿真对象。
        for task in asyncio.all_tasks():
            if task.get_name() == "__clock_loop":
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        bench.dut.Finish()
        set_func_coverage(request, bench.coverage)
        if coverage_file is not None:
            # DCacheUT_top.sv 是 Picker 生成的仿真外壳，统计范围只包含被测 RTL。
            set_line_coverage(request, str(coverage_file), ignore="*/DCacheUT_top.sv")


async def read_line(cache, addr):
    # 每次读取 16 字节，从四个偏移读完一行。
    for offset in range(0, 64, 16):
        await cache.reader.load(addr + offset)


@toffee_test.testcase
async def test_cold_refill_and_hit(cache):
    # 两个地址各自先经历一次冷读，再检查整行均可命中。
    for addr in (BASE, BASE + 64):
        await cache.reader.load(addr, cold=True)
        await read_line(cache, addr)


@toffee_test.testcase
async def test_masked_store(cache):
    await cache.reader.load(BASE, cold=True)
    for mask in (1 << 7, 0x8100800100020041):
        # 把原值逐字节取反，这样误写未选中字节和漏写选中字节都会被读回检查发现。
        data = bytes(b ^ 0xff for b in cache.model.expected(BASE))
        await cache.writer.store(BASE, data, mask)
        await read_line(cache, BASE)


@toffee_test.testcase
async def test_amoadd_d(cache):
    await cache.reader.load(BASE, cold=True)
    prior = cache.model.expected(BASE)
    old_value = int.from_bytes(prior[:8], "little")
    operand = 0x100000001
    expected = (old_value + operand) % (1 << 64)

    amo = bind(cache.dut, "io_lsu_atomics_")
    cache.begin(BASE)
    amo.req_bits_source.value = 2  # AMO_SOURCE
    amo.req_bits_cmd.value = 0x08  # M_XA_ADD
    amo.req_bits_addr.value = amo.req_bits_vaddr.value = BASE
    amo.req_bits_word_idx.value = 0
    amo.req_bits_amo_data.value = operand
    amo.req_bits_amo_mask.value = 0xff  # 行首的低 8 字节
    await cache.request(amo)
    await cache.until(lambda: amo.resp_valid.value, "AMOADD.D response")
    assert amo.resp_bits_source.value == 2, cache.context()
    assert not any((amo.resp_bits_miss.value, amo.resp_bits_replay.value,
                    amo.resp_bits_error.value)), cache.context()
    returned = amo.resp_bits_data.value & ((1 << 64) - 1)
    cache.compare(BASE, returned.to_bytes(8, "little"), prior[:8])
    await cache.tick()

    # 普通 load 由参考模型检查整行，包括 AMO 未修改的字节。
    cache.model.lines[BASE] = expected.to_bytes(8, "little") + prior[8:]
    await read_line(cache, BASE)


async def evict_dirty_line(cache):
    dirty = set()
    for i in range(16):
        # 将 i 的四位复制到两个位置，异或时抵消，使不同地址落到同一缓存组。
        addr = BASE | (i << 16) | (i << 12)
        await cache.reader.load(addr, cold=True)
        await cache.writer.store(addr, bytes((19*i + 7*j + 3) & 255 for j in range(64)), (1 << 64)-1)
        dirty.add(addr)
        if cache.writebacks:
            break
    await cache.until(lambda: bool(cache.writebacks), 'dirty eviction')
    # 使用总线上实际写回的地址重新取行，检验模拟 L2 返回更新后的数据。
    victim = cache.writebacks[0]
    assert victim in dirty, cache.context()
    return victim


@toffee_test.testcase
async def test_dirty_replacement(cache):
    victim = await evict_dirty_line(cache)
    await cache.reader.load(victim, cold=True)
    await read_line(cache, victim)


async def evict_with_ack_pending(cache):
    # 拉长 L2 的写回确认窗口，使同地址请求遇到仍有效的写回队列项。
    for channel in cache.channels:
        channel.release_ack_delay = 50
    return await evict_dirty_line(cache)


def replay_hits(cache, point_name):
    point = next(p for p in cache.coverage.as_dict()['points'] if p['name'] == point_name)
    return next(b['hints'] for b in point['bins'] if b['name'] == 'replay')


@toffee_test.testcase
async def test_load_replay(cache):
    victim = await evict_with_ack_pending(cache)
    before = replay_hits(cache, 'load_response')
    # 复用同一请求重试，Toffee 参考模型比较最终读出的数据。
    await cache.reader.load(victim, cold=True)
    assert replay_hits(cache, 'load_response') > before, cache.context()


@toffee_test.testcase
async def test_store_replay(cache):
    victim = await evict_with_ack_pending(cache)
    before = replay_hits(cache, 'store_response')
    data = bytes(b ^ 0xff for b in cache.model.expected(victim))
    await cache.writer.store(victim, data, 0x8100800100020041)
    assert replay_hits(cache, 'store_response') > before, cache.context()
    await read_line(cache, victim)

