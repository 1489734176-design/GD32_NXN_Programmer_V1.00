# libusb_package.get_library_path() uses package-relative importlib resources.
from PyInstaller.utils.hooks import collect_dynamic_libs

binaries = collect_dynamic_libs('libusb_package')
