"""Fresh onefile builds, archive audit and offscreen startup before promotion."""
import argparse
from datetime import datetime, timezone
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback

from release_policy import NAMES, REQUIRED

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
ROOT = TOOLS.parents[2]
RELEASE = ROOT / 'output/nx-writer-windows'
EVIDENCE = ROOT / 'output/nx-writer-windows-smoke'
WORK = ROOT / '.planning/nx-freeze'


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def run(args, cwd, env, log, timeout):
    with log.open('w', encoding='utf-8') as out:
        out.write(subprocess.list2cmdline([str(arg) for arg in args]) + '\n')
        out.flush()
        subprocess.run(args, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT, check=True,
                       timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW)


def verify(role, exe, work, evidence, env):
    from inspect_archive import inspect_exe

    archive = inspect_exe(exe, TOOLS, role, evidence / f'{role}-inventory.json')
    save(evidence / f'{role}-archive.json', archive)
    cwd = work / (role + '-空目录')
    cwd.mkdir()
    receipt = evidence / f'{role}-runtime.json'
    # Use only Windows system paths: no Qt plugins, Python or USB DLL from an SDK.
    system = Path(os.environ['SystemRoot'])
    smoke_env = {k: v for k, v in env.items() if k.upper() in {
        'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'SYSTEMDRIVE', 'TEMP', 'TMP'}}
    profile = work / (role + '-profile')
    for key, subdir in [('APPDATA', 'Roaming'), ('LOCALAPPDATA', 'Local'), ('USERPROFILE', '')]:
        folder = profile / subdir
        folder.mkdir(parents=True, exist_ok=True)
        smoke_env[key] = str(folder)
    smoke_env.update(PATH=os.pathsep.join(map(str, (system / 'System32', system))),
                     QT_QPA_PLATFORM='offscreen', PYINSTALLER_STRICT_UNPACK_MODE='1')
    run([exe, '--nx-frozen-smoke', receipt], cwd, smoke_env, evidence / f'{role}-startup.log', 90)
    actual = json.loads(receipt.read_bytes())
    if not (actual['ok'] and actual['assets'] == archive['assets'] and Path(actual['cwd']) == cwd
            and Path(actual['extraction_directory']).is_relative_to(Path(env['TEMP']))):
        raise RuntimeError(f'{role}: invalid frozen startup receipt')
    return archive['exe_sha256']


def main():
    opts = argparse.ArgumentParser(description=__doc__)
    opts.add_argument('--role', choices=['both', *NAMES], default='both')
    opts.add_argument('--verify-only', action='store_true')
    opts.add_argument('--stage-only', action='store_true')
    args = opts.parse_args()
    if os.name != 'nt' or sys.version_info[:2] != (3, 12) or Path(sys.prefix).resolve() != TOOLS / '.venv':
        sys.exit('Build requires tools/.venv on Windows, Python 3.12')
    roles = list(NAMES) if args.role == 'both' else [args.role]
    WORK.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=datetime.now().strftime('%Y%m%d-%H%M%S-'), dir=WORK))
    evidence = EVIDENCE / work.name
    evidence.mkdir(parents=True)
    print(f'Evidence: {evidence}', flush=True)
    log = {'started_utc': datetime.now(timezone.utc).isoformat(), 'python': sys.version,
           'mode': 'verify-only' if args.verify_only else ('stage-only' if args.stage_only else 'build-and-verify'),
           'roles': {}, 'ok': False}
    try:
        log['packages'] = {p: metadata.version(p) for p in ('PyInstaller', 'pyinstaller-hooks-contrib',
                           'PyQt5', 'PyQt5-Qt5', 'PyQt5-sip', 'PyUSB', 'libusb-package', 'intelhex')}
        tmp = work / 'tmp'
        tmp.mkdir()
        env = os.environ.copy()
        env.update(TEMP=str(tmp), TMP=str(tmp), PYINSTALLER_CONFIG_DIR=str(work / 'cache'),
                   PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1', PYTHONUTF8='1',
                   PYINSTALLER_USB_HOOK_SKIP_PYUSB_DISCOVERY='1')
        env.pop('PYTHONPATH', None)
        env.pop('PYTHONHOME', None)
        run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', HERE, '-v'], work, env,
            evidence / 'policy-tests.log', 30)
        pending = {}
        for role in roles:
            try:
                name = NAMES[role] + '.exe'
                exe = RELEASE / name if args.verify_only else work / 'dist' / name
                if not args.verify_only:
                    missing = [m + '.py' for m in sorted(REQUIRED[role]) if not (TOOLS / (m + '.py')).is_file()]
                    if missing:
                        raise FileNotFoundError('Waiting for implementation: ' + ', '.join(missing))
                    run([sys.executable, '-B', '-m', 'PyInstaller', '--noconfirm', '--distpath', exe.parent,
                         '--workpath', work / role, HERE / 'writer.spec', '--', role],
                        work, env, evidence / f'{role}-build.log', 600)
                checksum = verify(role, exe, work, evidence, env)
                pending[name] = exe
                log['roles'][role] = {'verified_sha256': checksum}
            except Exception:
                log['roles'][role] = {'error': traceback.format_exc()}
                print(f'{role}: {log["roles"][role]["error"]}', file=sys.stderr)
        if len(pending) != len(roles):
            raise RuntimeError('One or more requested builds failed; release directory unchanged')
        if not args.verify_only and not args.stage_only:
            RELEASE.mkdir(parents=True, exist_ok=True)
            for name, exe in pending.items():
                exe.replace(RELEASE / name)
        log['ok'] = True
    except Exception:
        log['error'] = traceback.format_exc()
    finally:
        log['finished_utc'] = datetime.now(timezone.utc).isoformat()
        save(evidence / 'result.json', log)
    return 0 if log['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
