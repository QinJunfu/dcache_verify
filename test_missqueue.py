import pytest
import toffee_test
from bench import bind
from transactions import BASE, atomic, channel, checked, clocks, evict_with_ack_pending, installed, issue, read_line


@pytest.mark.parametrize('stage', ['before_A', 'before_D', 'between_D'])
@toffee_test.testcase
async def test_secondary_miss(cache, stage):
    ch = channel(cache, BASE)
    ch.bus.a_ready.value = int(stage != 'before_A')
    ch.grant_delay = 20
    ch.beat_gap = 24
    await issue(cache, BASE)
    if stage == 'before_D':
        await cache.until(lambda: bool(cache.acquires), 'Acquire fired')
    elif stage == 'between_D':
        await cache.until(lambda: bool(cache.beats), 'first beat')
    else:
        await cache.until(lambda: ch.bus.a_valid.value, 'Acquire pending')
    p = await issue(cache, BASE + 16, lane=1)
    assert p.resp_valid.value and p.resp_bits_miss.value, cache.context()
    ch.bus.a_ready.value = 1
    await installed(cache, BASE)
    await read_line(cache, BASE)
    assert cache.acquires == [BASE] and cache.beats == [BASE, BASE]


@pytest.mark.parametrize('base', [BASE, BASE + 64])
@pytest.mark.parametrize('count', [2, 16])
@toffee_test.testcase
async def test_outstanding_misses(cache, count, base):
    # Hold every grant until all requests have fired. Reverse whole transactions,
    # keeping the two beats of each source contiguous.
    ch = channel(cache, base)
    ch.grant_delay = 190
    addresses = [base + i * 128 for i in range(count)]
    for addr in addresses:
        await issue(cache, addr)
        await cache.tick()
    await cache.until(lambda: len(ch.a_log) == count, 'distinct allocations')
    assert len({src for _, _, _, src in ch.a_log}) == count
    if count == 16:
        extra = addresses[-1] + 128
        p = await issue(cache, extra)
        assert cache.dut.io_mshrFull.value or p.s2_mq_nack.value
        assert p.resp_bits_replay.value
    pending = list(ch.pending)
    assert len(pending) == 2 * count and not cache.beats
    ch.pending.clear()
    for index in reversed(range(count)):
        for _, op, src, sink, data in pending[2 * index:2 * index + 2]:
            ch.enqueue(op, src, sink, data)
    await cache.until(lambda: len(cache.acks) == count, 'out-of-order refills')
    assert cache.beats == [addr for addr in reversed(addresses) for _ in range(2)]
    await clocks(cache, 12)
    for addr in addresses:
        await cache.reader.load(addr)
    if count == 16:
        await cache.reader.load(extra, cold=True)
        assert ch.a_log[-1][3] in {r[3] for r in ch.a_log[:-1]}


@pytest.mark.parametrize('base', [BASE, BASE + 64])
@pytest.mark.parametrize('capability', ['upgrade', 'full_line', 'partial_line'])
@toffee_test.testcase
async def test_store_permission(cache, capability, base):
    c = channel(cache, base)
    c.shared_reads = True
    if capability == 'upgrade':
        await cache.reader.load(base, cold=True)
        assert c.a_log[-1][1:3] == (6, 0)
    mask = (1 << 64) - 1 if capability == 'full_line' else 0xff00
    await cache.writer.store(base, bytes(range(64)), mask)
    _, op, grow, _ = c.a_log[-1]
    assert grow == (2 if capability == 'upgrade' else 1)
    assert op == (7 if capability == 'full_line' else 6)
    await read_line(cache, base)


@pytest.mark.parametrize('base', [BASE, BASE + 64])
@pytest.mark.parametrize('error', ['denied', 'corrupt'])
@toffee_test.testcase
async def test_refill_bus_error(cache, error, base):
    ch = channel(cache, base)
    ch.errors[base] = (int(error == 'denied'), 1)
    await issue(cache, base)
    await cache.until(lambda:cache.beats.count(base) == 2, 'both error beats')
    await clocks(cache, 14)
    p = await issue(cache, base)
    await cache.tick()
    cache.dut.RefreshComb()
    assert p.resp_bits_tl_error_delayed_tl_denied.value == (error == 'denied')
    assert p.resp_bits_tl_error_delayed_tl_corrupt.value or error == 'denied'
    await cache.reader.load(base + 64, cold=True)
    await read_line(cache, base + 64)


@pytest.mark.parametrize('during', ['idle', 'waiting_for_grant'])
@toffee_test.testcase
async def test_reset_invalidates(cache, during):
    await cache.reader.load(BASE, cold=True)
    if during == 'waiting_for_grant':
        ch = channel(cache, BASE + 64)
        ch.grant_delay = 100
        await issue(cache, BASE + 64)
        await cache.until(lambda:len(cache.acquires) == 2, 'outstanding before system reset')
    # Reset both endpoints of the simulated link on the same edge.
    for ch in cache.channels:
        ch.pending.clear()
        ch.grants.clear()
        ch.permissions.clear()
        ch.acknowledged.clear()
        ch.stalled.clear()
    cache.dut.reset.value = 1
    await clocks(cache, 5)
    cache.dut.reset.value = 0
    await clocks(cache, 300)
    await cache.reader.load(BASE, cold=True)
    await cache.reader.load(BASE + 64, cold=True)
    assert cache.acks.count(BASE) == 2 and cache.acks.count(BASE + 64) == 1
    await checked(cache, 'reset_invalidation', during)


@pytest.mark.parametrize('other', ['load', 'store', 'amo'])
@pytest.mark.parametrize('phase', ['before_A', 'before_D', 'between_D'])
@toffee_test.testcase
async def test_refill_competitor(cache, other, phase):
    # One accepted load miss, then a second kind of operation on that block.
    ch = channel(cache, BASE)
    ch.grant_delay = 22
    ch.beat_gap = 24
    ch.bus.a_ready.value = int(phase != 'before_A')
    await issue(cache, BASE)
    if phase == 'before_A':
        await cache.until(lambda:ch.bus.a_valid.value, 'A offered')
    elif phase == 'before_D':
        await cache.until(lambda:bool(cache.acquires), 'A fired')
    else:
        await cache.until(lambda:bool(cache.beats), 'first D beat')
    if other == 'load':
        await issue(cache, BASE + 16, lane=1)
        ch.bus.a_ready.value = 1
    elif other == 'store':
        p = cache.writer.bundle
        p.req_bits_addr.value = p.req_bits_vaddr.value = BASE
        p.req_bits_cmd.value = 1
        p.req_bits_mask.value = 0xff
        p.req_bits_data.value = 123
        await cache.request(p)
        ch.bus.a_ready.value = 1
        await cache.until(lambda:p.main_pipe_hit_resp_valid.value or p.replay_resp_valid.value, 'store merge or replay')
        if p.replay_resp_valid.value:
            await cache.tick()
            await cache.writer.store(BASE, (123).to_bytes(64, 'little'), 0xff)
        else:
            cache.model.write(BASE, (123).to_bytes(64, 'little'), 0xff)
    else:
        # Present atomic request while the acquire is stalled and unstall the
        # manager as soon as S0 is accepted, with no second clock driver.
        prior = cache.model.expected(BASE)
        p = cache.amo
        p.req_bits_cmd.value = 8
        p.req_bits_source.value = 2
        p.req_bits_addr.value = p.req_bits_vaddr.value = BASE
        p.req_bits_amo_mask.value = 0xff
        p.req_bits_amo_data.value = 1
        await cache.request(p)
        ch.bus.a_ready.value = 1
        await cache.until(lambda:p.resp_valid.value, 'secondary AMO')
        if p.resp_bits_replay.value:
            await cache.tick()
            old = await atomic(cache, BASE, 8, 8, 1)
        else:
            assert not p.resp_bits_error.value
            old = p.resp_bits_data.value % 2**64
            await cache.tick()
        assert old == int.from_bytes(prior[:8], 'little')
        cache.model.lines[BASE] = ((old + 1) % 2**64).to_bytes(8, 'little') + prior[8:]
    await installed(cache, BASE)
    await read_line(cache, BASE)
    assert cache.acquires == [BASE]
    await checked(cache, 'secondary_stage', f'{other}_{phase}')


@toffee_test.testcase
async def test_full_resource_priority(cache):
    ch = channel(cache, BASE)
    ch.grant_delay = 215
    lines = [BASE + 128 * i for i in range(16)]
    for addr in lines:
        await issue(cache, addr)
        await cache.tick()
    await cache.until(lambda:cache.dut.io_mshrFull.value, 'full MSHR')
    # The lower-priority prefetch must not claim a busy entry or generate A.
    pf = cache.prefetch
    pf.bits_paddr.value = pf.bits_vaddr.value = BASE + 0x880
    pf.bits_confidence.value = 1
    pf.bits_pf_source_value.value = 1
    pf.valid.value = 1
    await cache.until(lambda:pf.ready.value, 'prefetch accepted by MainPipe')
    await cache.tick()
    pf.valid.value = 0
    cache.dut.spec_candidate_0_ready.value = 1
    fresh = BASE + 0x900
    p = await issue(cache, fresh, mask=0xff)
    assert p.resp_bits_replay.value and not cache.spec_events
    cache.dut.spec_candidate_0_ready.value = 0
    await clocks(cache, 6)
    assert sorted(cache.acquires) == sorted(lines)
    # Retain all other grants while exactly one entry becomes reusable.
    pending = list(ch.pending)
    ch.pending.clear()
    for _, op, src, sink, data in pending[:2]:
        ch.enqueue(op, src, sink, data)
    await installed(cache, lines[0])
    ch.grant_delay = 2
    await cache.reader.load(fresh, cold=True)
    assert ch.a_log[-1][3] == ch.a_log[0][3]
    for _, op, src, sink, data in pending[2:]:
        ch.enqueue(op, src, sink, data)
    await cache.until(lambda:len(cache.beats) == 34, 'all grants')
    await clocks(cache, 15)
    for addr in lines:
        await cache.reader.load(addr)


@toffee_test.testcase
async def test_grant_release_ack_interleaving(cache):
    victim = await evict_with_ack_pending(cache)
    c = channel(cache, victim)
    assert any(op == 6 for _, op, *_ in c.pending)
    # Schedule another request on the same physical D link while ReleaseAck waits.
    addr = BASE + 0x600
    c.beat_gap = 90
    await issue(cache, addr)
    await cache.until(lambda:addr in cache.acquires, 'new grant while release pending')
    # Interleave complete D messages only; a ReleaseAck may not split two
    # GrantData beats. Finish the grant first and acknowledge the older release next.
    queue = list(c.pending)
    assert queue[0][1] == 6 and queue[-1][1] == 5
    c.pending.clear()
    for _, op, src, sink, data in queue[1:] + queue[:1]:
        c.enqueue(op, src, sink, data)
    await installed(cache, addr)
    await cache.reader.load(victim, cold=True)
    await read_line(cache, victim)


@pytest.mark.parametrize('replacement', [False, True])
@toffee_test.testcase
async def test_refill_with_eviction(cache, replacement):
    # Keep one same-set tag in flight while another is installed. With four
    # live ways the latter forces replacement; verify both new tags after D/E.
    if replacement:
        for i in range(4):
            await cache.reader.load(BASE + i * 0x11000, cold=True)
    lines = [BASE + 0x44000, BASE + 0x55000]
    c = channel(cache, lines[0])
    c.grant_delay = 35
    for addr in lines:
        await issue(cache, addr, mask=0xff)
        await cache.tick()
    for addr in lines:
        await installed(cache, addr)
        assert cache.acquires.count(addr) == 1
    for addr in lines:
        await read_line(cache, addr)


@toffee_test.testcase
async def test_mshr_data_forward(cache):
    c = channel(cache, BASE)
    c.beat_gap = 24
    p = await issue(cache, BASE, mask=0xff)
    entry = p.resp_bits_mshr_id.value
    await cache.until(lambda:len(cache.beats) == 1, 'first half available')
    q = bind(cache.dut, 'io_lsu_forward_mshr_0_')
    for offset in (0, 32):
        q.s0Req_bits_mshrId.value = entry
        q.s0Req_bits_vaddr.value = BASE + offset
        q.s0Req_valid.value = 1
        await cache.tick()
        q.s0Req_valid.value = 0
        q.s1Req_paddr.value = BASE + offset
        await cache.tick()
        cache.dut.RefreshComb()
        assert q.s2Resp_valid.value == (offset == 0)
        if offset == 0:
            mask = sum(getattr(q, f's2Resp_bits_forwardMask_{i}').value << i for i in range(16))
            assert mask == 0xffff
            data = bytes(getattr(q, f's2Resp_bits_forwardData_{i}').value for i in range(16))
            cache.compare(BASE, data, cache.model.expected(BASE)[:16])
    await installed(cache, BASE)
