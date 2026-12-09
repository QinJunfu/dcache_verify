import toffee_test
from transactions import BASE, evict_dirty_line, evict_with_ack_pending, read_line


@toffee_test.testcase
async def test_cold_refill_and_hit(cache):
    # 两个地址各自先经历一次冷读，再检查整行均可命中。
    for addr in (BASE, BASE + 64):
        await cache.reader.load(addr, cold=True)
        await read_line(cache, addr)


@toffee_test.testcase
async def test_line_offsets_and_adjacent_lines(cache):
    # 16-byte LSU 请求覆盖一行的四个对齐片段，并检查相邻行独立分配。
    first = BASE + 64 * 8
    second = first + 64
    await cache.reader.load(first, cold=True)
    await read_line(cache, first)
    await cache.reader.load(second, cold=True)
    await read_line(cache, second)


@toffee_test.testcase
async def test_store_miss_then_load(cache):
    # 写 miss 应取得行权限并最终将写入内容安装到缓存。
    addr = BASE + 64 * 16
    data = bytes((0xA5 + 13 * i) & 0xff for i in range(64))
    await cache.writer.store(addr, data, (1 << 64) - 1)
    await read_line(cache, addr)


@toffee_test.testcase
async def test_repeated_partial_stores(cache):
    addr = BASE + 64 * 24
    await cache.reader.load(addr, cold=True)
    for mask in (0x000000000000ffff, 0x00000000ffff0000,
                 0x000000ff00000000, 0xff00000000000000):
        data = bytes((0xD3 - 7 * i) & 0xff for i in range(64))
        await cache.writer.store(addr, data, mask)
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

    amo = cache.amo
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


@toffee_test.testcase
async def test_dirty_replacement(cache):
    victim = await evict_dirty_line(cache)
    await cache.reader.load(victim, cold=True)
    await read_line(cache, victim)


def replay_hits(cache, point_name):
    points = [point for group in cache.coverage for point in group.as_dict()['points']]
    point = next(p for p in points if p['name'] == point_name)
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
