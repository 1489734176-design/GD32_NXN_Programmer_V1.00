"""Fresh onefile builds, archive audit and offscreen startup before promotion."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback

from release_policy import (BOOTLOADER_NAME, NAMES, REQUIRED, SEAL_MODULE,
                            check_factory_bootloader, sealing_module_source)

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
ROOT = TOOLS.parents[2]
RELEASE = ROOT / 'output/nx-unbound-image-release'
EVIDENCE = ROOT / 'output/nx-writer-windows-smoke'
WORK = ROOT / '.planning/nx-freeze'

sys.path.insert(1, str(TOOLS))
from publisher_secret import BOOT_MARKER, FLEET_RECORD_OFFSET, pair_bootloader, read_paired_bootloader


def release_pair(template_path, paired_path):
    if template_path:
        with template_path.expanduser().open('rb') as stream:
            template = stream.read(FLEET_RECORD_OFFSET + 1)
        check_factory_bootloader(template)
        # Match the Keil after-build hook when the linker omits the legacy fleet marker.
        if BOOT_MARKER not in template:
            template += BOOT_MARKER
        return pair_bootloader(template)
    boot, key = read_paired_bootloader(paired_path)
    check_factory_bootloader(boot[:FLEET_RECORD_OFFSET])
    return boot, key


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def run(args, cwd, env, log, timeout):
    with log.open('w', encoding='utf-8') as out:
        out.write(subprocess.list2cmdline([str(arg) for arg in args]) + '\n')
        out.flush()
        subprocess.run(args, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT, check=True,
                       timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW)


def verify(role, exe, work, evidence, env, sealing_key):
    from inspect_archive import inspect_exe

    archive = inspect_exe(exe, TOOLS, role, evidence / f'{role}-inventory.json', sealing_key)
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
            and (role != 'full' or actual.get('release_seal_loaded') is True)
            and Path(actual['extraction_directory']).is_relative_to(Path(env['TEMP']))):
        raise RuntimeError(f'{role}: invalid frozen startup receipt')
    return archive['exe_sha256']


def main():
    opts = argparse.ArgumentParser(description=__doc__)
    opts.add_argument('--role', choices=['both', *NAMES], default='both')
    opts.add_argument('--verify-only', action='store_true')
    opts.add_argument('--stage-only', action='store_true')
    pair = opts.add_mutually_exclusive_group()
    pair.add_argument('--bootloader-template', type=Path, help='Create a new publisher and bootloader pair')
    pair.add_argument('--reuse-bootloader', type=Path, help='Keep the key from a paired private bootloader')
    args = opts.parse_args()
    roles = list(NAMES) if args.role == 'both' else [args.role]
    if 'full' in roles:
        if args.verify_only and args.reuse_bootloader is None:
            opts.error('Verification of the full writer requires --reuse-bootloader')
        if args.bootloader_template is None and args.reuse_bootloader is None:
            opts.error('Building the full writer requires --bootloader-template or --reuse-bootloader')
    elif args.bootloader_template or args.reuse_bootloader:
        opts.error('Bootloader pairing requires the full writer role')
    if os.name != 'nt' or sys.version_info[:2] != (3, 12) or Path(sys.prefix).resolve() != TOOLS / '.venv':
        sys.exit('Build requires tools/.venv on Windows, Python 3.12')
    WORK.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=datetime.now().strftime('%Y%m%d-%H%M%S-'), dir=WORK))
    evidence = EVIDENCE / work.name
    evidence.mkdir(parents=True)
    print(f'Evidence: {evidence}', flush=True)
    log = {'started_utc': datetime.now(timezone.utc).isoformat(), 'python': sys.version,
           'mode': 'verify-only' if args.verify_only else ('stage-only' if args.stage_only else 'build-and-verify'),
           'roles': {}, 'ok': False}
    try:
        boot, sealing_key = None, None
        if args.bootloader_template or args.reuse_bootloader:
            boot, sealing_key = release_pair(args.bootloader_template, args.reuse_bootloader)
        log['packages'] = {p: metadata.version(p) for p in ('PyInstaller', 'pyinstaller-hooks-contrib',
                           'PyQt5', 'PyQt5-Qt5', 'PyQt5-sip', 'PyUSB', 'libusb-package', 'intelhex',
                           'Pillow')}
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
                    with ExitStack() as temporary:
                        build_env = env
                        freeze_dir = work / role
                        spec_args = [role]
                        if role == 'full':
                            # Full PyInstaller intermediates also contain the key.
                            private = Path(temporary.enter_context(tempfile.TemporaryDirectory(dir=work)))
                            (private / (SEAL_MODULE + '.py')).write_text(
                                sealing_module_source(sealing_key), encoding='ascii')
                            freeze_dir = private / 'freeze'
                            build_env = dict(env, PYINSTALLER_CONFIG_DIR=str(private / 'cache'))
                            spec_args.extend(['--seal-module-dir', private])
                        run([sys.executable, '-B', '-m', 'PyInstaller', '--noconfirm', '--distpath', exe.parent,
                             '--workpath', freeze_dir, HERE / 'writer.spec', '--', *spec_args],
                            work, build_env, evidence / f'{role}-build.log', 600)
                checksum = verify(role, exe, work, evidence, env, sealing_key)
                pending[name] = exe
                log['roles'][role] = {'verified_sha256': checksum}
            except Exception:
                log['roles'][role] = {'error': traceback.format_exc()}
                print(f'{role}: {log["roles"][role]["error"]}', file=sys.stderr)
        if len(pending) != len(roles):
            raise RuntimeError('One or more requested builds failed; release directory unchanged')
        if not args.verify_only and boot is not None:
            private_boot = work / 'dist' / BOOTLOADER_NAME
            private_boot.write_bytes(boot)
            print(f'Private paired bootloader: {private_boot}', flush=True)
            log['paired_bootloader'] = str(private_boot)
        if not args.verify_only and not args.stage_only:
            RELEASE.mkdir(parents=True, exist_ok=True)
            if boot is not None:
                released_boot = RELEASE / BOOTLOADER_NAME
                released_full = RELEASE / (NAMES['full'] + '.exe')
                if released_full.exists() and (
                    not released_boot.is_file() or released_boot.read_bytes() != boot
                ):
                    raise RuntimeError('A different pair is already published. Use --stage-only for the new pair.')
                if not released_full.exists():
                    private_boot.replace(released_boot)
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
