"""Build-time allowlist and archive policy. No local service state is read."""
from pathlib import Path, PurePosixPath
import re

NAMES = {'full': 'NX-Writer', 'customer': 'NX-Image-Client'}
BOOTLOADER_NAME = 'NX-Bootloader.bin'
SEAL_MODULE = '_nx_release_seal'
CUSTOMER_EXCLUDES = ('daplink_manager', 'full_writer', 'remote_image_server',
                     'remote_image_client', 'remote_image_dialog', 'publisher_seal',
                     'publisher_secret', SEAL_MODULE)
REQUIRED = {'full': {'full_writer', 'remote_image_server', 'remote_image_client', 'daplink_manager',
                     'publisher_seal', 'publisher_secret'},
            'customer': {'customer_writer', 'image_reader', 'probe_device', 'sealed_image'}}
DLL = 'libusb_package/libusb-1.0.dll'


def project_assets(root, role):
    root = Path(root).resolve()
    names = ['nxn_brand.png']
    if role == 'full':
        algos = sorted((root / 'algorithms').glob('*.bin'))
        if not algos:
            raise ValueError('Missing algorithms/*.bin')
        names.extend(['chip_config.json', *(p.relative_to(root).as_posix() for p in algos)])
    for name in names:
        path = root / name
        if not path.is_file() or path.resolve() != path or not path.stat().st_size:
            raise ValueError(f'Missing, empty, or redirected asset: {name}')
    return names


def check_names(names, role):
    for name in names:
        path = PurePosixPath(name.replace('\\', '/').lower())
        if role == 'customer' and (path.name == 'chip_config.json' or 'algorithms' in path.parts):
            raise ValueError(f'Full-only asset in customer bundle: {name}')
        if ('.remote_image_service' in path.parts or path.name.startswith('.env')
                or re.fullmatch(r'nx-bootloader(?:-fleet|-template)?\.bin', path.name)
                or re.search(r'\.(key|pem|p12|pfx|db|sqlite3?)(-(wal|shm|journal))?$', path.name)):
            raise ValueError(f'Private data in bundle: {name}')
        if role == 'customer' and any(component in CUSTOMER_EXCLUDES for part in path.parts
                                      for component in part.split('.')):
            raise ValueError(f'Forbidden customer module: {name}')


def sealing_module_source(key):
    return f'SEALING_KEY = {key!r}\n'
