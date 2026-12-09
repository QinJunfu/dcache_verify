import pytest
import toffee_test
from transactions import BASE, channel, checked, clocks, ctrl_access, installed, issue, prepare_load, read_line


@pytest.mark.parametrize('source', ['hardware', 'software'])
@pytest.mark.parametrize('write', [False, True])
@pytest.mark.parametrize('phase', ['hit', 'miss', 'before_A', 'inflight'])
@toffee_test.testcase
async def test_prefetch_and_demand(cache, source, write, phase):
    ch = channel(cache, BASE)
    if phase == 'hit':
        await cache.reader.load(BASE, cold=True)
    before = len(cache.acquires)
    ch.bus.a_ready.value = int(phase != 'before_A')
    ch.grant_delay = 24
    if source == 'hardware':
        pf = cache.prefetch
        pf.bits_vaddr.value = pf.bits_paddr.value = BASE
        pf.bits_confidence.value = 1
        pf.bits_is_store.value = int(write)
        pf.bits_pf_source_value.value = 1
        pf.valid.value = 1
        await cache.until(lambda:pf.ready.value, 'prefetch ready')
        await cache.tick()
        pf.valid.value = 0
    else:
        await issue(cache, BASE, cmd=3 if write else 2)
    if phase == 'hit':
        await clocks(cache, 15)
    else:
        if phase == 'before_A':
            await cache.until(lambda:ch.bus.a_valid.value, 'prefetch held on A')
        else:
            await cache.until(lambda:len(cache.acquires) > before, 'prefetch Acquire')
        if phase in ('before_A', 'inflight'):
            await issue(cache, BASE, lane=1)
        ch.bus.a_ready.value = 1
        await installed(cache, BASE)
    assert len(cache.acquires) - before == int(phase != 'hit')
    if phase != 'hit':
        # A software prefetch travels on LoadPipe; a late demand may promote it.
        assert ch.sources[-1] in (2, 6)
        if source == 'hardware' and phase != 'before_A':
            assert ch.sources[-1] == 6
    await read_line(cache, BASE)
    await checked(cache, 'prefetch_then_read', f'{source}_{phase}')


@pytest.mark.parametrize('kill', [False, True])
@toffee_test.testcase
async def test_spec_reservation(cache, kill):
    cache.dut.spec_candidate_0_ready.value = 1
    p = await issue(cache, BASE, mask=0xff, kill=2 if kill else 0)
    await cache.tick()
    p.s2_kill.value = 0
    assert len(cache.spec_events) == 2
    (_, lane, slot), resolution = cache.spec_events
    assert resolution == ('cancel' if kill else 'commit', lane, slot)
    if kill:
        assert not cache.acquires
        cache.dut.spec_candidate_0_ready.value = 0
        await cache.reader.load(BASE, cold=True)
    else:
        await installed(cache, BASE)
        assert cache.acquires == [BASE]
        assert not channel(cache, BASE).a_log


@toffee_test.testcase
async def test_controller_registers(cache):
    # delay, tag mask and all bank mask registers have RW access.
    assert await ctrl_access(cache, 0) == 0
    # Only the low 40 tag mask bits and the 32 packed 16-bit data masks exist.
    await ctrl_access(cache, 16, (1 << 64) - 1)
    assert await ctrl_access(cache, 16) == (1 << 40) - 1
    await ctrl_access(cache, 16, 0)
    for index, off in enumerate(range(8, 24 + 32 * 2, 8)):
        assert await ctrl_access(cache, off) == 0
        await ctrl_access(cache, off, index + 1)
        assert await ctrl_access(cache, off) == index + 1


@pytest.mark.parametrize('component', ['tag', 'data'])
@pytest.mark.parametrize('mask', [1, 3])
@pytest.mark.parametrize('delay', [0, 8])
@toffee_test.testcase
async def test_ecc_injection(cache, component, mask, delay):
    for line in (BASE, BASE + 64):
        await cache.reader.load(line, cold=True)
        await read_line(cache, line)
    assert not cache.errors
    await ctrl_access(cache, 16 if component == 'tag' else 24, mask)
    await ctrl_access(cache, 8, delay)
    await ctrl_access(cache, 0, 1 | (int(bool(delay)) << 2) | (int(component == 'data') << 3) | 16)
    await clocks(cache, delay + 2)
    await issue(cache, BASE)
    await clocks(cache, 8)
    assert any((tag if component == 'tag' else data) and addr // 64 == BASE // 64
               for addr, tag, data, _ in cache.errors), (cache.errors, cache.context())
    assert await ctrl_access(cache, 0) & 1 == 0
    before = len(cache.errors)
    await read_line(cache, BASE + 64)
    assert len(cache.errors) == before
    await read_line(cache, BASE)
    await checked(cache, 'injected_error_report', f'{component}_{mask.bit_count()}bit')


@toffee_test.testcase
async def test_spec_existing_block(cache):
    ch = channel(cache, BASE)
    ch.grant_delay = 35
    await issue(cache, BASE, mask=0xff)
    await cache.until(lambda:bool(cache.acquires), 'primary in flight')
    cache.dut.spec_candidate_0_ready.value = 1
    await issue(cache, BASE + 8, mask=0xff00)
    await clocks(cache, 4)
    assert not cache.spec_events
    await installed(cache, BASE)
    assert cache.acquires == [BASE]


@pytest.mark.parametrize('capability', ['resident', 'cancelled', 'same_block', 'near_full'])
@toffee_test.testcase
async def test_spec_allocation_policy(cache, capability):
    addr = BASE
    if capability == 'resident':
        await cache.reader.load(BASE, cold=True)
        # Scalar hit trains MissTrack on the following edge.
        p = await issue(cache, BASE, mask=0xff)
        assert p.s2_hit.value
        await clocks(cache, 3)
    if capability == 'near_full':
        ch = channel(cache, BASE)
        ch.grant_delay = 180
        for i in range(15):
            await issue(cache, BASE + 128 * i)
            await cache.tick()
        await cache.until(lambda:len(ch.a_log) == 15, '15 occupied entries')
        addr = BASE + 128 * 15
    for i in (0, 1):
        getattr(cache.dut, f'spec_candidate_{i}_ready').value = 1
    addrs = [addr, addr if capability in ('same_block', 'resident') else addr + 64]
    if capability == 'cancelled':
        p = await issue(cache, addr, kill=2, mask=0xff)
        await cache.tick()
        p.s2_kill.value = 0
        assert cache.spec_events[-1][0] == 'cancel'
        cache.spec_events.clear()
    for lane, pa in enumerate(addrs):
        p = cache.loads[lane]
        prepare_load(p, pa, mask=0xff)
        p.req_valid.value = 1
    cache.dut.RefreshComb()
    assert all(p.req_ready.value for p in cache.loads[:2])
    await cache.tick()
    for p, pa in zip(cache.loads, addrs):
        p.req_valid.value = 0
        p.s1_paddr_dup_lsu.value = p.s1_paddr_dup_dcache.value = pa
    await clocks(cache, 4)
    events = cache.spec_events
    slots = [(lane, slot) for event, lane, slot in events if event == 'candidate']
    commits = [(lane, slot) for event, lane, slot in events if event == 'commit']
    assert len(slots) == {'near_full': 1, 'same_block': 1, 'resident': 0, 'cancelled': 2}[capability]
    assert len({slot for _, slot in slots}) == len(slots)
    assert sorted(commits) == sorted(slots)
    if capability == 'resident':
        assert cache.acquires == [BASE]
    else:
        for lane, _ in commits:
            await installed(cache, addrs[lane])
    assert not cache.reservations


@pytest.mark.parametrize('bank', [0, 9, 31])
@pytest.mark.parametrize('mask', [1, 3])
@toffee_test.testcase
async def test_ecc_bank_scope(cache, bank, mask):
    await cache.reader.load(BASE, cold=True)
    await cache.reader.load(BASE + 0x11000, cold=True)  # another way of the same set
    # The 32 data masks are packed as 16-bit fields at offset 24.
    reg = 24 + (bank // 4) * 8
    word = mask << (16 * (bank % 4))
    await ctrl_access(cache, reg, word)
    assert await ctrl_access(cache, reg) == word
    await ctrl_access(cache, 0, (1 << (4 + bank)) | 9)
    # An access to a different 16-byte slice must not consume or report the injection.
    offset = (bank * 2) // 16 * 16
    other = (offset + 16) % 64
    await cache.reader.load(BASE + other)
    assert not cache.errors
    await issue(cache, BASE + offset)
    await clocks(cache, 6)
    assert any(data and addr // 64 == BASE // 64 for addr, _, data, _ in cache.errors)
    assert await ctrl_access(cache, 0) & 1 == 0
    await read_line(cache, BASE)
    before = len(cache.errors)
    await read_line(cache, BASE + 0x11000)
    assert len(cache.errors) == before


@toffee_test.testcase
async def test_spec_stale_prediction(cache):
    # Evict the tracking entry without evicting its cache line. A predicted
    # miss can reserve in S1, but a real hit in S2 must cancel the slot.
    for i in range(17):
        await cache.reader.load(BASE + 64 * i, cold=True)
    cache.dut.spec_candidate_0_ready.value = 1
    before = len(cache.acquires)
    p = await issue(cache, BASE, mask=0xff)
    assert p.s2_hit.value and not p.resp_bits_miss.value
    await clocks(cache, 3)
    candidate, resolution = cache.spec_events
    assert candidate[0] == 'candidate' and resolution == ('cancel', *candidate[1:])
    assert len(cache.acquires) == before and not cache.reservations
