"""Inspect the shipped PE, not PyInstaller's analysis manifest."""
import hashlib
import io
import json
from zipfile import ZipFile

import pefile
from PyInstaller.archive.readers import CArchiveReader

from release_policy import DLL, REQUIRED, SEAL_MODULE, check_names, project_assets, sealing_module_source


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inspect_exe(exe, tools, role, inventory, sealing_key=None):
    with pefile.PE(str(exe), fast_load=True) as pe:
        if pe.OPTIONAL_HEADER.Subsystem != 2:
            raise ValueError('Expected a windowed Windows GUI subsystem executable')
    pkg = CArchiveReader(str(exe))
    archive_names, modules, zip_names = set(), set(), set()
    assets = {p: digest((tools / p).read_bytes()) for p in project_assets(tools, role)}
    found, sources = {}, {}
    # Catch renamed and compiled-in private data without recording any key bytes.
    key_file = tools / '.remote_image_service' / 'publisher.key'
    auth_key = key_file.read_bytes().strip() if key_file.is_file() else None
    if role == 'full' and sealing_key is None:
        raise ValueError('Full archive verification requires the paired bootloader')
    seal_matches = False

    def inspect_bytes(name, data):
        if (data.startswith(b'SQLite format 3\0') or (auth_key and auth_key in data)
                or (sealing_key and sealing_key in data)):
            raise ValueError(f'Private payload in entry: {name}')

    for raw, (*_, kind) in pkg.toc.items():
        name = raw.replace('\\', '/')
        archive_names.add(name)
        if kind == 'z':
            pyz = pkg.open_embedded_archive(raw)
            for module in pyz.toc:
                modules.add(module)
                if module == SEAL_MODULE and role == 'full':
                    archived = pyz.extract(module)
                    expected = compile(sealing_module_source(sealing_key), archived.co_filename,
                                       'exec', dont_inherit=True)
                    if archived != expected or seal_matches:
                        raise ValueError('Frozen NX-Writer does not match its paired bootloader')
                    seal_matches = True
                    continue
                inspect_bytes(module, pyz.extract(module, raw=True) or b'')
                source = tools / (module + '.py')
                if not source.exists():
                    source = tools / 'windows_release' / (module + '.py')
                if source.is_file():
                    archived = pyz.extract(module)
                    text = source.read_bytes()
                    if compile(text, archived.co_filename, 'exec', dont_inherit=True) != archived:
                        raise ValueError(f'Frozen code no longer matches workspace: {source.name}')
                    sources[source.name] = digest(text)
            continue
        data = pkg.extract(raw)
        inspect_bytes(name, data)
        if name in assets or name == DLL:
            found[name] = digest(data)
        if name.lower().endswith('.zip'):
            with ZipFile(io.BytesIO(data)) as base:
                for member in base.namelist():
                    zip_names.add(member)
                    inspect_bytes(member, base.read(member))
    inventory.write_text(json.dumps({'carchive': sorted(archive_names), 'pyz': sorted(modules),
                                     'zip_members': sorted(zip_names)}, indent=2), encoding='utf-8')
    check_names(archive_names | modules | zip_names, role)
    dll_source = tools / '.venv/Lib/site-packages' / DLL
    if found != {**assets, DLL: digest(dll_source.read_bytes())}:
        raise ValueError('Archived project assets or native USB DLL differ from source')
    required = REQUIRED[role] | {'usb.backend.libusb1', 'libusb_package'}
    if not required <= modules:
        raise ValueError(f'Missing required Python modules: {sorted(required - modules)}')
    if role == 'full' and not seal_matches:
        raise ValueError('Missing sealing key in frozen NX-Writer')
    for plugin in ('qwindows.dll', 'qoffscreen.dll'):
        if not any(p.lower().endswith('/platforms/' + plugin) for p in archive_names):
            raise ValueError(f'Missing bundled Qt platform plugin: {plugin}')
    return {'exe_sha256': digest(exe.read_bytes()), 'bytes': exe.stat().st_size,
            'pe_subsystem': 'WINDOWS_GUI', 'carchive_entries': len(archive_names),
            'pyz_modules': len(modules), 'zip_members': len(zip_names), 'assets': assets,
            'usb_dll_sha256': found[DLL], 'compared_live_key': bool(auth_key),
            'paired_bootloader_verified': seal_matches, 'project_sources': sources}
