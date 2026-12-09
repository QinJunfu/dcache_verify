import pytest
import toffee_test
from transactions import BASE, channel, checked, clocks, installed, issue, read_line, send_probe


@pytest.mark.parametrize('state', ['invalid', 'shared', 'exclusive', 'dirty'])
@pytest.mark.parametrize('cap', [1, 2], ids=['toB', 'toN'])
@toffee_test.testcase
async def test_probe_transition(cache, state, cap):
    ch = channel(cache, BASE)
    ch.shared_reads = state == 'shared'
    if state != 'invalid':
        await cache.reader.load(BASE, cold=True)
    if state == 'dirty':
        await cache.writer.store(BASE, bytes(range(64)), (1 << 64) - 1)
    target = cap if state != 'invalid' else 2
    param = {'invalid': 5, 'shared': {1: 4, 2: 2}[cap],
             'exclusive': cap - 1, 'dirty': cap - 1}[state]
    assert await send_probe(cache, BASE, cap) == (BASE, 5 if state == 'dirty' else 4, param)
    await clocks(cache, 6)
    await cache.reader.load(BASE, cold=target == 2)
    await checked(cache, 'probe_state_cap', f'{state}_{cap}')


@pytest.mark.parametrize('lane', ['a', 'c', 'e'])
@pytest.mark.parametrize('addr', [BASE, BASE + 64])
@toffee_test.testcase
async def test_tl_backpressure(cache, lane, addr):
    ch = channel(cache, addr)
    b = ch.bus
    if lane == 'c':
        await cache.reader.load(addr, cold=True)
        await cache.writer.store(addr, bytes(range(64)), (1 << 64) - 1)
    ready = getattr(b, lane + '_ready')
    ready.value = 0
    if lane == 'c':
        await send_probe(cache, addr, 2, wait=False)
    else:
        await issue(cache, addr)
    await cache.until(lambda: getattr(b, lane + '_valid').value, 'stalled TL payload')
    await clocks(cache, 5)
    ready.value = 1
    if lane == 'c':
        await cache.until(lambda: bool(ch.probe_acks), 'unstalled ProbeAckData')
        assert ch.probe_acks == [(addr, 5, 1)]
        await cache.reader.load(addr, cold=True)
    else:
        await installed(cache, addr)
        assert cache.acquires == [addr] and cache.beats == [addr, addr] and cache.acks == [addr]


@pytest.mark.parametrize('offset', [0, 64])
@toffee_test.testcase
async def test_dirty_release_channels(cache, offset):
    lines = [(BASE + i * 0x11000) + offset for i in range(5)]
    ch = channel(cache, lines[0])
    for addr in lines:
        await cache.reader.load(addr, cold=True)
        await cache.writer.store(addr, bytes([addr // 4096 % 256]) * 64, (1 << 64) - 1)
    await cache.until(lambda:bool(ch.c_log), 'same-set dirty release')
    addr, op, param = ch.c_log[0]
    assert addr in lines[:-1] and op == 7 and param == 1
    assert all(not c.c_log for c in cache.channels if c is not ch)
    await cache.reader.load(addr, cold=True)
    await read_line(cache, addr)
    await checked(cache, 'victim_data', f'dirty_ch{ch.index}')


@toffee_test.testcase
async def test_clean_plru(cache):
    lines = [BASE + i * 0x11000 for i in range(5)]
    ways = {}
    for addr in lines[:4]:
        await cache.reader.load(addr, cold=True)
        p = await issue(cache, addr)
        assert p.s2_hit.value and not p.resp_bits_replay.value
        ways[p.debug_s2_real_way_num.value - 1] = addr
        await cache.tick()
    assert set(ways) == set(range(4))
    # Touch both subtrees so the predicted victim is independent of reset state.
    older_child = [0, 0]
    for way in (1, 0, 3, 2):
        await cache.reader.load(ways[way])
        older_pair = 1 - (way // 2)
        older_child[way // 2] = 1 - way % 2
    victim = ways[2 * older_pair + older_child[older_pair]]
    await cache.reader.load(lines[4], cold=True)
    assert not cache.writebacks
    for addr in [*ways.values(), lines[4]]:
        if addr != victim:
            await cache.reader.load(addr)
    await cache.reader.load(victim, cold=True)
    await checked(cache, 'victim_data', 'clean_PLRU')


@toffee_test.testcase
async def test_probe_queue_pressure(cache):
    # Hold C closed until a B request is visibly blocked. Account for every
    # accepted address after reopening C, including the held B transaction.
    ch = channel(cache, BASE)
    ch.bus.c_ready.value = 0
    addresses = []
    for i in range(64):
        addr = BASE + 128 * i
        b = ch.bus
        b.b_valid.value = 1
        b.b_bits_opcode.value = 6
        b.b_bits_size.value = 6
        b.b_bits_param.value = 2
        b.b_bits_mask.value = (1 << 32) - 1
        b.b_bits_address.value = addr
        cache.dut.RefreshComb()
        addresses.append(addr)
        if not b.b_ready.value:
            await clocks(cache, 4)
            ch.bus.c_ready.value = 1
            await cache.until(lambda:b.b_ready.value, 'ProbeQueue resumed')
            await cache.tick()
            break
        await cache.tick()
    else:
        pytest.fail('no B backpressure in 64 probes')
    b.b_valid.value = 0
    await cache.until(lambda:len(ch.probe_acks) == len(addresses), 'all ProbeAcks')
    assert sorted(ch.probe_acks) == [(addr, 4, 5) for addr in addresses]


@pytest.mark.parametrize('competitor', ['refill', 'store', 'load'])
@toffee_test.testcase
async def test_probe_conflict(cache, competitor):
    ch = channel(cache, BASE)
    if competitor == 'refill':
        ch.grant_delay = 16
        await issue(cache, BASE)
        await cache.until(lambda:bool(cache.acquires), 'A before probe')
    else:
        await cache.reader.load(BASE, cold=True)
        if competitor == 'store':
            p = cache.writer.bundle
            p.req_bits_addr.value = p.req_bits_vaddr.value = BASE
            p.req_bits_cmd.value = 1
            p.req_bits_mask.value = 0xff
            p.req_bits_data.value = 0x1234
            await cache.request(p)
            cache.model.write(BASE, (0x1234).to_bytes(64, 'little'), 0xff)
        else:
            p = await issue(cache, BASE)
            assert p.s2_hit.value
    addr, op, param = await send_probe(cache, BASE, 2)
    assert addr == BASE
    if competitor == 'store':
        assert (op, param) == (5, 1)
    if competitor == 'refill' and param == 5:
        await installed(cache, BASE)
    else:
        await cache.reader.load(BASE, cold=True)
    await read_line(cache, BASE)


@pytest.mark.parametrize('same', [False, True])
@toffee_test.testcase
async def test_probe_during_release(cache, same):
    ch = channel(cache, BASE)
    lines = [BASE + 0x11000 * i for i in range(5)]
    for idx, addr in enumerate(lines[:4]):
        await cache.reader.load(addr, cold=True)
        await cache.writer.store(addr, bytes([idx + 1]) * 64, (1 << 64) - 1)
    ch.release_ack_delay = 40
    ch.bus.c_ready.value = 0
    await issue(cache, lines[4])
    await cache.until(lambda:ch.bus.c_valid.value, 'voluntary ReleaseData')
    victim = ch.bus.c_bits_address.value
    assert ch.bus.c_bits_opcode.value == 7 and victim in lines[:4]
    probe = victim if same else BASE + 128
    await send_probe(cache, probe, 2, wait=False)
    await clocks(cache, 3)
    ch.bus.c_ready.value = 1
    await cache.until(lambda:bool(ch.probe_acks), 'overlapping probe response')
    assert ch.probe_acks[0][0] == probe
    await cache.until(lambda:victim in cache.writebacks, 'dirty release completion')
    await clocks(cache, 48)
    await cache.reader.load(victim, cold=True)
    await read_line(cache, victim)


@toffee_test.testcase
async def test_stall_each_probe_data_beat(cache):
    await cache.reader.load(BASE, cold=True)
    await cache.writer.store(BASE, bytes(range(64)), (1 << 64) - 1)
    ch = channel(cache, BASE)
    ch.bus.c_ready.value = 0
    await send_probe(cache, BASE, 2, wait=False)
    await cache.until(lambda:ch.bus.c_valid.value, 'first ProbeAckData beat')
    await clocks(cache, 4)
    ch.bus.c_ready.value = 1
    await cache.tick()
    assert ch.release
    ch.bus.c_ready.value = 0
    await cache.until(lambda:ch.bus.c_valid.value, 'second ProbeAckData beat')
    await clocks(cache, 4)
    ch.bus.c_ready.value = 1
    await cache.tick()
    assert not ch.release and ch.probe_acks == [(BASE, 5, 1)]


@toffee_test.testcase
async def test_probe_keep_exclusive(cache):
    await cache.reader.load(BASE, cold=True)
    # toT can request a copy of clean data without changing ownership.
    assert await send_probe(cache, BASE, 0, data=True) == (BASE, 5, 3)
    await read_line(cache, BASE)
