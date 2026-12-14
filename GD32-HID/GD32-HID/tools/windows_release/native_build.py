"""Compile the desktop protocol modules and create one authenticated resource bundle."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import secrets
import subprocess
import sys

from release_policy import native_modules, project_assets
from writer_resources import pack_resources, unpack_resources


def resource_files(tools, role, sealing_key):
    if role not in ('full', 'nodisk', 'commercial') or (role == 'commercial') != (sealing_key is None):
        raise ValueError('Unexpected key material for this edition')
    files = {name: (tools / name).read_bytes() for name in project_assets(tools, role)
             if name != 'nxn_brand.png'}
    if sealing_key is not None:
        if len(sealing_key) != 32 or len(set(sealing_key)) < 2:
            raise ValueError('Invalid pairing material')
        files['fleet'] = sealing_key
    return files


def prepare(tools, private, role, sealing_key, env):
    files = resource_files(tools, role, sealing_key)
    # Each build must be able to open its own assets. This seed is unique
    # per executable and unrelated to the fleet key. Never ship the build tree.
    seed = secrets.token_bytes(32)
    context = b'NX Writer resources v1/' + role.encode('ascii')
    key = hashlib.sha256(context + seed).digest()
    packed = pack_resources(files, key, role)
    if unpack_resources(packed, key, role) != files:
        raise ValueError('Resource round trip failed')
    (private / 'nx.assets').write_bytes(packed)
    (private / '_nx_asset_key.py').write_text(
        f'import hashlib\nEDITION = {role!r}\ndef resource_key():\n    return hashlib.sha256({context!r} + bytes({tuple(seed)!r})).digest()\n',
        encoding='ascii')
    base = Path(sys.base_prefix)
    compiler_env = dict(env, ZIG_GLOBAL_CACHE_DIR=str(private / 'zig-cache'),
                        ZIG_LOCAL_CACHE_DIR=str(private / 'zig-local'))

    def compile_one(name):
        source = name + '.py'
        if name != '_nx_asset_key':
            (private / source).write_bytes((tools / source).read_bytes())
        flags = dict(cwd=private, env=compiler_env, check=True, timeout=300,
                     creationflags=subprocess.CREATE_NO_WINDOW)
        subprocess.run([sys.executable, '-B', '-m', 'cython', '-3', '--no-docstrings',
                        '-X', 'annotation_typing=False', source], **flags)
        output = name + '.pyd'
        subprocess.run([sys.executable, '-B', '-m', 'ziglang', 'cc', '-shared', '-O2', '-s',
                        '-I' + str(base / 'include'), name + '.c', base / 'libs/python312.lib',
                        '-o', output], **flags)
        return output, hashlib.sha256((private / output).read_bytes()).hexdigest()

    with ThreadPoolExecutor(max_workers=4) as pool:
        result = dict(pool.map(compile_one, sorted(native_modules(role))))
    result['nx.assets'] = hashlib.sha256(packed).hexdigest()
    return result
