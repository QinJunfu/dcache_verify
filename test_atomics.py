import pytest
import toffee_test
from dcache_coverage import ATOMIC_NAMES, CAS_WIDTH
from transactions import BASE, atomic, checked, clocks, evict_with_ack_pending, read_line, send_probe


@pytest.mark.parametrize('cmd,width', [(c, w) for c in ATOMIC_NAMES if c not in (6, 7) and c not in CAS_WIDTH
                                       for w in (4, 8)], ids=lambda x: str(x))
@pytest.mark.parametrize('cold', [False, True], ids=['hit', 'miss'])
@toffee_test.testcase
async def test_atomic_alu(cache, cmd, width, cold):
    if not cold:
        await cache.reader.load(BASE, cold=True)
    prior = cache.model.expected(BASE)
    limit = 1 << (8 * width)
    old = int.from_bytes(prior[:width], 'little')
    # Opposite sign from old, different low bits, to separate signed and unsigned ops.
    rhs = (old ^ (limit // 2)) ^ 0x35
    signed = lambda x: x - limit if x >= limit // 2 else x
    expected = {4: rhs, 8: old + rhs, 9: old ^ rhs, 10: old | rhs, 11: old & rhs,
                12: min(old, rhs, key=signed), 13: max(old, rhs, key=signed),
                14: min(old, rhs), 15: max(old, rhs)}[cmd] % limit
    before = len(cache.acquires)
    assert await atomic(cache, BASE, cmd, width, rhs) == old
    assert len(cache.acquires) - before == int(cold)
    cache.model.lines[BASE] = expected.to_bytes(width, 'little') + prior[width:]
    await read_line(cache, BASE)


@pytest.mark.parametrize('cmd,width', CAS_WIDTH.items())
@pytest.mark.parametrize('equal', [True, False])
@pytest.mark.parametrize('cold', [False, True])
@toffee_test.testcase
async def test_cas(cache, cmd, width, equal, cold):
    if not cold:
        await cache.reader.load(BASE, cold=True)
    prior = cache.model.expected(BASE)
    old = int.from_bytes(prior[:width], 'little')
    ones = (1 << (8 * width)) - 1
    compare = old if equal else old ^ (1 << (8 * width - 1))
    before = len(cache.acquires)
    assert await atomic(cache, BASE, cmd, width, ones, compare) == old
    assert len(cache.acquires) - before == int(cold)
    if equal:
        cache.model.lines[BASE] = ones.to_bytes(width, 'little') + prior[width:]
    await read_line(cache, BASE)
    await checked(cache, 'CAS_result', f'{ATOMIC_NAMES[cmd]}_{"equal" if equal else "unequal"}')


@pytest.mark.parametrize('width', [4, 8])
@pytest.mark.parametrize('scenario', ['success', 'no_lr', 'other_line', 'probe'])
@toffee_test.testcase
async def test_lr_sc(cache, width, scenario):
    addr = BASE + 64 if scenario == 'other_line' else BASE
    await cache.reader.load(addr, cold=True)
    if scenario != 'no_lr':
        old = int.from_bytes(cache.model.expected(BASE)[:width], 'little')
        assert await atomic(cache, BASE, 6, width, 0) == old
    if scenario == 'probe':
        assert (await send_probe(cache, BASE, 2))[0] == BASE
    result = await atomic(cache, addr, 7, width, 37)
    assert result == int(scenario != 'success')
    prior = cache.model.expected(addr)
    if result == 0:
        cache.model.lines[addr] = (37).to_bytes(width, 'little') + prior[width:]
    if scenario == 'probe':
        await cache.reader.load(addr, cold=True)
    await read_line(cache, addr)


@toffee_test.testcase
async def test_atomics_replay(cache):
    victim = await evict_with_ack_pending(cache)
    prior = cache.model.expected(victim)
    p = cache.amo
    p.req_bits_cmd.value = 8
    p.req_bits_source.value = 2
    p.req_bits_addr.value = p.req_bits_vaddr.value = victim
    p.req_bits_amo_data.value = 1
    p.req_bits_amo_mask.value = 255
    await cache.request(p)
    await cache.until(lambda:p.resp_valid.value, 'AMO replay while ReleaseAck pending')
    assert p.resp_bits_replay.value and p.resp_bits_miss.value
    await clocks(cache, 55)
    old = await atomic(cache, victim, 8, 8, 1)
    assert old == int.from_bytes(prior[:8], 'little')
    cache.model.lines[victim] = ((old + 1) % 2**64).to_bytes(8, 'little') + prior[8:]
    await read_line(cache, victim)


@pytest.mark.parametrize('same', [True, False])
@toffee_test.testcase
async def test_atomic_store_serialization(cache, same):
    store_addr = BASE if same else BASE + 64
    await cache.reader.load(BASE, cold=True)
    if not same:
        await cache.reader.load(store_addr, cold=True)
    old_line = cache.model.expected(BASE)
    old = int.from_bytes(old_line[:8], 'little')
    writer = cache.writer.bundle
    amo = cache.amo
    writer.req_bits_cmd.value = 1
    writer.req_bits_addr.value = writer.req_bits_vaddr.value = store_addr
    writer.req_bits_mask.value = 0xff
    writer.req_bits_data.value = 0x12345
    amo.req_bits_cmd.value = 8
    amo.req_bits_source.value = 2
    amo.req_bits_addr.value = amo.req_bits_vaddr.value = BASE
    amo.req_bits_amo_mask.value = 0xff
    amo.req_bits_amo_data.value = 1
    writer.req_valid.value = amo.req_valid.value = 1
    completed = 0
    returned = []
    for _ in range(60):
        cache.dut.RefreshComb()
        accepted = [p for p in (writer, amo) if p.req_valid.value and p.req_ready.value]
        if writer.main_pipe_hit_resp_valid.value:
            completed += 1
            assert not writer.main_pipe_hit_resp_bits_replay.value
        if amo.resp_valid.value:
            assert not amo.resp_bits_replay.value and not amo.resp_bits_error.value
            returned.append(amo.resp_bits_data.value % 2**64)
        await cache.tick()
        for p in accepted:
            p.req_valid.value = 0
        if completed and returned:
            break
    assert completed == len(returned) == 1
    assert returned[0] in ((old, 0x12345) if same else (old,))
    cache.model.lines[BASE] = (returned[0] + 1).to_bytes(8, 'little') + old_line[8:]
    if not same or returned[0] == old:
        cache.model.write(store_addr, (0x12345).to_bytes(64, 'little'), 0xff)
    for addr in {BASE, store_addr}:
        await read_line(cache, addr)


@pytest.mark.parametrize('size', [4, 8])
@toffee_test.testcase
async def test_lr_sc_expiry(cache, size):
    prior = cache.model.expected(BASE)
    assert await atomic(cache, BASE, 6, size, 0) == int.from_bytes(prior[:size], 'little')
    assert cache.dut.io_lsu_atomics_block_lr.value
    await clocks(cache, 70)
    assert not cache.dut.io_lsu_atomics_block_lr.value
    assert await atomic(cache, BASE, 7, size, 0) == 1
    await read_line(cache, BASE)
