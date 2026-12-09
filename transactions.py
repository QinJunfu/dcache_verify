"""Shared LSU, TileLink and controller transactions for the DCacheUT suites."""

BASE = 0x80000000


async def clocks(env, n):
    for _ in range(n):
        await env.tick()


def prepare_load(p, va, cmd=0, mask=0xffff):
    p.req_bits_cmd.value = cmd
    p.req_bits_vaddr.value = p.req_bits_vaddr_dup.value = va
    p.req_bits_isFirstIssue.value = 1
    p.req_bits_replayCarry_valid.value = 0
    p.req_bits_mask.value = mask
    p.is128Req.value = int(mask == 0xffff)


async def issue(env, addr, *, lane=0, va=None, cmd=0, mask=0xffff, kill=0):
    """One S0 issue. Return at S2 so tests can overlap outstanding misses."""
    env.begin(addr)
    p = env.loads[lane]
    prepare_load(p, addr if va is None else va, cmd, mask)
    await env.request(p)
    p.s1_paddr_dup_lsu.value = p.s1_paddr_dup_dcache.value = addr
    p.s1_kill.value = int(kill == 1)
    await env.tick()
    p.s1_kill.value = 0
    p.s2_kill.value = int(kill == 2)
    env.dut.RefreshComb()
    return p


async def checked(env, point, label):
    env.checked.add((point, label))
    await env.tick()


def channel(env, addr):
    return env.channels[(addr // 64) % len(env.channels)]


async def installed(env, addr):
    await env.until(lambda: addr in env.acks and env.beats.count(addr) >= 2, 'GrantAck')
    await clocks(env, 12)
    await env.reader.load(addr)


async def send_probe(env, addr, cap, data=False, *, wait=True):
    ch = channel(env, addr)
    b = ch.bus
    before = len(ch.probe_acks)
    b.b_bits_opcode.value = 6
    b.b_bits_param.value = cap
    b.b_bits_size.value = 6
    b.b_bits_source.value = 0
    b.b_bits_address.value = addr
    b.b_bits_mask.value = (1 << 32) - 1
    b.b_bits_data.value = (ch.aliases.get(addr, 0) << 1) | int(data)
    b.b_valid.value = 1
    await env.until(lambda: b.b_ready.value, 'Probe ready')
    await env.tick()
    b.b_valid.value = 0
    if wait:
        await env.until(lambda: len(ch.probe_acks) > before, 'ProbeAck')
        return ch.probe_acks[before]


async def atomic(env, addr, cmd, width, rhs, compare=0):
    env.begin(addr)
    p = env.amo
    p.req_bits_source.value = 2
    p.req_bits_cmd.value = cmd
    p.req_bits_addr.value = p.req_bits_vaddr.value = addr
    p.req_bits_word_idx.value = (addr % 64) // 8
    p.req_bits_amo_data.value = rhs
    p.req_bits_amo_cmp.value = compare
    p.req_bits_amo_mask.value = (1 << width) - 1
    for _ in range(16):
        await env.request(p)
        await env.until(lambda: p.resp_valid.value, 'atomic response')
        assert p.resp_bits_source.value == 2 and not p.resp_bits_error.value, env.context()
        if not p.resp_bits_replay.value:
            assert not p.resp_bits_miss.value
            result = p.resp_bits_data.value & ((1 << (8 * width)) - 1)
            await env.tick()
            return result
        await clocks(env, 4)
    raise AssertionError(env.context())


async def ctrl_access(cache, offset, data=None):
    b = cache.ctrl
    b.d_ready.value = 1
    b.a_bits_address.value = 0x38022000 + offset
    b.a_bits_size.value = 3
    b.a_bits_mask.value = 0xff
    b.a_bits_opcode.value = 4 if data is None else 0
    b.a_bits_data.value = data or 0
    b.a_valid.value = 1
    await cache.until(lambda:b.a_ready.value, 'controller request')
    await cache.tick()
    b.a_valid.value = 0
    await cache.until(lambda:b.d_valid.value, 'controller response')
    assert b.d_bits_opcode.value == int(data is None) and not b.d_bits_denied.value
    result = b.d_bits_data.value
    await cache.tick()
    return result


async def read_line(cache, addr):
    # 每次读取 16 字节，从四个偏移读完一行。
    for offset in range(0, 64, 16):
        await cache.reader.load(addr + offset)


async def evict_dirty_line(cache):
    dirty = set()
    for i in range(16):
        # 将 i 的四位复制到两个位置，异或时抵消，使不同地址落到同一缓存组。
        addr = BASE | (i << 16) | (i << 12)
        await cache.reader.load(addr, cold=True)
        await cache.writer.store(addr, bytes((19 * i + 7 * j + 3) & 255 for j in range(64)), (1 << 64) - 1)
        dirty.add(addr)
        if cache.writebacks:
            break
    await cache.until(lambda: bool(cache.writebacks), 'dirty eviction')
    # 使用总线上实际写回的地址重新取行，检验模拟 L2 返回更新后的数据。
    victim = cache.writebacks[0]
    assert victim in dirty, cache.context()
    return victim


async def evict_with_ack_pending(cache):
    # 拉长 L2 的写回确认窗口，使同地址请求遇到仍有效的写回队列项。
    for channel in cache.channels:
        channel.release_ack_delay = 50
    return await evict_dirty_line(cache)
