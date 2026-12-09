"""Block-level checks for facilities absent or internal in DCacheUT."""
from importlib import import_module

import pytest
from toffee.funcov import CovGroup
from toffee_test.reporter import set_func_coverage


class Unit:
    def __init__(self, dut, name, waveform_path):
        self.d = dut
        self.name = name
        chapter = {
            'LoadNackUT': '1. Basic load path',
            'LoadFormatUT': '1. Basic load path',
            'StorePipeOn': '2. Store and StoreBuffer',
            'StorePipeOff': '2. Store and StoreBuffer',
            'Sbuffer': '2. Store and StoreBuffer',
            'UncacheUT': '6. Uncache MMIO',
            'MissTrack': '7. Prefetch MissTrack and SpecMiss',
            'DCacheEccUT': '8. ECC and Cache Controller',
        }
        self.cover = CovGroup(chapter[name], disable_sample_when_point_hinted=False)
        dut.SetWaveform(str(waveform_path))
        dut.InitClock('clock')
        for pin in vars(dut).values():
            if hasattr(pin, 'mIOType') and pin.mIOType == pin.In:
                pin.SetWriteMode(pin.Imme)
                pin.value = 0
        self.cycle = 0
        self.put(reset=1)
        dut.Step(4)
        self.put(reset=0)

    def put(self, **pins):
        for key, value in pins.items():
            getattr(self.d, key).value = int(value)
        self.d.RefreshComb()

    def get(self, key):
        return getattr(self.d, key).value

    def tick(self, n=1):
        for _ in range(n):
            self.d.RefreshComb()
            self.cover.sample()
            self.d.Step(1)
            self.cycle += 1
        self.d.RefreshComb()

    def until(self, key):
        for _ in range(120):
            if self.get(key):
                return
            self.tick()
        pytest.fail(f'{self.name} cycle {self.cycle} waiting for {key}')


@pytest.fixture
def block(request, waveform_path):
    unit = request.param
    top = unit
    dut = getattr(import_module(unit), 'DUT' + top)()
    bench = Unit(dut, unit, waveform_path)
    try:
        yield bench
    finally:
        set_func_coverage(request, bench.cover)
        dut.Finish()


@pytest.mark.parametrize('block', ['StorePipeOff', 'StorePipeOn'], indirect=True)
@pytest.mark.parametrize('kind', ['hit', 'miss', 's1_kill', 's2_kill', 'prefetch', 'array_busy', 'miss_busy', 'pf_s2_kill', 'pf_miss_busy'])
def test_store_address_pipe(block, kind):
    b = block
    b.cover.add_watch_point(b, {
        'hit': lambda u: u.get('io_lsu_resp_valid') and not u.get('io_lsu_resp_bits_miss'),
        'miss': lambda u: u.get('io_lsu_resp_valid') and u.get('io_lsu_resp_bits_miss'),
        's1_cancel': lambda u: u.get('io_lsu_s1_kill'),
        's2_cancel': lambda u: u.get('io_miss_req_valid') and u.get('io_miss_req_bits_cancel'),
        'issue': lambda u: u.get('io_miss_req_valid') and u.get('io_miss_req_ready'),
        'tag_wait': lambda u: u.get('io_tag_read_valid') and not u.get('io_tag_read_ready'),
        'miss_wait': lambda u: u.get('io_miss_req_valid') and not u.get('io_miss_req_ready'),
    }, name=b.name + '_STA')
    addr = 0x80000800
    b.put(io_lsu_req_bits_cmd=3 if kind in ('prefetch', 'pf_s2_kill', 'pf_miss_busy') else 1, io_lsu_req_bits_vaddr=addr,
          io_lsu_req_bits_instrtype=3 if kind in ('prefetch', 'pf_s2_kill', 'pf_miss_busy') else 1, io_lsu_req_valid=1,
          io_lsu_resp_ready=1, io_meta_read_ready=1, io_tag_read_ready=kind != 'array_busy',
          io_miss_req_ready=kind not in ('miss_busy', 'pf_miss_busy'))
    if kind == 'array_busy':
        assert not b.get('io_lsu_req_ready')
        b.tick(4)
        assert not b.get('io_lsu_resp_valid')
        b.put(io_tag_read_ready=1)
    assert b.get('io_lsu_req_ready')
    b.tick()
    b.put(io_lsu_req_valid=0, io_lsu_s1_paddr=addr, io_lsu_s1_kill=kind == 's1_kill',
          io_tag_resp_0=addr >> 12, io_meta_resp_0_coh_state=3 if kind == 'hit' else 0)
    b.tick()
    b.put(io_lsu_s1_kill=0, io_lsu_s2_kill=kind in ('s2_kill', 'pf_s2_kill'))
    assert b.get('io_lsu_resp_valid') == (kind != 's1_kill')
    if kind != 's1_kill':
        assert b.get('io_lsu_resp_bits_miss') == (kind != 'hit')
    hint = kind not in ('hit', 's1_kill') and (b.name == 'StorePipeOn' or kind in ('prefetch', 'pf_s2_kill', 'pf_miss_busy'))
    assert b.get('io_miss_req_valid') == hint
    if hint:
        assert b.get('io_miss_req_bits_addr') == addr
        assert b.get('io_miss_req_bits_cancel') == (kind in ('s2_kill', 'pf_s2_kill'))
        if not b.get('io_miss_req_ready'):
            # verify.md asks for this stronger hold-until-fire contract.
            fields = [pin for name, pin in vars(b.d).items()
                      if name.startswith('io_miss_req_bits_') and hasattr(pin, 'mIOType')]
            expected = tuple(pin.value for pin in fields)
            for _ in range(3):
                b.tick()
                assert b.get('io_miss_req_valid'), 'StorePipe withdrew a stalled miss hint'
                assert tuple(pin.value for pin in fields) == expected
            b.put(io_miss_req_ready=1)
    b.tick()
    assert not b.get('io_lsu_resp_valid')


@pytest.mark.parametrize('block', ['MissTrack'], indirect=True)
@pytest.mark.parametrize('scenario', ['training', 'install', 'invalidate', 'pending', 'retire', 'wrong_pa',
                                    'same_set', 'collision', 'capacity', 'clear'])
def test_miss_track(block, scenario):
    b = block
    b.cover.add_watch_point(b, {
        'train': lambda u: u.get('io_loads_0_s2_valid') and u.get('io_loads_0_s2_bits_hit'),
        'allocate': lambda u: u.get('io_alloc_0_valid'),
        'install': lambda u: u.get('io_install_valid'),
        'invalidate': lambda u: u.get('io_invalidate_valid'),
        'resident_or_pending': lambda u: u.get('io_spec_0_valid') and not u.get('io_spec_0_candidate'),
        'unknown': lambda u: u.get('io_spec_0_candidate'),
        'ambiguous': lambda u: u.get('io_loads_0_s1_valid') and not u.get('io_clear') and not u.get('io_spec_0_valid'),
        'clear': lambda u: u.get('io_clear'),
    }, name='lookup_maintenance')

    def install(va, pa, way):
        b.put(io_install_valid=1, io_install_bits_vaddr=va, io_install_bits_paddr=pa, io_install_bits_way=way)
        b.tick()
        b.put(io_install_valid=0)

    def lookup(va, pa):
        b.put(io_loads_0_s0_valid=1, io_loads_0_s0_vaddr=va)
        b.tick()
        b.put(io_loads_0_s0_valid=0, io_loads_0_s1_valid=1, io_loads_0_s1_paddr=pa)
        result = b.get('io_spec_0_valid'), b.get('io_spec_0_candidate')
        b.tick()
        b.put(io_loads_0_s1_valid=0)
        return result

    addr = 0
    if scenario == 'training':
        b.put(io_loads_0_s2_valid=1, io_loads_0_s2_bits_vaddr=addr, io_loads_0_s2_bits_paddr=addr,
              io_loads_0_s2_bits_way=1, io_loads_0_s2_bits_hit=1)
        b.tick()
        b.put(io_loads_0_s2_valid=0)
    elif scenario in ('pending', 'retire'):
        b.put(io_alloc_0_valid=1, io_alloc_0_bits_vaddr=addr, io_alloc_0_bits_paddr=addr, io_alloc_0_bits_mshr_id=0)
        b.tick()
        b.put(io_alloc_0_valid=0, io_owners_0_valid=1, io_owners_0_bits_vaddr=addr, io_owners_0_bits_paddr=addr)
        assert lookup(addr, addr) == (1, 0)
        if scenario == 'retire':
            b.put(io_owners_0_valid=0)
            b.tick()
        else:
            install(addr, addr, 1)
            b.put(io_owners_0_valid=0)
            b.tick()
    else:
        install(addr, addr, 1)
    if scenario == 'invalidate':
        b.put(io_invalidate_valid=1, io_invalidate_bits_idx=0, io_invalidate_bits_way=1)
        b.tick()
        b.put(io_invalidate_valid=0)
    elif scenario == 'clear':
        b.put(io_clear=1)
        b.tick()
        b.put(io_clear=0)
    elif scenario == 'collision':
        # Two physical blocks installed via the same VA produce identical index/hash.
        install(addr, 1 << 20, 2)
        assert lookup(addr, addr) == (0, 0)
        return
    elif scenario == 'same_set':
        install(0x11000, 0x11000, 2)
        assert lookup(0x11000, 0x11000) == (1, 0)
        b.put(io_invalidate_valid=1, io_invalidate_bits_idx=0, io_invalidate_bits_way=2)
        b.tick()
        b.put(io_invalidate_valid=0)
        assert lookup(0x11000, 0x11000) == (1, 1)
    elif scenario == 'capacity':
        for i in range(1, 17):
            install(64 * i, 64 * i, 1)
        assert lookup(16 * 64, 16 * 64) == (1, 0)
    missing = scenario in ('invalidate', 'clear', 'retire', 'capacity', 'wrong_pa')
    assert lookup(addr, 64 if scenario == 'wrong_pa' else addr) == (1, int(missing))


class UncacheBus:
    def __init__(self, b):
        self.b = b
        self.ids = {}
        self.requests = {}
        self.sent = []
        self.memory = {}
        self.responses = []
        b.cover.add_watch_point(b, {
            'read': lambda u: u.get('mem_0_a_valid') and u.get('mem_0_a_ready') and u.get('mem_0_a_bits_opcode') == 4,
            'write': lambda u: u.get('mem_0_a_valid') and u.get('mem_0_a_ready') and u.get('mem_0_a_bits_opcode') in (0, 1),
            'serial': lambda u: u.get('mem_0_a_valid') and not u.get('io_enableOutstanding'),
            'outstanding': lambda u: u.get('mem_0_a_valid') and u.get('io_enableOutstanding'),
            'draining': lambda u: u.get('io_flush_valid') and not u.get('io_flush_empty'),
            'wfi_wait': lambda u: u.get('io_wfi_wfiReq') and not u.get('io_wfi_wfiSafe'),
            'denied': lambda u: u.get('io_lsq_resp_valid') and u.get('io_lsq_resp_bits_nderr'),
            'corrupt': lambda u: u.get('io_lsq_resp_valid') and u.get('io_lsq_resp_bits_error'),
            'forward': lambda u: u.get('io_forward_0_s2Resp_valid') and u.get('io_forward_0_s2Resp_bits_forwardMask_0'),
        }, name='uncached_LSQ_and_TL')
        b.cover.add_watch_point(self, {
            'merged_ids': lambda bus: len(bus.ids) > len(set(bus.ids.values())),
            'multiple_inflight': lambda bus: len(bus.sent) - len(bus.responses) > 1,
        }, name='uncache_entries')

    def tick(self, n=1):
        b = self.b
        for _ in range(n):
            if b.get('io_lsq_idResp_valid'):
                mid = b.get('io_lsq_idResp_bits_mid')
                assert mid not in self.ids
                store, nc = self.requests[mid]
                assert b.get('io_lsq_idResp_bits_nc') == nc
                assert b.get('io_lsq_idResp_bits_is2lq') == (not store)
                self.ids[mid] = b.get('io_lsq_idResp_bits_sid')
            if b.get('mem_0_a_ready') and b.get('mem_0_a_valid'):
                self.sent.append(tuple(b.get('mem_0_a_bits_' + k) for k in
                                       ('source', 'opcode', 'address', 'size', 'mask', 'data')))
            if b.get('io_lsq_resp_valid') and b.get('io_lsq_resp_ready'):
                self.responses.append(tuple(b.get('io_lsq_resp_bits_' + k) for k in
                                            ('id', 'is2lq', 'data', 'nderr', 'error')))
            b.tick()

    def until(self, condition):
        for _ in range(80):
            if condition():
                return
            self.tick()
        pytest.fail(f'Uncache timeout at {self.b.cycle}, ids={self.ids}, sent={self.sent}, resp={self.responses}')

    def issue(self, mid, addr, mask, store=False, data=0, nc=True):
        b = self.b
        self.requests[mid] = (store, nc)
        b.put(io_lsq_req_valid=1, io_lsq_req_bits_cmd=int(store), io_lsq_req_bits_addr=addr,
              io_lsq_req_bits_vaddr=addr, io_lsq_req_bits_mask=mask, io_lsq_req_bits_id=mid,
              io_lsq_req_bits_nc=nc, io_lsq_req_bits_memBackTypeMM=nc, io_lsq_req_bits_data=data)
        self.until(lambda:b.get('io_lsq_req_ready'))
        self.tick()
        b.put(io_lsq_req_valid=0)

    def reply(self, index, *, denied=0, corrupt=0):
        src, op, addr, size, _, _ = self.sent[index]
        base = addr & ~7
        value = self.memory.get(base, base + 7)
        if op != 4 and not denied and not corrupt:
            mask, data = self.sent[index][4:]
            for i in range(8):
                if mask >> i & 1:
                    field = 255 << (8 * i)
                    value = (value & ~field) | (data & field)
            self.memory[base] = value
        self.b.put(mem_0_d_valid=1, mem_0_d_bits_size=size, mem_0_d_bits_source=src,
                   mem_0_d_bits_opcode=int(op == 4), mem_0_d_bits_data=value,
                   mem_0_d_bits_denied=denied, mem_0_d_bits_corrupt=corrupt)
        assert self.b.get('mem_0_d_ready')
        self.tick()
        self.b.put(mem_0_d_valid=0)


@pytest.mark.parametrize('block', ['UncacheUT'], indirect=True)
@pytest.mark.parametrize('scenario', ['serial', 'outstanding', 'merge', 'inflight_store', 'same_addr_load',
                                    'denied', 'corrupt', 'flush', 'wfi', 'forward', 'forward_new', 'mmio_read', 'mmio_write'])
def test_uncache(block, scenario):
    b = block
    u = UncacheBus(b)
    addr = 0x4000
    store = scenario in ('merge', 'inflight_store', 'same_addr_load', 'forward', 'forward_new', 'mmio_write')
    b.put(io_enableOutstanding=scenario != 'serial', mem_0_a_ready=0, io_lsq_resp_ready=1)
    u.issue(1, addr, 1 if store else 255, store, 0x11, nc=not scenario.startswith('mmio'))
    u.until(lambda:1 in u.ids)
    if scenario == 'merge':
        u.issue(2, addr + 1, 2, True, 0x2200)
        u.until(lambda:2 in u.ids)
        assert u.ids[1] == u.ids[2]
    b.put(mem_0_a_ready=1)
    u.until(lambda:len(u.sent) == 1)
    if scenario == 'forward_new':
        u.issue(2, addr, 3, True, 0x3322)
        u.until(lambda: 2 in u.ids)
        assert u.ids[1] != u.ids[2] and len(u.sent) == 1
    if scenario in ('forward', 'forward_new'):
        b.put(io_forward_0_s0Req_valid=1, io_forward_0_s0Req_bits_vaddr=addr)
        u.tick()
        b.put(io_forward_0_s0Req_valid=0, io_forward_0_s1Req_paddr=addr)
        u.tick()
        assert b.get('io_forward_0_s2Resp_valid')
        mask = sum(b.get(f'io_forward_0_s2Resp_bits_forwardMask_{i}') << i for i in range(16))
        assert mask == (3 if scenario == 'forward_new' else 1)
        assert b.get('io_forward_0_s2Resp_bits_forwardData_0') == (0x22 if scenario == 'forward_new' else 0x11)
        if scenario == 'forward_new':
            assert b.get('io_forward_0_s2Resp_bits_forwardData_1') == 0x33
    src, op, a, size, mask, data = u.sent[0]
    assert src == u.ids[1] and a == addr
    if store:
        width = 2 if scenario == 'merge' else 1
        assert op in (0, 1) and mask == (1 << width) - 1 and size == width - 1
        assert data & ((1 << (8 * width)) - 1) == (0x2211 if width == 2 else 0x11)
    else:
        assert (op, size, mask) == (4, 3, 255)
    if scenario in ('serial', 'outstanding', 'same_addr_load', 'inflight_store'):
        same = scenario in ('same_addr_load', 'inflight_store')
        u.issue(2, addr if same else addr + 8, 1 if same else 255, scenario == 'inflight_store', 0x33)
        u.tick(6)
        if scenario == 'outstanding':
            assert len(u.sent) == 2 and u.ids[1] != u.ids[2]
            u.reply(1)
        else:
            assert len(u.sent) == 1
    if scenario == 'flush':
        b.put(io_flush_valid=1)
        u.tick(4)
        assert not b.get('io_flush_empty') and not b.get('io_lsq_req_ready')
    if scenario == 'wfi':
        b.put(io_wfi_wfiReq=1)
        u.tick(3)
        assert not b.get('io_wfi_wfiSafe')
    u.reply(0, denied=scenario == 'denied', corrupt=scenario in ('denied', 'corrupt'))
    if scenario == 'forward_new':
        u.until(lambda: len(u.sent) == 2)
        assert u.sent[1][0] == u.ids[2] and u.sent[1][4:] == (3, 0x3322)
        u.reply(1)
    if scenario in ('serial', 'same_addr_load', 'inflight_store'):
        u.until(lambda:len(u.sent) == 2)
        assert u.sent[1][0] == u.ids[2] and u.sent[1][2] == (addr if same else addr + 8)
        assert (u.sent[1][1] == 4) == (scenario != 'inflight_store')
        u.reply(1)
    u.until(lambda:b.get('io_flush_empty'))
    u.tick(2)
    ordered = [1, 0] if scenario == 'outstanding' else list(range(len(u.sent)))
    assert len(u.responses) == len(ordered)
    for response, index in zip(u.responses, ordered):
        sid, is_load, value, nderr, error = response
        src, op, a, *_ = u.sent[index]
        assert (sid, is_load, nderr, error) == (src, op == 4, scenario == 'denied', scenario == 'corrupt')
        if is_load:
            expected = ((addr + 7) & ~255) | 0x11 if scenario == 'same_addr_load' else a + 7
            assert value == expected
    if scenario == 'wfi':
        assert b.get('io_wfi_wfiSafe')
        u.issue(3, addr + 16, 255)
        u.tick(5)
        assert len(u.sent) == 1
        b.put(io_wfi_wfiReq=0)
        u.until(lambda:len(u.sent) == 2)
        u.reply(1)
        u.until(lambda:len(u.responses) == 2)
        assert u.responses[1] == (u.ids[3], 1, addr + 23, 0, 0)


@pytest.mark.parametrize('block', ['LoadFormatUT'], indirect=True)
@pytest.mark.parametrize('size,unsigned', [(s, u) for s in range(4) for u in (False, True) if not (s == 3 and u)])
def test_lsu_integer_format(block, size, unsigned):
    b = block
    b.cover.add_watch_point(b, {
        f'{name}_{width*8}': lambda u, op=code: u.get('op') == op
        for width, base in [(1, 0), (2, 2), (4, 4), (8, 6)]
        for name, code in [('signed', base)] + ([('unsigned', base + 16)] if width < 8 else [])
    }, name='integer_load')
    width = 1 << size
    for byte in (0x7f, 0x80, 0xff):
        data = bytes([byte]) * width
        b.put(op=size * 2 + 16 * int(unsigned), data=int.from_bytes(data + b'\xa5' * (8 - width), 'little'))
        assert b.get('result') == int.from_bytes(data, 'little', signed=not unsigned) % (1 << 64)
        b.tick()


@pytest.mark.parametrize('block', ['Sbuffer'], indirect=True)
@pytest.mark.parametrize('offset', [0, 16, 64])
def test_storebuffer_forward_priority(block, offset):
    b = block
    addr = 0x80000000
    b.cover.add_watch_point(b, {
        'stalled_write': lambda u: u.get('io_dcache_req_valid') and not u.get('io_dcache_req_ready'),
        'read_forward': lambda u: u.get('io_forward_0_s2Resp_valid') and u.get('io_forward_0_s2Resp_bits_forwardMask_0'),
        'read_uncovered': lambda u: u.get('io_forward_0_s2Resp_valid') and not u.get('io_forward_0_s2Resp_bits_forwardMask_0'),
    }, name='buffered_byte_forward')
    b.put(io_csrCtrl_sbufferThreshold=15, io_csrCtrl_sbufferTimeout=1000, io_mshr_store_empty=1, io_sqempty=1)
    for mask, data in ((3, 0x2211), (2, 0x3300)):
        b.put(io_in_req_0_valid=1, io_in_req_0_bits_addr=addr, io_in_req_0_bits_vaddr=addr,
              io_in_req_0_bits_vecValid=1, io_in_req_0_bits_cmd=1,
              io_in_req_0_bits_data=data, io_in_req_0_bits_mask=mask)
        b.until('io_in_req_0_ready')
        b.tick()
        b.put(io_in_req_0_valid=0)
        b.tick(3)
    b.put(io_forward_0_s0Req_valid=1, io_forward_0_s0Req_bits_vaddr=addr + offset)
    b.tick()
    b.put(io_forward_0_s0Req_valid=0, io_forward_0_s1Req_paddr=addr + offset)
    b.tick()
    assert b.get('io_forward_0_s2Resp_valid')
    mask = sum(b.get(f'io_forward_0_s2Resp_bits_forwardMask_{i}') << i for i in range(16))
    assert mask == (3 if offset == 0 else 0)
    if offset == 0:
        assert (b.get('io_forward_0_s2Resp_bits_forwardData_0'), b.get('io_forward_0_s2Resp_bits_forwardData_1')) == (0x11, 0x33)
    b.put(io_flush_valid=1)
    b.until('io_dcache_req_valid')
    b.tick(4)
    assert b.get('io_dcache_req_bits_mask') == 3 and b.get('io_dcache_req_bits_data') & 0xffff == 0x3311
    entry = b.get('io_dcache_req_bits_id')
    b.put(io_dcache_req_ready=1)
    b.tick()
    b.put(io_dcache_main_pipe_hit_resp_valid=1, io_dcache_main_pipe_hit_resp_bits_id=entry)
    b.tick()
    b.put(io_dcache_main_pipe_hit_resp_valid=0)
    b.until('io_flush_empty')


@pytest.mark.parametrize('block', ['DCacheEccUT'], indirect=True)
@pytest.mark.parametrize('field', ['tag', 'data'])
@pytest.mark.parametrize('errors', [0, 1, 2])
def test_ecc_decode(block, field, errors):
    b = block
    b.cover.add_watch_point(b, {
        f'{which}_{count}bit': lambda u, w=which, n=count:
            u.get(w + 'Xor').bit_count() == n and u.get(w + 'Uncorrectable') == (n == 2) and
            (n == 2 or u.get(w + 'Correctable') == (n == 1) and u.get(w + 'Corrected') == u.get(w))
        for which in ('data', 'tag') for count in (0, 1, 2)
    }, name='SECDED_decode')
    width = getattr(b.d, field + 'Xor').W()
    value = 0xd63a if field == 'data' else 0xa71234567
    for bit in range(width):
        mask = 0 if not errors else 1 << bit
        if errors == 2:
            mask |= 1 << ((bit + 1) % width)
        b.put(**{field:value, field + 'Xor': mask})
        assert b.get(field + 'Uncorrectable') == (errors == 2)
        if errors < 2:
            assert b.get(field + 'Correctable') == (errors == 1)
            assert b.get(field + 'Corrected') == value
        b.tick()


@pytest.mark.parametrize('block', ['LoadNackUT'], indirect=True)
def test_load_nack_retry(block):
    b = block
    b.cover.add_watch_point(b, {
        'nacked_replay': lambda u: u.get('resp') and u.get('replay') and not u.get('miss'),
        'new_miss': lambda u: u.get('resp') and u.get('miss') and not u.get('cancel'),
    }, name='LoadPipe_nack')
    for nacked in (True, False):
        b.put(va=0x80011000, pa=0, nack=nacked, valid=1)
        assert b.get('ready')
        b.tick()
        b.put(valid=0, pa=0x80000000, nack=0)
        b.tick()
        assert b.get('resp')
        if nacked:
            assert b.get('replay') and not b.get('miss')
        else:
            assert b.get('miss') and not b.get('cancel')
            assert b.get('missAddr') == 0x80000000
        b.tick()
        assert not b.get('resp')
