"""Functional coverage organized by the DCache verification plan sections."""
from toffee.funcov import CovGroup


ATOMIC_NAMES = {4: 'swap', 6: 'lr', 7: 'sc', 8: 'add', 9: 'xor', 10: 'or', 11: 'and',
                12: 'min', 13: 'max', 14: 'minu', 15: 'maxu', 24: 'casq', 26: 'casw',
                27: 'casd', 28: 'cash', 29: 'casb'}
CAS_WIDTH = {24: 16, 26: 4, 27: 8, 28: 2, 29: 1}
ATOMIC_WIDTHS = {cmd: (CAS_WIDTH[cmd],) if cmd in CAS_WIDTH else (4, 8) for cmd in ATOMIC_NAMES}


def accepted(port):
    return bool(port.req_valid.value and port.req_ready.value)


def responded(port):
    return bool(port.resp_valid.value and port.resp_ready.value)


def transfer(bus, channel, opcode=None):
    if not (getattr(bus, channel + '_valid').value and
            getattr(bus, channel + '_ready').value):
        return False
    return opcode is None or getattr(bus, channel + '_bits_opcode').value == opcode


def sparse_mask(mask):
    if not mask:
        return False
    shifted = mask // (mask & -mask)
    return bool(shifted & (shifted + 1))


def make_coverage(env):
    """Return one CovGroup per major functional area in verify.md."""
    groups = {name: CovGroup(name, disable_sample_when_point_hinted=False)
              for name in (
                  '1. Basic load path',
                  '2. Store and StoreBuffer',
                  '3. MissQueue MSHR and TileLink',
                  '4. Coherence Probe and Writeback',
                  '5. Atomics and LRSC',
                  '7. Prefetch MissTrack and SpecMiss',
                  '8. ECC and Cache Controller',
                  '9. Replacement arrays and reset')}

    load = env.reader.bundle
    groups['1. Basic load path'].add_watch_point(load, {
        'miss': lambda p: responded(p) and bool(p.resp_bits_miss.value),
        'hit': lambda p: responded(p) and bool(p.s2_hit.value) and not p.resp_bits_replay.value,
        'replay': lambda p: responded(p) and bool(p.resp_bits_replay.value),
    }, name='load_response')
    groups['1. Basic load path'].add_watch_point(load, {
        f'offset_{offset}': lambda p, offset=offset: accepted(p) and
        p.is128Req.value and p.req_bits_vaddr.value % 64 == offset
        for offset in (0, 16, 32, 48)}, name='load_offset')
    for channel in env.channels:
        groups['3. MissQueue MSHR and TileLink'].add_watch_point(channel.bus, {
            'AcquireBlock': lambda b: transfer(b, 'a', 6),
            'AcquirePerm': lambda b: transfer(b, 'a', 7),
            'GrantData': lambda b: transfer(b, 'd', 5),
            'Grant': lambda b: transfer(b, 'd', 4),
            'GrantAck': lambda b: transfer(b, 'e'),
        }, name=f'l2_{channel.index}_acquire_refill')

    store = env.writer.bundle
    groups['2. Store and StoreBuffer'].add_watch_point(store, {
        'single_byte': lambda p: accepted(p) and p.req_bits_mask.value.bit_count() == 1,
        'sparse_mask': lambda p: accepted(p) and sparse_mask(p.req_bits_mask.value),
        'contiguous_partial': lambda p: accepted(p) and 0 < p.req_bits_mask.value < (1 << 64) - 1 and not sparse_mask(p.req_bits_mask.value),
        'full_line': lambda p: accepted(p) and p.req_bits_mask.value == (1 << 64) - 1,
    }, name='store_byte_mask')
    groups['2. Store and StoreBuffer'].add_watch_point(store, {
        'hit_complete': lambda p: p.main_pipe_hit_resp_valid.value and not p.main_pipe_hit_resp_bits_miss.value and not p.main_pipe_hit_resp_bits_replay.value,
        'miss_complete': lambda p: p.main_pipe_hit_resp_valid.value and p.main_pipe_hit_resp_bits_miss.value,
        'replay': lambda p: bool(p.replay_resp_valid.value),
    }, name='store_response')

    groups['4. Coherence Probe and Writeback'].add_watch_point(env.channels, {
        'ReleaseData': lambda ports: any(transfer(c.bus, 'c', 7) for c in ports),
        'Release': lambda ports: any(transfer(c.bus, 'c', 6) for c in ports),
        'ReleaseAck': lambda ports: any(transfer(c.bus, 'd', 6) for c in ports),
        'ProbeAck': lambda ports: any(transfer(c.bus, 'c', 4) for c in ports),
        'ProbeAckData': lambda ports: any(transfer(c.bus, 'c', 5) for c in ports),
    }, name='coherence_writeback')

    amo = env.amo
    groups['5. Atomics and LRSC'].add_watch_point(amo, {
        'AMO_request': lambda p: bool(p.req_valid.value and p.req_ready.value),
        'AMO_hit_response': lambda p: bool(p.resp_valid.value and not p.resp_bits_miss.value and not p.resp_bits_replay.value),
        'AMO_refill_complete': lambda p: bool(p.resp_valid.value and p.resp_bits_ack_miss_queue.value),
        'AMO_replay': lambda p: bool(p.resp_valid.value and p.resp_bits_replay.value),
    }, name='atomic_transactions')

    atomics = groups['5. Atomics and LRSC']
    for cmd, name in ATOMIC_NAMES.items():
        # SC goes directly to S3, including a failed reservation on an absent
        # line. Its status, rather than ack_miss_queue, distinguishes outcomes.
        paths = ((False, 'S3'),) if cmd == 7 else ((True, 'miss'), (False, 'hit'))
        atomics.add_watch_point(amo, {
            f'{width}B_{path}': lambda p, w=width, c=cmd, cold=cold: (
                p.resp_valid.value and not p.resp_bits_replay.value and
                not p.resp_bits_error.value and p.req_bits_cmd.value == c and
                p.req_bits_amo_mask.value.bit_count() == w and
                bool(p.resp_bits_ack_miss_queue.value) == cold)
            for width in ATOMIC_WIDTHS[cmd] for cold, path in paths
        }, name=name)
    atomics.add_watch_point(amo, {
        name: lambda p, result=value: p.resp_valid.value and p.req_bits_cmd.value == 7 and
        not p.resp_bits_replay.value and p.resp_bits_data.value == result
        for value, name in enumerate(('success', 'failure'))
    }, name='SC_result')

    miss = groups['3. MissQueue MSHR and TileLink']
    miss.add_watch_point(env, {
        'concurrent_grants': lambda e: sum(len(c.grants) for c in e.channels) >= 2,
        'full': lambda e: bool(e.dut.io_mshrFull.value),
        'rejected': lambda e: any(p.resp_valid.value and p.s2_mq_nack.value for p in e.loads),
    }, name='MSHR_occupancy')
    for c in env.channels:
        miss.add_watch_point(c.bus, {
            'A_wait': lambda b: b.a_valid.value and not b.a_ready.value,
            'NtoB': lambda b: transfer(b, 'a') and b.a_bits_param.value == 0,
            'NtoT': lambda b: transfer(b, 'a') and b.a_bits_param.value == 1,
            'BtoT': lambda b: transfer(b, 'a') and b.a_bits_param.value == 2,
            'D_denied': lambda b: transfer(b, 'd') and b.d_bits_denied.value,
            'D_corrupt': lambda b: transfer(b, 'd') and b.d_bits_corrupt.value,
        }, name=f'l2_{c.index}_permission')
    coherence = groups['4. Coherence Probe and Writeback']
    coherence.add_watch_point(env.channels, {
        'B_wait': lambda cs: any(c.bus.b_valid.value and not c.bus.b_ready.value for c in cs),
        'C_wait': lambda cs: any(c.bus.c_valid.value and not c.bus.c_ready.value for c in cs),
        **{name: lambda cs, param=param: any(transfer(c.bus, 'c') and
            c.bus.c_bits_opcode.value in (4, 5) and c.bus.c_bits_param.value == param for c in cs)
           for param, name in enumerate(('TtoB', 'TtoN', 'BtoN', 'TtoT', 'BtoB', 'NtoN'))},
    }, name='probe_transition')
    reads = groups['1. Basic load path']
    reads.add_watch_point(env.loads, {
        'parallel': lambda ps: sum(bool(accepted(p)) for p in ps) >= 2,
        'bank_conflict': lambda ps: any(responded(p) and p.s2_bank_conflict.value for p in ps),
        'fast_wakeup_disabled': lambda ps: any(p.s1_disable_fast_wakeup.value for p in ps),
        's1_kill': lambda ps: any(p.s1_kill.value for p in ps),
        's2_kill': lambda ps: any(p.s2_kill.value for p in ps),
        **{f'mask_{w}B': lambda ps, w=w: any(accepted(p) and p.req_bits_mask.value.bit_count() == w
                                              for p in ps) for w in (1, 2, 4, 8, 16)},
    }, name='LSU_pipeline')
    pf = groups['7. Prefetch MissTrack and SpecMiss']
    pf.add_watch_point(env.prefetch, {
        'read': lambda p: p.valid.value and p.ready.value and not p.bits_is_store.value,
        'write': lambda p: p.valid.value and p.ready.value and p.bits_is_store.value,
    }, name='hardware_prefetch')
    pf.add_watch_point(load, {
        'read': lambda p: accepted(p) and p.req_bits_cmd.value == 2,
        'write': lambda p: accepted(p) and p.req_bits_cmd.value == 3,
    }, name='software_prefetch')
    pf.add_watch_point(env.dut, {
        'reserve': lambda d: d.spec_candidate_0_ready.value and d.spec_candidate_0_valid.value,
        'confirm': lambda d: d.spec_resolve_0_valid.value and d.spec_resolve_0_bits_commit.value,
        'cancel': lambda d: d.spec_resolve_0_valid.value and not d.spec_resolve_0_bits_commit.value,
    }, name='reservation')
    ecc = groups['8. ECC and Cache Controller']
    ecc.add_watch_point(env.dut, {
        name: lambda d, field=field: d.io_error_valid.value and getattr(d, field).value
        for name, field in [('tag', 'io_error_bits_source_tag'), ('data', 'io_error_bits_source_data'),
                            ('L2', 'io_error_bits_source_l2')]
    }, name='reported_source')
    ecc.add_watch_point(env.ctrl, {
        'read': lambda b: transfer(b, 'a', 4), 'write': lambda b: transfer(b, 'a', 0),
        'single_bit_mask': lambda b: transfer(b, 'a', 0) and b.a_bits_address.value % 128 >= 16
                                     and b.a_bits_data.value.bit_count() == 1,
        'double_bit_mask': lambda b: transfer(b, 'a', 0) and b.a_bits_address.value % 128 >= 16
                                     and b.a_bits_data.value.bit_count() == 2,
    }, name='controller')
    mapping = groups['9. Replacement arrays and reset']
    mapping.add_watch_point(env.dut, {'asserted': lambda d: bool(d.reset.value)}, name='reset')
    mapping.add_watch_point(load, {
        f'way_{i}': lambda p, i=i: responded(p) and p.s2_hit.value and
        p.debug_s2_real_way_num.value == i for i in range(1, 5)
    }, name='hit_way')
    # Sample transaction history at fire, before the bench advances its queues.
    # A pending permission grant may be acknowledged on the first D beat.
    for c in env.channels:
        miss.add_watch_point(c, {
            'first': lambda c: transfer(c.bus, 'd', 5) and
                sum(beat[1] == 5 and beat[3] == c.bus.d_bits_sink.value for beat in c.pending) == 2,
            'last': lambda c: transfer(c.bus, 'd', 5) and
                sum(beat[1] == 5 and beat[3] == c.bus.d_bits_sink.value for beat in c.pending) == 1,
            'source_reused': lambda c: transfer(c.bus, 'a') and
                any(src == c.bus.a_bits_source.value for _, _, _, src in c.a_log),
            'younger_first': lambda c: transfer(c.bus, 'd', 5) and
                any(sink < c.bus.d_bits_sink.value for sink in c.grants),
        }, name=f'l2_{c.index}_lifecycle')
    coherence.add_watch_point(env.channels, {
        f'{beat}_beat_wait': lambda cs, second=second: any(
            c.bus.c_valid.value and not c.bus.c_ready.value and c.bus.c_bits_opcode.value in (5, 7) and
            ((c.bus.c_bits_source.value, c.bus.c_bits_address.value) in c.release) == second for c in cs)
        for beat, second in (('first', False), ('last', True))
    }, name='C_backpressure')
    groups['2. Store and StoreBuffer'].add_watch_point(env.dut, {
        'bytes': lambda d: d.io_lsu_forward_mshr_0_s2Resp_valid.value and
                          d.io_lsu_forward_mshr_0_s2Resp_bits_forwardMask_1.value,
        'empty_mask': lambda d: d.io_lsu_forward_mshr_0_s2Resp_valid.value and
              not any(getattr(d, f'io_lsu_forward_mshr_0_s2Resp_bits_forwardMask_{i}').value for i in range(16)),
    }, name='MSHR_forward')
    reads.add_watch_point(env.loads, {
        f'port_{lane}': lambda ps, lane=lane: responded(ps[lane]) and ps[lane].s2_hit.value
        for lane in range(3)
    }, name='load_lanes')
    ecc.add_watch_point(env.reader.bundle, {
        'ECC_delayed': lambda p: p.resp_bits_error_delayed.value,
        'TL_denied': lambda p: p.resp_bits_tl_error_delayed_tl_denied.value,
        'TL_corrupt': lambda p: p.resp_bits_tl_error_delayed_tl_corrupt.value,
    }, name='load_error')
    # Cross-cycle scoreboards publish these observations only after comparing
    # returned data, counts, and/or transition with an independent expectation.
    def checked(group, point, labels):
        group.add_watch_point(env, {
            label: lambda e, label=label: (point, label) in e.checked for label in labels
        }, name=point)

    checked(groups['2. Store and StoreBuffer'], 'store_width_boundary',
            [f'{size}_{edge}_{state}' for size in (1, 2, 4, 8) for edge in ('head', 'tail')
             for state in ('hit', 'miss')])
    checked(miss, 'secondary_stage', [f'{op}_{stage}' for op in ('load', 'store', 'amo')
                                      for stage in ('before_A', 'before_D', 'between_D')])
    checked(coherence, 'probe_state_cap', [f'{state}_{cap}' for state in
            ('invalid', 'shared', 'exclusive', 'dirty') for cap in (1, 2)])
    checked(reads, 'three_loads', ('same_row', 'same_bank', 'different_bank', 'same_set'))
    checked(mapping, 'reset_invalidation', ('idle', 'waiting_for_grant'))
    checked(mapping, 'victim_data', ['clean_PLRU'] + [f'dirty_ch{c.index}' for c in env.channels])
    checked(pf, 'prefetch_then_read', [f'{source}_{phase}' for source in ('hardware', 'software')
                                        for phase in ('hit', 'miss', 'before_A', 'inflight')])
    checked(atomics, 'CAS_result', [f'{name}_{eq}' for name in ('casb', 'cash', 'casw', 'casd', 'casq')
                                    for eq in ('equal', 'unequal')])
    checked(ecc, 'injected_error_report', [f'{component}_{n}bit' for component in ('tag', 'data')
                                            for n in (1, 2)])
    return list(groups.values())
