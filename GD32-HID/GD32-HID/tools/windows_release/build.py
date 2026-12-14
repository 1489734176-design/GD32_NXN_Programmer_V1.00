"""Fresh onefile builds, archive audit and offscreen startup before promotion."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback

from license_core import fleet_code, license_file, machine_code, read_license, read_public_key, verify_license
from release_policy import (BOOTLOADER_NAME, LICENSE_PUBLIC_MODULE, NAMES, REQUIRED, SEAL_MODULE,
                            check_factory_bootloader, license_module_source, sealing_module_source)

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
ROOT = TOOLS.parents[2]
RELEASE = {'full': ROOT / '工位私有/nx-writer-internal',
           'customer': ROOT / 'output/nx-unbound-image-release/customer',
           'commercial': ROOT / 'output/nx-writer-commercial'}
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


def _tampered_license(raw):
    prefix, payload, signature = raw.strip().split(b'.')
    other = b'B' if payload.startswith(b'A') else b'A'
    return b'.'.join((prefix, other + payload[1:], signature)) + b'\n'


def verify(role, exe, work, evidence, env, sealing_key, modulus, smoke_license, smoke_key, *, no_disk=False):
    from inspect_archive import inspect_exe

    archive = inspect_exe(exe, TOOLS, role, evidence / f'{role}-inventory.json', sealing_key,
                          modulus=modulus, smoke_license=smoke_license, smoke_key=smoke_key, no_disk=no_disk)
    save(evidence / f'{role}-archive.json', archive)
    cwd = work / (role + '-空目录')
    cwd.mkdir()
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

    def startup(deny=None):
        suffix = role + ('-' + deny if deny else '')
        receipt = evidence / f'{suffix}-runtime.json'
        flag = '--nx-frozen-smoke-locked' if deny else '--nx-frozen-smoke'
        try:
            run([exe, flag, receipt], cwd, smoke_env, evidence / f'{suffix}-startup.log', 90)
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f'{suffix}: frozen runtime failed; see {receipt}') from exc
        record = json.loads(receipt.read_bytes())
        if not (record['ok'] and Path(record['cwd']) == cwd and record['per_monitor_scaling']
                and Path(record['extraction_directory']).is_relative_to(Path(env['TEMP']))):
            raise RuntimeError(f'{suffix}: invalid frozen startup receipt')
        if deny and (record['window'] != 'LicenseActivation' or record['license_denial'] != deny):
            raise RuntimeError(f'{suffix}: commercial activation did not deny as expected')
        return record

    if role == 'commercial':
        from fleet_binding import fleet_file, store_fleet

        local = profile / 'Local'
        install = license_file(local)
        key_store = fleet_file(local)
        startup('fleet_missing')
        store_fleet(key_store, smoke_key)
        startup('missing')
        install.write_bytes(_tampered_license(smoke_license))
        startup('signature')
        install.write_bytes(smoke_license)
        store_fleet(key_store, hashlib.sha256(smoke_key).digest())
        startup('fleet')
        store_fleet(key_store, smoke_key)
    actual = startup()
    if not (actual['assets'] == archive['assets']
            and (role != 'full' or (actual.get('release_seal_loaded') is True
                                    and actual.get('usb_disk') == (not no_disk)))
            and (role != 'commercial' or actual.get('isolated_fleet') == fleet_code(smoke_key))):
        raise RuntimeError(f'{role}: invalid frozen startup receipt')
    return archive['exe_sha256']


def parse_args(argv=None):
    opts = argparse.ArgumentParser(description=__doc__)
    opts.add_argument('--role', choices=['both', *NAMES], default='both',
                      help='both = private full writer and unlicensed pull-only image client')
    opts.add_argument('--no-usb-disk', action='store_true',
                      help='Build the full writer without the maintenance disk module or button')
    mode = opts.add_mutually_exclusive_group()
    mode.add_argument('--verify-only', action='store_true')
    mode.add_argument('--stage-only', action='store_true')
    pair = opts.add_mutually_exclusive_group()
    pair.add_argument('--bootloader-template', type=Path, help='Create a new private full writer and bootloader pair')
    pair.add_argument('--reuse-bootloader', type=Path, help='Keep the key from a paired private bootloader')
    opts.add_argument('--license-public-key', type=Path, help='Commercial RSA-3072 public PEM only')
    opts.add_argument('--smoke-license', type=Path, help='.nxlic signed for this build PC and the synthetic smoke key')
    opts.add_argument('--smoke-fleet-key', type=Path, help='Synthetic 32-byte smoke fixture, never bundled')
    args = opts.parse_args(argv)
    roles = ['full', 'customer'] if args.role == 'both' else [args.role]
    if args.no_usb_disk and args.role != 'full':
        opts.error('--no-usb-disk requires --role full')
    if 'full' in roles:
        if args.verify_only and args.reuse_bootloader is None:
            opts.error('Verification of the full writer requires --reuse-bootloader')
        if args.bootloader_template is None and args.reuse_bootloader is None:
            opts.error('Building the full writer requires --bootloader-template or --reuse-bootloader')
    elif args.bootloader_template or args.reuse_bootloader:
        opts.error('Bootloader pairing arguments require the private full writer role')
    licensing = (args.license_public_key, args.smoke_license, args.smoke_fleet_key)
    if 'commercial' in roles and not all(licensing):
        opts.error('Commercial role requires --license-public-key, --smoke-license and --smoke-fleet-key')
    if 'commercial' not in roles and any(licensing):
        opts.error('Licensing arguments are only for the commercial writer')
    return args, roles


def main(argv=None):
    args, roles = parse_args(argv)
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
        modulus = smoke_license = smoke_key = None
        if args.bootloader_template or args.reuse_bootloader:
            boot, sealing_key = release_pair(args.bootloader_template, args.reuse_bootloader)
        if 'commercial' in roles:
            modulus = read_public_key(args.license_public_key)
            smoke_license = read_license(args.smoke_license)
            with args.smoke_fleet_key.open('rb') as stream:
                smoke_key = stream.read(33)
            verify_license(smoke_license, modulus, machine_code(), fleet_code(smoke_key))
        log['packages'] = {p: metadata.version(p) for p in ('PyInstaller', 'pyinstaller-hooks-contrib',
                           'PyQt5', 'PyQt5-Qt5', 'PyQt5-sip', 'PyUSB', 'libusb-package', 'intelhex',
                           'Pillow')}
        tmp = work / 'tmp'
        tmp.mkdir()
        env = os.environ.copy()
        env.update(TEMP=str(tmp), TMP=str(tmp), PYINSTALLER_CONFIG_DIR=str(work / 'cache'),
                   PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1', PYTHONUTF8='1',
                   PYINSTALLER_USB_HOOK_SKIP_PYUSB_DISCOVERY='1')
        for name in ('PYTHONPATH', 'PYTHONHOME', 'NX_PUBLISHER_BOOTLOADER'):
            env.pop(name, None)
        run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', HERE, '-v'], work, env,
            evidence / 'policy-tests.log', 90)
        pending = {}
        for role in roles:
            try:
                name = NAMES[role] + ('-NoDisk.exe' if args.no_usb_disk else '.exe')
                release_dir = RELEASE[role]
                if release_dir.resolve() != release_dir:
                    raise ValueError(f'{role}: release directory must not be redirected')
                exe = release_dir / name if args.verify_only else work / 'dist' / role / name
                if not args.verify_only:
                    required = REQUIRED[role] - {LICENSE_PUBLIC_MODULE}
                    missing = [m + '.py' for m in sorted(required)
                               if not any((base / (m + '.py')).is_file() for base in (TOOLS, HERE))]
                    if missing:
                        raise FileNotFoundError('Missing input source: ' + ', '.join(missing))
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
                            if args.no_usb_disk:
                                spec_args.append('--no-usb-disk')
                        elif role == 'commercial':
                            public = work / 'license-public'
                            public.mkdir()
                            (public / (LICENSE_PUBLIC_MODULE + '.py')).write_text(
                                license_module_source(modulus), encoding='ascii')
                            spec_args.extend(['--license-module-dir', public])
                        run([sys.executable, '-B', '-m', 'PyInstaller', '--noconfirm', '--distpath', exe.parent,
                             '--workpath', freeze_dir, HERE / 'writer.spec', '--', *spec_args],
                            work, build_env, evidence / f'{role}-build.log', 600)
                checksum = verify(role, exe, work, evidence, env, sealing_key, modulus, smoke_license, smoke_key,
                                  no_disk=args.no_usb_disk)
                pending[role] = exe
                log['roles'][role] = {'verified_sha256': checksum, 'exe': str(exe)}
            except Exception:
                log['roles'][role] = {'error': traceback.format_exc()}
                print(f'{role}: {log["roles"][role]["error"]}', file=sys.stderr)
        if len(pending) != len(roles):
            raise RuntimeError('One or more requested builds failed; release directories unchanged')
        if not args.verify_only and boot is not None:
            private_boot = pending['full'].with_name(BOOTLOADER_NAME)
            private_boot.write_bytes(boot)
            print(f'Internal only; private paired bootloader: {private_boot}', flush=True)
            log['paired_bootloader'] = str(private_boot)
        if not args.verify_only and not args.stage_only:
            if boot is not None:
                released_boot = RELEASE['full'] / BOOTLOADER_NAME
                released_full = RELEASE['full'] / (NAMES['full'] + '.exe')
                if released_boot.exists() or released_full.exists():
                    if not released_boot.is_file() or released_boot.read_bytes() != boot:
                        raise RuntimeError('A different internal pair exists. Use --stage-only for the new pair.')
                else:
                    RELEASE['full'].mkdir(parents=True, exist_ok=True)
                    private_boot.replace(released_boot)
            for role, exe in pending.items():
                RELEASE[role].mkdir(parents=True, exist_ok=True)
                destination = RELEASE[role] / exe.name
                exe.replace(destination)
                log['roles'][role]['exe'] = str(destination)
        for role, info in log['roles'].items():
            label = ' (INTERNAL ONLY)' if role == 'full' else ''
            print(f'Verified {role}{label}: {info["exe"]}', flush=True)
        log['ok'] = True
    except Exception:
        log['error'] = traceback.format_exc()
        print(log['error'], file=sys.stderr)
    finally:
        log['finished_utc'] = datetime.now(timezone.utc).isoformat()
        save(evidence / 'result.json', log)
    return 0 if log['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
