import random
import pytest
import toffee_test
from bench import bind
from transactions import BASE, atomic, channel, checked, clocks, installed, issue, prepare_load, read_line, send_probe


@pytest.mark.parametrize('width', [1, 2, 4, 8])
@pytest.mark.parametrize('offset', [0, 7, 15, 63])
@toffee_test.testcase
async def test_scalar_load(cache, width, offset):
    # The LSU splits at 16B boundaries. Check only the requested byte lanes.
    remaining = width
    cursor = BASE + offset
    result = bytearray()
    while remaining:
        line = cursor & ~63
        if line not in cache.acquires:
            await cache.reader.load(line, cold=True)
        lane = cursor % 16
        part = min(remaining, 16 - lane)
        p = await issue(cache, cursor, mask=((1 << part) - 1) << lane)
        assert p.resp_valid.value and p.s2_hit.value and not p.resp_bits_replay.value
        result.extend(p.resp_bits_data.value.to_bytes(16, 'little')[lane:lane + part])
        await cache.tick()
        remaining -= part
        cursor += part
    expected = cache.model.expected(BASE) + cache.model.expected(BASE + 64)
    cache.compare(BASE + offset, bytes(result), expected[offset:offset + width])


@pytest.mark.parametrize('layout', ['same_row', 'same_bank', 'different_bank', 'same_set'])
@toffee_test.testcase
async def test_parallel_loads(cache, layout):
    addresses = {'same_row': [BASE] * 3, 'same_bank': [BASE, BASE + 256, BASE + 512],
                 'different_bank': [BASE, BASE + 16, BASE + 32],
                 'same_set': [BASE, BASE + 0x11000, BASE + 0x22000]}[layout]
    for line in sorted({addr & ~63 for addr in addresses}):
        await cache.reader.load(line, cold=True)
    before = [len(r) for r in cache.responses]
    for lane, (p, addr) in enumerate(zip(cache.loads, addresses)):
        prepare_load(p, addr)
        p.req_bits_lqIdx_value.value = lane
        p.req_bits_debug_robIdx.value = 11 + lane
        p.req_valid.value = 1
    cache.dut.RefreshComb()
    assert all(p.req_ready.value for p in cache.loads)
    await cache.tick()
    for p, addr in zip(cache.loads, addresses):
        p.req_valid.value = 0
        p.s1_paddr_dup_lsu.value = p.s1_paddr_dup_dcache.value = addr
    cache.dut.RefreshComb()
    disabled = [bool(p.s1_disable_fast_wakeup.value) for p in cache.loads]
    await cache.tick()
    cache.dut.RefreshComb()
    for lane, p in enumerate(cache.loads):
        assert p.resp_valid.value and p.resp_bits_debug_robIdx.value == 11 + lane
        if p.s2_bank_conflict.value:
            assert p.resp_bits_replay.value and disabled[lane]
    await clocks(cache, 3)
    for lane, addr in enumerate(addresses):
        response, = cache.responses[lane][before[lane]:]
        miss, replay, data = response
        if replay:
            # Retry on the original port and compare the final response.
            p = await issue(cache, addr, lane=lane)
            assert p.resp_valid.value and not p.resp_bits_replay.value
            data = p.resp_bits_data.value
            await cache.tick()
        else:
            assert not miss
        cache.compare(addr, data.to_bytes(16, 'little'), cache.model.expected(addr & ~63)[addr % 64:addr % 64 + 16])
    await checked(cache, 'three_loads', layout)


@pytest.mark.parametrize('kill', [0, 1, 2])
@toffee_test.testcase
async def test_translation_cancel(cache, kill):
    # Two VAs with the same page offset and set hash; the physical tag comes in S1.
    va = BASE + 0x11000
    p = await issue(cache, BASE, va=va, kill=kill)
    if kill == 1:
        assert not p.resp_valid.value
    await cache.tick()
    p.s2_kill.value = 0
    await clocks(cache, 15)
    if kill:
        assert not cache.acquires
        await cache.reader.load(BASE, cold=True)
    else:
        assert cache.acquires == [BASE]
        await installed(cache, BASE)


@pytest.mark.parametrize('seed', [829, 12371])
@toffee_test.testcase
async def test_random_store_bytes(cache, seed):
    rng = random.Random(seed)
    addresses = [BASE + 64 * i for i in range(4)]
    for addr in addresses:
        await cache.reader.load(addr, cold=True)
    for _ in range(40):
        addr = rng.choice(addresses)
        mask = rng.getrandbits(64) or 1
        await cache.writer.store(addr, rng.randbytes(64), mask)
        await cache.reader.load(addr + 16 * rng.randrange(4))
    for addr in addresses:
        await read_line(cache, addr)


@pytest.mark.parametrize('offset', [0, 16, 64])
@toffee_test.testcase
async def test_mshr_store_forward(cache, offset):
    ch = channel(cache, BASE)
    ch.grant_delay = 50
    data = bytes(range(64))
    mask = 0xa55a
    p = cache.writer.bundle
    p.req_bits_addr.value = p.req_bits_vaddr.value = BASE
    p.req_bits_cmd.value = 1
    p.req_bits_mask.value = mask
    p.req_bits_data.value = int.from_bytes(data, 'little')
    await cache.request(p)
    await cache.until(lambda:p.main_pipe_hit_resp_valid.value, 'store accepted by MSHR')
    assert p.main_pipe_hit_resp_bits_miss.value
    cache.model.write(BASE, data, mask)
    q = bind(cache.dut, 'io_lsu_forward_mshrStData_0_')
    r = bind(cache.dut, 'io_lsu_forward_mshr_0_')
    q.s0Req_bits_vaddr.value = BASE + offset
    q.s0Req_valid.value = 1
    await cache.tick()
    q.s0Req_valid.value = 0
    q.s1Req_paddr.value = BASE + offset
    await cache.tick()
    cache.dut.RefreshComb()
    assert r.s2Resp_valid.value == (offset < 64)
    actual_mask = sum(getattr(r, f's2Resp_bits_forwardMask_{i}').value << i for i in range(16))
    assert actual_mask == (mask if offset == 0 else 0)
    for i in range(16):
        if actual_mask >> i & 1:
            assert getattr(r, f's2Resp_bits_forwardData_{i}').value == data[offset + i]
    await installed(cache, BASE)
    await read_line(cache, BASE)


@pytest.mark.parametrize('operation', ['store', 'atomic'])
@pytest.mark.parametrize('same_line', [True, False])
@toffee_test.testcase
async def test_concurrent_read_write(cache, operation, same_line):
    addr = BASE if same_line else BASE + 64
    await cache.reader.load(BASE, cold=True)
    if not same_line:
        await cache.reader.load(addr, cold=True)
    old = cache.model.expected(BASE)
    data = (int.from_bytes(old[:8], 'little') + 1).to_bytes(8, 'little')
    # The issuer and the load are both accepted at this edge.
    p = cache.writer.bundle if operation == 'store' else cache.amo
    p.req_bits_cmd.value = 1 if operation == 'store' else 8
    p.req_bits_addr.value = p.req_bits_vaddr.value = BASE
    if operation == 'store':
        p.req_bits_mask.value = 0xff
        p.req_bits_data.value = int.from_bytes(data, 'little')
    else:
        p.req_bits_source.value = 2
        p.req_bits_amo_mask.value = 0xff
        p.req_bits_amo_data.value = 1
    ld = cache.loads[1]
    prepare_load(ld, addr)
    start = len(cache.responses[1])
    ld.req_valid.value = p.req_valid.value = 1
    cache.dut.RefreshComb()
    assert ld.req_ready.value and p.req_ready.value
    await cache.tick()
    ld.req_valid.value = p.req_valid.value = 0
    ld.s1_paddr_dup_lsu.value = ld.s1_paddr_dup_dcache.value = addr
    if operation == 'store':
        await cache.until(lambda:p.main_pipe_hit_resp_valid.value, 'concurrent store')
    else:
        await cache.until(lambda:p.resp_valid.value, 'concurrent AMO')
        assert not (p.resp_bits_error.value or p.resp_bits_replay.value)
        assert p.resp_bits_data.value % 2**64 == int.from_bytes(old[:8], 'little')
    await clocks(cache, 3)
    (miss, replay, actual), = cache.responses[1][start:]
    before = cache.model.expected(addr)[:16]
    cache.model.lines[BASE] = data + old[8:]
    if not replay:
        assert not miss and actual.to_bytes(16, 'little') in (before, cache.model.expected(addr)[:16])
    await read_line(cache, BASE)
    if not same_line:
        await read_line(cache, addr)


@pytest.mark.parametrize('size', [1, 2, 4, 8])
@pytest.mark.parametrize('edge', ['head', 'tail'])
@pytest.mark.parametrize('cold', [True, False])
@toffee_test.testcase
async def test_store_size_offset(cache, size, edge, cold):
    if not cold:
        await cache.reader.load(BASE, cold=True)
    offset = 0 if edge == 'head' else 64 - size
    mask = ((1 << size) - 1) << offset
    data = bytes(b ^ 0xff for b in cache.model.expected(BASE))
    before = len(cache.acquires)
    await cache.writer.store(BASE, data, mask)
    assert len(cache.acquires) - before == int(cold)
    await read_line(cache, BASE)
    await checked(cache, 'store_width_boundary', f'{size}_{edge}_{"miss" if cold else "hit"}')


@toffee_test.testcase
async def test_lsu_fast_wakeup(cache):
    # These addresses select different rows in the same SRAM division and bank.
    addresses = [BASE + i * 256 for i in range(3)]
    for addr in addresses:
        await cache.reader.load(addr, cold=True)
    for lanes in (1, 3):
        for index in range(lanes):
            port = cache.loads[index]
            prepare_load(port, addresses[index], mask=0xff)
            port.req_bits_lqIdx_value.value = index
            port.req_valid.value = 1
        cache.dut.RefreshComb()
        assert all(p.req_ready.value for p in cache.loads[:lanes])
        await cache.tick()
        for index in range(lanes):
            port = cache.loads[index]
            port.req_valid.value = 0
            port.s1_paddr_dup_lsu.value = port.s1_paddr_dup_dcache.value = addresses[index]
        cache.dut.RefreshComb()
        disabled = [p.s1_disable_fast_wakeup.value for p in cache.loads[:lanes]]
        if lanes == 1:
            assert disabled == [0]
        else:
            assert any(disabled[1:])
        await cache.tick()
        cache.dut.RefreshComb()
        for i, p in enumerate(cache.loads[:lanes]):
            assert p.resp_valid.value
            if p.s2_rr_bank_conflict.value:
                assert disabled[i] and p.resp_bits_replay.value
            elif not p.resp_bits_replay.value:
                assert p.resp_bits_data.value % 2**64 == int.from_bytes(cache.model.expected(addresses[i])[:8], 'little')
        await clocks(cache, 4)
    for addr in addresses:
        await cache.reader.load(addr)


@pytest.mark.parametrize('seed', [17, 1069])
@toffee_test.testcase
async def test_mixed_transactions(cache, seed):
    rng = random.Random(seed)
    resident = set()
    lines = [BASE + 64 * i for i in range(6)]
    for _ in range(32):
        addr = rng.choice(lines)
        ch = channel(cache, addr)
        ch.grant_delay = rng.randint(2, 6)
        ch.beat_gap = rng.randrange(4)
        op = rng.choice(('read', 'write', 'atomic', 'invalidate'))
        if op == 'invalidate':
            await send_probe(cache, addr, 2)
            resident.discard(addr)
        elif op == 'read':
            await cache.reader.load(addr + 16 * rng.randrange(4), cold=addr not in resident)
            resident.add(addr)
        elif op == 'write':
            await cache.writer.store(addr, rng.randbytes(64), rng.getrandbits(64) or 1)
            resident.add(addr)
        else:
            prior = cache.model.expected(addr)
            rhs = rng.getrandbits(64)
            old = await atomic(cache, addr, 9, 8, rhs)
            assert old == int.from_bytes(prior[:8], 'little')
            cache.model.lines[addr] = (old ^ rhs).to_bytes(8, 'little') + prior[8:]
            resident.add(addr)
    for addr in lines:
        await cache.reader.load(addr, cold=addr not in resident)
        await read_line(cache, addr)
