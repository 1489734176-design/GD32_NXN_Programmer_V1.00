"""Build-time allowlist and archive policy. No local service state is read."""
from pathlib import Path, PurePosixPath
import re
from zipfile import ZIP_DEFLATED, ZipFile

NAMES = {'full': 'NX-Writer', 'customer': 'NX-Image-Client'}
BOOTLOADER_NAME = 'NX-Bootloader.bin'
SEAL_MODULE = '_nx_release_seal'
CUSTOMER_EXCLUDES = ('daplink_manager', 'full_writer', 'remote_image_server',
                     'remote_image_client', 'remote_image_dialog', 'firmware_upload_dialog',
                     'publisher_disk', 'publisher_wipe', 'publisher_seal', 'publisher_secret', SEAL_MODULE)
REQUIRED = {'full': {'full_writer', 'remote_image_server', 'remote_image_client', 'daplink_manager',
                     'publisher_seal', 'publisher_secret', 'firmware_upload_dialog',
                     'firmware_package', 'publisher_disk', 'publisher_wipe'},
            'customer': {'customer_writer', 'image_reader', 'probe_device', 'sealed_image',
                         'firmware_upgrade', 'firmware_package'}}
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
    if role == 'full':
        algos = sorted((root / 'algorithms').glob('*.bin'))
        if not algos:
            raise ValueError('Missing algorithms/*.bin')
        names.extend(['chip_config.json', 'boot_logo.bin', *(p.relative_to(root).as_posix() for p in algos)])
    for name in names:
        path = root / name
        if not path.is_file() or path.resolve() != path or not path.stat().st_size:
            raise ValueError(f'Missing, empty, or redirected asset: {name}')
    return names


def check_names(names, role):
    for name in names:
        path = PurePosixPath(name.replace('\\', '/').lower())
        if role == 'customer' and (path.name in ('chip_config.json', 'boot_logo.bin') or 'algorithms' in path.parts):
            raise ValueError(f'Full-only asset in customer bundle: {name}')
        if ('.remote_image_service' in path.parts or path.name.startswith('.env')
                or re.fullmatch(r'nx-bootloader(?:-[\w-]+)?\.bin', path.name)
                or path.name in ('daplink.bin', 'daplink-usbdisk.bin')
                or re.search(r'\.(key|pem|p12|pfx|db|sqlite3?)(-(wal|shm|journal))?$', path.name)):
            raise ValueError(f'Private data in bundle: {name}')
        if role == 'customer' and any(component in CUSTOMER_EXCLUDES for part in path.parts
                                      for component in part.split('.')):
            raise ValueError(f'Forbidden customer module: {name}')


def sealing_module_source(key):
    return f'SEALING_KEY = {key!r}\n'
