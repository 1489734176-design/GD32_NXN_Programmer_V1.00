#ifndef __RUN_H__
#define __RUN_H__

#include <stdint.h>

/* Only the debug bootloader may expose the authenticated maintenance disk. */
#ifndef NX_USB_DISK
#define NX_USB_DISK 0
#endif
#if NX_USB_DISK != 0 && NX_USB_DISK != 1
#error NX_USB_DISK must be 0 (factory) or 1 (debug)
#endif
#if NX_USB_DISK && (defined(NX_USB_AUTH_UPDATE) || defined(NX_RAW_BIN_UPDATE))
#error NX_USB_DISK requires the sealed bootloader; do not enable legacy update paths
#endif

typedef enum {
    BOOT_STOPPED, BOOT_APP, BOOT_MAINTENANCE_DISK
} boot_mode_t;

boot_mode_t start_up(void);
void run(void);

#endif

