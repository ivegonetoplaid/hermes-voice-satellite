"""Run audio checks in a disposable source tree. Never waive a survivor."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from xml.etree import ElementTree

SUITES = ('esp32_session', 'esp32_audio', 'esp32_wake_integration', 'esp32_wire',
          'esp32_supervisor', 'stream_bound', 'played_event', '48k_resample', 'tts_firmware_interop')
COMPONENTS = Path('firmware/esp32/components')
SESSION = COMPONENTS / 'wyoming_session/wyoming_session.c'
SUPERVISOR = COMPONENTS / 'gateway_supervisor/gateway_supervisor.c'
LIVE = Path('satellite_gateway/live.py')
END = Path('satellite_gateway/live_end.py')
FAULTS = (
    ('wake', SESSION, 'session->paused = 0;', 'session->paused = 0; session->streaming = 1;', 'classic_turn'),
    ('wake', SESSION, 'session->streaming = 1;', 'session->streaming = 0;', 'classic_turn'),
    ('stop', SESSION, 'session->streaming = 0;', 'session->streaming = 1;', 'classic_turn'),
    ('stop', SESSION, '"pause-satellite"', '"ignored-pause"', 'classic_turn'),
    ('stop', SESSION, '>= WY_STREAM_MAX_FRAMES', '> WY_STREAM_MAX_FRAMES', 'missing_transcript'),
    ('disconnect', SUPERVISOR, 's->streaming = 0;', 's->streaming = 1;', 'eof'),
    ('live', SESSION, 'reply[2] == 0', 'reply[1] == 0', 'mute'),
    ('live', SESSION, '!local || now', 'local < 0 || now', 'mute'),
    ('live', SESSION, 'now >= s->expires_us', 'now > s->expires_us', 'expiry'),
    ('live', SESSION, '!strcmp(text->valuestring, expected)', '1', 'expiry'),
    ('call', LIVE, '"store": False', '"store": True', 'duplex'),
    ('call', LIVE, 'converter.convert(', 'AudioChunkConverter(rate, width, channels).convert(', 'duplex'),
    ('call', LIVE, 'if vad.is_speech(chunk.audio, RATE):', 'if chunk.audio:', 'idle'),
    ('call', LIVE, 'if vad.is_speech(chunk.audio, RATE):', 'if False:', 'speech_extends_call'),
    ('call', LIVE, 'self.audible_until = self.output_until', 'self.idle_at = self.output_until + IDLE_SECONDS', 'idle'),
    ('call', END, 'ARRIVAL_SECONDS = 1.2', 'ARRIVAL_SECONDS = 0.25', 'delayed_goodbye'),
    ('call', END, 'SETTLE_SECONDS = 0.3', 'SETTLE_SECONDS = 0',
     'test_live_end.py::Corrections::test_correction_after_arrival_window'),
    ('call', END, '1000 or answered', '1000', 'test_live_end.py::Pairing::test_hang_up_after_short_answer'),
    ('call', END, 'self.delegated_at - self.received_at', 'asyncio.get_running_loop().time() - self.received_at',
     'test_live_end.py::Pairing::test_delegation_age_at_pairing'),
    ('call', END, 'CLOSING.fullmatch(phrase)', 'CLOSING.match(phrase)', 'refused_decisions'),
    ('call', END, '"target": "client"', '"target": _', 'refused_decisions'),
    ('call', END, 'key not in self.seen', 'True', 'refused_decisions'),
    ('call', END, 'self.end_ms <= self.previous_offset_ms', 'False', 'refused_decisions'),
    ('call', END, 'self.offset_ms - self.end_ms', '0', 'refused_decisions'),
    ('call', LIVE, 'self.end_check.caller_spoke()', 'pass', 'late_decision'),
    ('hooks', LIVE, 'self.clock() < self._ack_hold_until', 'False', 'context_waits_out_a_delegation_acknowledgment'),
)
GATEWAY = Path('satellite_gateway/satellite.py')


def protected_methods():
    methods = []
    for line in Path('test-bed/cant-fail.md').read_text().splitlines():
        if not line.startswith('Where:'):
            continue
        file, function = line.removeprefix('Where: ').split(', ')
        path = Path(file)
        if path == GATEWAY:
            methods.append(function.removesuffix('()').replace('.', 'ǁ'))
        elif path not in (SESSION, SUPERVISOR, LIVE, END) or function.removesuffix(')') not in path.read_text():
            raise ValueError(f'unknown target: {line}')
    if not methods:
        raise ValueError('no gateway mutation targets')
    return methods


def git(*args):
    return subprocess.check_output(['git', *args], text=True).strip()


def copy_sources(tree):
    paths = git('ls-files', '-z', '--', 'satellite_gateway', 'scripts/test_esp32_wake_*.c',
                *(f'scripts/test_{name}.py' for name in (*SUITES, 'lease')),
                'firmware/esp32/main', str(COMPONENTS), 'test-bed').split('\0')
    for name in paths:
        if Path(name).suffix not in {'.py', '.c', '.h', '.toml'} and name != 'satellite_gateway/vendor/silero_vad_v6.onnx':
            continue
        if Path(name).is_symlink():
            raise ValueError(f'expected a regular source file: {name}')
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(name, tree / name)
    shutil.copyfile(tree / 'test-bed/pyproject.toml', tree / 'pyproject.toml')


def run(tree, *args):
    return subprocess.run([sys.executable, '-B', *args], cwd=tree, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          env={'PATH': os.environ['PATH'], 'HOME': str(tree), 'TMPDIR': str(tree),
                               'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'OPENBLAS_NUM_THREADS': '1'})


def baseline(tree):
    suites = [f'scripts/test_{name}.py' for name in SUITES]
    for args in [('-m', 'pytest', '-q', '--junitxml=base.xml', *suites, 'test-bed'), ('scripts/test_lease.py',)]:
        result = run(tree, *args)
        print(result.stdout, flush=True)
        if result.returncode == 1:
            return False
        result.check_returncode()
    if ElementTree.parse(tree / 'base.xml').find('.//skipped') is not None:
        raise ValueError('baseline skipped a test')
    return True


def injected_faults(tree):
    for spot, file, old, new, test in FAULTS:
        path = tree / file
        source = path.read_text()
        if source.count(old) != 1:
            raise ValueError(f'cannot uniquely place fault in {file}: {old}')
        path.write_text(source.replace(old, new))
        case = f'test-bed/test_classic.py::ClassicTests::test_{test}'
        if '::' in test:
            case = f'test-bed/{test}'
        elif spot == 'live':
            case = f'test-bed/test_continuous.py::LeaseTests::test_{test}'
        elif spot == 'call':
            case = f'test-bed/test_live.py::Calls::test_{test}'
        elif spot == 'hooks':
            case = f'test-bed/test_live_hooks.py::Hooks::test_{test}'
        result = run(tree, '-m', 'pytest', '-q', '--junitxml=fault.xml', case)
        path.write_text(source)
        failure = ElementTree.parse(tree / 'fault.xml').find('.//failure')
        if result.returncode == 0:
            yield spot, f'{file}: {old} => {new}'
        elif result.returncode == 1 and failure is not None and failure.get('message', '').startswith('AssertionError'):
            print(f'caught [{spot}] {new} by {case}')
        else:
            raise RuntimeError(result.stdout)


def python_results(tree, full):
    prefixes = tuple(f'satellite_gateway.satellite.xǁ{name}__mutmut_' for name in protected_methods())
    patterns = [] if full else [prefix + '*' for prefix in prefixes]
    result = run(tree, '-I', '-m', 'mutmut', 'run', '--max-children', '2', *patterns)
    if result.returncode:
        raise RuntimeError(result.stdout[-3000:])
    data = json.loads((tree / 'mutants' / f'{GATEWAY}.meta').read_text())['exit_code_by_key']
    for prefix in prefixes:
        if not any(name.startswith(prefix) for name in data):
            raise ValueError(f'no mutants generated for {prefix}')
    selected = {k: v for k, v in data.items() if full or k.startswith(prefixes)}
    print(f'mutmut: {len(selected)} mutants, {sum(k.startswith(prefixes) for k in selected)} protected')
    for name, code in selected.items():
        if code not in (0, 1, 5, 33):
            raise RuntimeError(f'incomplete mutation: {name} returned {code}')
        if code != 1:
            yield 'gateway' if name.startswith(prefixes) else None, name


def record(head, passed, survivors, other):
    if head != clean_head():
        raise ValueError('HEAD changed during full run')
    repo = Path(git('rev-parse', '--path-format=absolute', '--git-common-dir')).parent.name
    state = Path(os.getenv('TEST_BED_STATE') or Path.home() / '.local/state/test-bed') / repo
    state.mkdir(parents=True, exist_ok=True)
    report = dict(head=head, finished_at=datetime.now(timezone.utc).isoformat(),
                  status='pass' if passed else 'fail', cant_fail_survivors=survivors, other_survivors=other)
    output = state / f'{head}.json'
    output.write_text(json.dumps(report, indent=2) + '\n')
    print(f"{report['status']}: {output}")


def clean_head():
    if git('status', '--porcelain', '--untracked-files=no'):
        raise ValueError('full needs a clean commit')
    return git('rev-parse', 'HEAD')


def arguments():
    parser = argparse.ArgumentParser()
    modes = parser.add_subparsers(dest='mode', required=True)
    modes.add_parser('quick').add_argument('--base', required=True)
    modes.add_parser('full')
    args = parser.parse_args()
    if args.mode == 'full':
        return clean_head()
    base = git('rev-parse', '--verify', '--end-of-options', args.base + '^{commit}')
    print('Checking all protected paths since', git('merge-base', base, 'HEAD'))
    return None


def main():
    head = arguments()
    if not shutil.which('cc') or version('mutmut') != '3.8.0' or version('pytest') != '9.1.1':
        raise ValueError('need cc and test-bed/requirements.txt')
    survivors = []
    other = 0
    with tempfile.TemporaryDirectory() as folder:
        tree = Path(folder)
        copy_sources(tree)
        passed = baseline(tree)
        if passed:
            for spot, mutant in [*injected_faults(tree), *python_results(tree, head is not None)]:
                print(f'survivor [{spot or "report only"}] {mutant}')
                if spot:
                    survivors.append(dict(spot=spot, mutant=mutant, explained=False))
                else:
                    other += 1
    passed = passed and not survivors
    print(f'{len(survivors)} protected survivors, {other} report only')
    if head is not None:
        record(head, passed, survivors, other)
    return 0 if passed else 10


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, PackageNotFoundError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f'Not run: {error}')
