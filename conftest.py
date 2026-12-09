import asyncio
import hashlib
import json
from functools import lru_cache
from pathlib import Path
import pytest
import toffee_test
from toffee_test.reporter import set_func_coverage, set_line_coverage
from bench import DCacheEnv


BUILD = Path(__file__).resolve().parent / "build"

@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    # Keep sampling after a recoverable protocol violation so that the same
    # request can complete. Preserve both protocol and functional diagnostics.
    cache_env = item.funcargs.get('cache')
    if cache_env is None:
        return (yield)
    try:
        result = yield
    except Exception as exc:
        for channel in cache_env.channels:
            for message in channel.violations:
                exc.add_note(message)
        raise
    errors = [message for channel in cache_env.channels for message in channel.violations]
    if errors:
        raise AssertionError('\n'.join(errors))
    return result


def pytest_addoption(parser):
    parser.addoption('--dcache-func-only', action='store_true',
                     help='Generate the Toffee functional report without per-test Verilator databases.')


@lru_cache(maxsize=None)
def model_digest(name):
    library = BUILD / name / f'libUT{name}.so'
    with library.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


@pytest.fixture
def waveform_path(request):
    name = request.node.name
    options = request.config
    if options.getoption("--toffee-report"):
        directory = Path(options.option.report[0]).resolve().parent
        model = getattr(request.node, 'callspec', None)
        params = {} if model is None else model.params
        dut = params.get('block', 'DCacheUT')
        entry = {'dut': dut, 'model_sha256': model_digest(dut), 'parameters': params,
                 'waveform': f'waveform/{name}.fst'}
        if not hasattr(request.session, 'dcache_cases'):
            request.session.dcache_cases = {}
        request.session.dcache_cases[request.node.nodeid] = entry
    else:
        directory = BUILD
    path = directory / 'waveform' / f'{name}.fst'
    path.parent.mkdir(exist_ok=True, parents=True)
    return path


def pytest_sessionfinish(session):
    if hasattr(session, 'dcache_cases'):
        directory = Path(session.config.option.report[0]).resolve().parent
        (directory / 'dcache_cases.json').write_text(
            json.dumps(session.dcache_cases, indent=2, ensure_ascii=False) + '\n')


# Toffee fixture 为每个带 cache 参数的用例新建环境；yield 交给用例，finally 在用例结束时关闭仿真。
@toffee_test.fixture
async def cache(request, waveform_path):
    bench = DCacheEnv(waveform_filename=waveform_path)
    coverage_file = None
    try:
        if request.config.getoption("--toffee-report") and not request.config.getoption("--dcache-func-only"):
            report_dir = Path(request.config.option.report[0]).resolve().parent
            coverage_file = report_dir / f"{request.node.name}.dat"
            bench.dut.SetCoverage(str(coverage_file))
        yield bench
    finally:
        # 用例断言提前退出时，先停下 Toffee 时钟，再释放底层仿真对象。
        for task in asyncio.all_tasks():
            if task.get_name() == "__clock_loop":
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        bench.dut.Finish()
        set_func_coverage(request, bench.coverage)
        if coverage_file is not None:
            # DCacheUT_top.sv 是 Picker 生成的仿真外壳，统计范围只包含被测 RTL。
            set_line_coverage(request, str(coverage_file), ignore="*/DCacheUT_top.sv")


