# No host USB enumeration/library autodiscovery during Analysis. The only native
# backend comes from the wheel handled by hook-libusb_package.py.
hiddenimports = ['usb.backend.libusb1', 'glob']
