"""Inspect the shipped PE, not PyInstaller's analysis manifest."""
import hashlib
import io
import json
import marshal
import re
from xml.etree import ElementTree
from zipfile import ZipFile

import pefile
from PyInstaller.archive.readers import CArchiveReader
from PyInstaller.utils.win32.winmanifest import read_manifest_from_executable

from release_policy import (DLL, LICENSE_PUBLIC_MODULE, REQUIRED, check_names,
                            WRITERS, entry_module, license_module_source, project_assets, native_modules)

from license_core import public_fingerprint


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inspect_exe(exe, tools, role, inventory, sealing_key=None, *, modulus=None, smoke_license=None,
                smoke_key=None, native_hashes=None):
    with pefile.PE(str(exe), fast_load=True) as pe:
        if pe.OPTIONAL_HEADER.Subsystem != 2:
            raise ValueError('Expected a windowed Windows GUI subsystem executable')
    manifest = ElementTree.fromstring(read_manifest_from_executable(str(exe)))
    awareness = manifest.findtext('.//{http://schemas.microsoft.com/SMI/2016/WindowsSettings}dpiAwareness')
    if awareness != 'PerMonitorV2,PerMonitor':
        raise ValueError(f'Frozen Windows DPI policy is missing or incorrect: {awareness!r}')
    pkg = CArchiveReader(str(exe))
    archive_names, modules, zip_names = set(), set(), set()
    assets = {p: digest((tools / p).read_bytes()) for p in project_assets(tools, role)}
    found, sources = {}, {}
    # Catch renamed and compiled-in private data without recording any key bytes.
    key_file = tools / '.remote_image_service' / 'publisher.key'
    auth_key = key_file.read_bytes().strip() if key_file.is_file() else None
    native = native_modules(role)
    expected = {m + '.pyd' for m in native} | ({'nx.assets'} if native else set())
    protected = {}
    if role in WRITERS and sealing_key is None:
        raise ValueError('Full archive verification requires the paired bootloader')
    if role == 'commercial' and modulus is None:
        raise ValueError('Commercial archive verification requires the release public key')
    public_matches = entry_matches = False
    forbidden_values = tuple(x for x in (auth_key, sealing_key, smoke_license, smoke_key) if x)
    forbidden_values += tuple((tools / name).read_bytes() for name in assets if name != 'nxn_brand.png')

    # Qt/OpenSSL code can legitimately contain the delimiter string. Look for
    # actual encoded PEM content, not a parser's human-readable delimiter.
    private_pem = re.compile(rb'-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----\r?\n'
                             rb'(?:[A-Za-z-]+:[^\n]{1,150}\n){0,2}\s*[A-Za-z0-9+/=]{32,}')

    def inspect_bytes(name, data):
        if (data.startswith(b'SQLite format 3\0') or private_pem.search(data)
                or len(data) == 0xc000 and data[0xbf80:0xbf88] == b'NXFLEET1'
                or any(value in data for value in forbidden_values)):
            raise ValueError(f'Private payload in entry: {name}')

    for raw, (*_, kind) in pkg.toc.items():
        name = raw.replace('\\', '/')
        archive_names.add(name)
        if kind == 'z':
            pyz = pkg.open_embedded_archive(raw)
            for module in pyz.toc:
                modules.add(module)
                if module in native:
                    raise ValueError(f'Uncompiled protected module: {module}')
                if module == LICENSE_PUBLIC_MODULE and role == 'commercial':
                    archived = pyz.extract(module)
                    expected_license = compile(license_module_source(modulus), archived.co_filename,
                                               'exec', dont_inherit=True)
                    if archived != expected_license or public_matches:
                        raise ValueError('Frozen commercial trust key differs from the specified public key')
                    public_matches = True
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
        if name in expected:
            if not data.startswith(b'NXASSET1' if name == 'nx.assets' else b'MZ'):
                raise ValueError(f'Incorrect protected entry type: {name}')
            protected[name] = digest(data)
        if kind == 's' and name == entry_module(role):
            source = tools / 'windows_release' / (name + '.py')
            text = source.read_bytes()
            archived = marshal.loads(data)
            if compile(text, archived.co_filename, 'exec', dont_inherit=True) != archived or entry_matches:
                raise ValueError(f'Frozen entrypoint differs from workspace: {source.name}')
            sources[source.name] = digest(text)
            entry_matches = True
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
    if found != {'nxn_brand.png': assets['nxn_brand.png'], DLL: digest(dll_source.read_bytes())}:
        raise ValueError('Archived project assets or native USB DLL differ from source')
    if set(protected) != expected or (native_hashes is not None and protected != native_hashes):
        raise ValueError('Missing or changed native modules or protected assets')
    required = REQUIRED[role] | {'usb.backend.libusb1', 'libusb_package'}
    if not required <= modules | native:
        raise ValueError(f'Missing required modules: {sorted(required - modules - native)}')
    if role == 'commercial' and not public_matches:
        raise ValueError('Missing public trust key in frozen commercial writer')
    if not entry_matches:
        raise ValueError(f'Missing verified {role} entrypoint')
    for plugin in ('qwindows.dll', 'qoffscreen.dll'):
        if not any(p.lower().endswith('/platforms/' + plugin) for p in archive_names):
            raise ValueError(f'Missing bundled Qt platform plugin: {plugin}')
    return {'exe_sha256': digest(exe.read_bytes()), 'bytes': exe.stat().st_size,
            'pe_subsystem': 'WINDOWS_GUI', 'dpi_awareness': awareness, 'carchive_entries': len(archive_names),
            'pyz_modules': len(modules), 'zip_members': len(zip_names), 'assets': assets,
            'usb_dll_sha256': found[DLL], 'compared_live_key': bool(auth_key),
            'protected_entries': protected, 'entrypoint_verified': entry_matches,
            'license_public_sha256': public_fingerprint(modulus) if public_matches else None,
            'project_sources': sources}
