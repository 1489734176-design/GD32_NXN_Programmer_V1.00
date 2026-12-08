# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import argparse
import sys

here = Path(SPECPATH)
tools = here.parent
sys.path.insert(0, str(here))
from release_policy import CUSTOMER_EXCLUDES, NAMES, SEAL_MODULE, check_names, project_assets

parser = argparse.ArgumentParser()
parser.add_argument('role', choices=NAMES)
parser.add_argument('--seal-module-dir', type=Path)
args = parser.parse_args()
role = args.role
search_paths = [str(tools), str(here)]
if role == 'full':
    if args.seal_module_dir is None or not (args.seal_module_dir / (SEAL_MODULE + '.py')).is_file():
        parser.error('The full build requires its generated sealing module')
    search_paths.insert(0, str(args.seal_module_dir))
elif args.seal_module_dir is not None:
    parser.error('The customer build must not receive a sealing module')
assets = project_assets(tools, role)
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
    [str(here / (role + '_entry.py'))], pathex=search_paths,
    datas=[(str(tools / name), str(Path(name).parent)) for name in assets],
    hookspath=[str(here / 'hooks')],
    excludes=list(CUSTOMER_EXCLUDES) if role == 'customer' else [],
)
# Check original paths as well as final names: renaming private files is not an escape.
for dest, src, _ in [*analysis.datas, *analysis.binaries]:
    path = Path(src).resolve()
    if path.is_relative_to(tools) and not path.is_relative_to(tools / '.venv'):
        if path.relative_to(tools).as_posix() not in assets:
            raise ValueError(f'Unexpected project data: {path.name}')
check_names([name for name, *_ in [*analysis.pure, *analysis.datas, *analysis.binaries]], role)
exe = EXE(PYZ(analysis.pure), analysis.scripts, analysis.binaries, analysis.datas, [],
          name=NAMES[role], console=False, upx=False, disable_windowed_traceback=False)
