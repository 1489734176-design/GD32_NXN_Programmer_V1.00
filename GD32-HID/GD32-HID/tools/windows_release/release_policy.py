"""Build-time allowlist and archive policy. No local service state is read."""
from pathlib import Path, PurePosixPath
import re
from zipfile import ZIP_DEFLATED, ZipFile

NAMES = {'full': 'NX-Writer', 'customer': 'NX-Image-Client', 'commercial': 'NX-Writer', 'nodisk': 'NX-Writer-NoDisk'}
BOOTLOADER_NAME = 'NX-Bootloader.bin'
SEAL_MODULE = '_nx_release_seal'
LICENSE_PUBLIC_MODULE = '_nx_license_public'
COMMON_EXCLUDES = ('issue_license', SEAL_MODULE)
CUSTOMER_EXCLUDES = ('daplink_manager', 'full_writer', 'remote_image_server',
                     'remote_image_client', 'remote_image_dialog', 'firmware_upload_dialog',
                     'publisher_disk', 'publisher_wipe', 'publisher_seal', 'publisher_secret', SEAL_MODULE)
LICENSE_MODULES = ('license_activation', 'license_core', 'fleet_binding', LICENSE_PUBLIC_MODULE)
COMMERCIAL_EXCLUDES = tuple(m for m in CUSTOMER_EXCLUDES if m not in {
    'daplink_manager', 'publisher_seal', 'publisher_secret', 'publisher_disk'
}) + ('customer_writer', 'customer_entry', 'full_entry')
NATIVE = {'writer_resources', 'publisher_secret', 'probe_device', 'publisher_seal',
          'remote_image_device', 'sealed_image', 'opt_config', 'local_program', 'image_tool', 'remote_image'}


WRITERS = ('full', 'nodisk')


def entry_module(role):
    return 'full_entry' if role in WRITERS else role + '_entry'


def native_modules(role):
    if role == 'customer':
        return set()
    modules = NATIVE | {'_nx_asset_key'}
    if role in WRITERS:
        modules.update(('publisher_wipe', 'remote_image_client'))
    if role == 'full':
        modules.add('publisher_disk')
    return modules


WRITER_REQUIRED = {'full_writer', 'remote_image_server', 'remote_image_client', 'remote_image_dialog',
                   'daplink_manager', 'publisher_seal', 'publisher_secret',
                   'firmware_package', 'publisher_wipe'}
REQUIRED = {'full': WRITER_REQUIRED | {'publisher_disk', 'firmware_upload_dialog'},
            'nodisk': WRITER_REQUIRED,
            'customer': {'customer_writer', 'image_reader', 'probe_device', 'sealed_image',
                         'firmware_upgrade', 'firmware_package'},
            'commercial': {'daplink_manager', 'local_program', 'remote_image_device', 'probe_device',
                           'sealed_image', 'publisher_seal', 'publisher_secret', *LICENSE_MODULES}}


def excluded_modules(role):
    writer = (*LICENSE_MODULES, 'commercial_entry', 'customer_entry', 'customer_writer')
    per_role = {'full': writer,
                'nodisk': (*writer, 'publisher_disk', 'firmware_upload_dialog'),
                'customer': (*CUSTOMER_EXCLUDES, *LICENSE_MODULES, 'commercial_entry', 'full_entry',
                             'writer_resources', '_nx_asset_key'),
                'commercial': (*COMMERCIAL_EXCLUDES, 'publisher_disk')}
    return COMMON_EXCLUDES + per_role[role]


DLL = 'libusb_package/libusb-1.0.dll'
SERVER_FILES = (
    'firmware_package.py', 'image_reader.py', 'image_tool.py', 'nx-image-server.service',
    'remote_image.py', 'remote_image_client.py', 'remote_image_server.py',
    'run_remote_image_server.bat', 'run_remote_image_server.sh', 'sealed_image.py',
    '镜像服务部署.md', '烧录器出厂配置.md',
)


def write_server_bundle(tools, destination):
    # Explicit public files only: never collect the tools directory recursively.
    with ZipFile(destination, 'w', compression=ZIP_DEFLATED) as archive:
        for name in SERVER_FILES:
            archive.write(tools / name, name)


def check_factory_bootloader(code):
    """Inspect the compiled code area, not the key record or project defines."""
    for marker in (b'NXBL-SEALED-UPD1\0', b'0:/update/DAPlink.nxu\0', b'0:/update/result.txt\0'):
        if marker not in code:
            raise ValueError(f'Factory bootloader missing sealed-update support: {marker!r}')
    for forbidden in (b'NXBL-PRIVATE-MSC1\0', b'0:/update/DAPlink.bin\0', b'NXBL-USB-UPD1\0'):
        if forbidden in code:
            raise ValueError(f'Factory bootloader contains a maintenance disk or legacy update path: {forbidden!r}')


def project_assets(root, role):
    root = Path(root).resolve()
    names = ['nxn_brand.png']
    if role in WRITERS or role == 'commercial':
        algos = sorted((root / 'algorithms').glob('*.bin'))
        if not algos:
            raise ValueError('Missing algorithms/*.bin')
        names.extend(['chip_config.json', *(p.relative_to(root).as_posix() for p in algos)])
    if role in WRITERS:
        names.append('boot_logo.bin')
    for name in names:
        path = root / name
        if not path.is_file() or path.resolve() != path or not path.stat().st_size:
            raise ValueError(f'Missing, empty, or redirected asset: {name}')
    return names


def check_names(names, role):
    excluded = excluded_modules(role)
    for name in names:
        path = PurePosixPath(name.replace('\\', '/').lower())
        if (path.name in ('boot_logo.bin', 'chip_config.json') or 'algorithms' in path.parts
                or role == 'customer' and path.name == 'nx.assets'):
            raise ValueError(f'Unapproved project asset for {role}: {name}')
        if ('.remote_image_service' in path.parts or path.name.startswith('.env')
                or re.fullmatch(r'nx-bootloader(?:-[\w-]+)?\.bin', path.name)
                or path.name in ('daplink.bin', 'daplink-usbdisk.bin')
                or re.search(r'\.(key|pem|p12|pfx|nxlic|dpapi|db|sqlite3?)(-(wal|shm|journal))?$', path.name)):
            raise ValueError(f'Private data in bundle: {name}')
        if any(component in excluded for part in path.parts for component in part.split('.')):
            raise ValueError(f'Forbidden {role} module: {name}')


def license_module_source(modulus):
    return f'RSA_MODULUS = {modulus!r}\n'
