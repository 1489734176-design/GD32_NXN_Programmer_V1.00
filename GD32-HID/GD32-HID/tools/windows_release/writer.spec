# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import argparse
import sys

here = Path(SPECPATH)
tools = here.parent
sys.path.insert(0, str(here))
from release_policy import (LICENSE_PUBLIC_MODULE, NAMES, check_names,
                            entry_module, excluded_modules, native_modules)

parser = argparse.ArgumentParser()
parser.add_argument('role', choices=NAMES)
parser.add_argument('--protected-dir', type=Path)
parser.add_argument('--license-module-dir', type=Path)
args = parser.parse_args()
role = args.role
spec_material = {'commercial': (args.license_module_dir, LICENSE_PUBLIC_MODULE)}
if ((role == 'customer') != (args.protected_dir is None) or
        role != 'commercial' and args.license_module_dir is not None):
    parser.error('Key material was supplied for the wrong release role')
search_paths = [str(tools), str(here)]
if role in spec_material:
    module_dir, module = spec_material[role]
    if module_dir is None or not (module_dir / (module + '.py')).is_file():
        parser.error(f'The {role} build requires its generated {module} module')
    search_paths.insert(0, str(module_dir))
assets = ['nxn_brand.png']
native = native_modules(role)
data = [(str(tools / 'nxn_brand.png'), '.')]
if native:
    data.append((str(args.protected_dir / 'nx.assets'), '.'))
# Qt 5.15.2's QLibraryInfo can replace non-Latin characters in the prefix
# with '?'. Rebase its wheel-relative locations before the Qt module hooks run.
from PyInstaller.utils.hooks.qt import pyqt5_library_info as qt

prefix = Path(qt.location['PrefixPath'])
correct = qt.package_location / 'Qt5'
if not prefix.is_dir() and '?' in str(prefix) and (correct / 'plugins/platforms/qwindows.dll').is_file():
    for key, value in qt.location.items():
        if value and Path(value).is_relative_to(prefix):
            qt.location[key] = str(correct / Path(value).relative_to(prefix))
    qt.qt_inside_package = True
    qt.qt_lib_dir = correct / 'bin'
analysis = Analysis(
    [str(here / (entry_module(role) + '.py'))], pathex=search_paths,
    datas=data,
    hiddenimports=sorted(native - {'_nx_asset_key'}),
    hookspath=[str(here / 'hooks')],
    excludes=list(excluded_modules(role)),
)
# Discover dependencies from source, then ship only the compiled extensions.
analysis.pure = [entry for entry in analysis.pure if entry[0] not in native]
for name in sorted(native):
    binary = args.protected_dir / (name + '.pyd')
    if not binary.is_file():
        raise ValueError(f'Missing extension: {name}')
    analysis.binaries.append((binary.name, str(binary), 'BINARY'))
# Check original paths as well as final names: renaming private files is not an escape.
for dest, src, _ in [*analysis.datas, *analysis.binaries]:
    path = Path(src).resolve()
    if path.is_relative_to(tools) and not path.is_relative_to(tools / '.venv'):
        if path.relative_to(tools).as_posix() not in assets:
            raise ValueError(f'Unexpected project data: {path.name}')
check_names([name for name, *_ in [*analysis.scripts, *analysis.pure, *analysis.datas, *analysis.binaries]], role)
exe = EXE(PYZ(analysis.pure), analysis.scripts, analysis.binaries, analysis.datas, [],
          name=NAMES[role], manifest=str(here / 'writer.manifest'),
          console=False, upx=False, disable_windowed_traceback=False)
