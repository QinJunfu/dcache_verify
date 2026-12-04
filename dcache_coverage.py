"""当前 LSU 和 TileLink 接口的功能检查点。每个测试独享一组计数。"""
from toffee.funcov import CovGroup


def accepted(port):
    return port.req_valid.value and port.req_ready.value


def responded(port):
    return port.resp_valid.value and port.resp_ready.value


def transfer(bus, channel, opcode=None):
    if not (getattr(bus, channel + '_valid').value and getattr(bus, channel + '_ready').value):
        return False
    return opcode is None or getattr(bus, channel + '_bits_opcode').value == opcode


def sparse_mask(mask):
    # 去掉低位连续的零；剩余位若不是一串连续的 1，就存在间隔。
    if not mask:
        return False
    shifted = mask // (mask & -mask)
    return bool(shifted & (shifted + 1))


def make_coverage(env):
    group = CovGroup('DCache basic transactions', disable_sample_when_point_hinted=False)

    group.add_watch_point(env.reader.bundle, {
        'miss': lambda p: responded(p) and p.resp_bits_miss.value,
        'hit': lambda p: responded(p) and p.s2_hit.value and not p.resp_bits_replay.value,
        'replay': lambda p: responded(p) and p.resp_bits_replay.value,
    }, name='load_response')

    # offset 属于请求阶段；响应时的请求引脚可能已经属于下一笔事务。
    group.add_watch_point(env.reader.bundle, {
        f'offset_{offset}': lambda p, offset=offset: (
            accepted(p) and p.is128Req.value and p.req_bits_vaddr.value % 64 == offset
        ) for offset in (0, 16, 32, 48)
    }, name='load_16byte_offset')

    group.add_watch_point(env.writer.bundle, {
        'single_byte': lambda p: accepted(p) and p.req_bits_mask.value.bit_count() == 1,
        'noncontiguous': lambda p: accepted(p) and sparse_mask(p.req_bits_mask.value),
        'full_line': lambda p: accepted(p) and p.req_bits_mask.value == (1 << 64) - 1,
    }, name='store_request_mask')

    group.add_watch_point(env.writer.bundle, {
        'completed': lambda p: p.main_pipe_hit_resp_valid.value and
                               not (p.main_pipe_hit_resp_bits_miss.value or p.main_pipe_hit_resp_bits_replay.value),
        'replay': lambda p: p.replay_resp_valid.value,
    }, name='store_response')

    for channel in env.channels:
        group.add_watch_point(channel.bus, {
            'AcquireBlock': lambda b: transfer(b, 'a', 6),
            'GrantData': lambda b: transfer(b, 'd', 5),
            'GrantAck': lambda b: transfer(b, 'e'),
        }, name=f'l2_{channel.index}_refill')

    # 当前替换用例固定映射到同一组，写回可以来自任一 L2 端口。
    group.add_watch_point(env.channels, {
        'ReleaseData': lambda ports: any(transfer(c.bus, 'c', 7) for c in ports),
        'ReleaseAck': lambda ports: any(transfer(c.bus, 'd', 6) for c in ports),
    }, name='dirty_writeback')
    return group
