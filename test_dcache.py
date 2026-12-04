import toffee_test
from toffee_test.reporter import set_func_coverage
from bench import DCacheEnv

BASE = 0x80000000


# Toffee fixture 为每个带 cache 参数的用例新建环境；yield 交给用例，finally 在用例结束时关闭仿真。
@toffee_test.fixture
async def cache(request):
    bench = DCacheEnv()
    try:
        yield bench
    finally:
        bench.dut.Finish()
        set_func_coverage(request, bench.coverage)


async def read_line(cache, addr):
    # 每次读取 16 字节，从四个偏移读完一行。
    for offset in range(0, 64, 16):
        await cache.reader.load(addr + offset)


@toffee_test.testcase
async def test_print(cache):
    print("Hello world!\n");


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
async def test_dirty_replacement(cache):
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
    await cache.reader.load(victim, cold=True)
    await read_line(cache, victim)

