#ifndef SEALED_UPDATE_H
#define SEALED_UPDATE_H

#include <stdint.h>

/* Sealed programmer firmware written by NX Writer (USB command or USB disk). */
#define SEALED_UPDATE_PATH          "0:/update/DAPlink.nxu"
#define SEALED_UPDATE_RESULT_PATH   "0:/update/result.txt"
/* A programmed word here means an apply stopped after it started erasing. */
#define SEALED_UPDATE_STATE_ADDRESS 0x0803D800UL

typedef enum {
    SEALED_UPDATE_OK = 0,
    SEALED_UPDATE_MISSING,      /* no package on drive 0 */
    SEALED_UPDATE_NO_KEY,       /* image key record invalid or read protection off */
    SEALED_UPDATE_INVALID,      /* header, length, tag or vector table rejected */
    SEALED_UPDATE_IO_ERROR,
    SEALED_UPDATE_FLASH_ERROR,
    SEALED_UPDATE_RDP_OFF = 6,
    SEALED_UPDATE_BAD_OPTIONS,
    SEALED_UPDATE_BAD_RECORD
} sealed_update_result_t;

/* phase 0 authenticates the whole package, phase 1 writes the application. */
typedef void (*sealed_update_progress_t)(uint8_t phase, uint32_t done, uint32_t total);

uint8_t sealed_update_pending(void);
/* Apply the package on mounted drive 0 with USB storage disconnected. Nothing
 * is erased unless every block authenticates. checksum receives the SUM32 of
 * the authenticated plaintext (the 烧录码) once the first pass succeeds. */
sealed_update_result_t sealed_update_apply(uint32_t *checksum, sealed_update_progress_t progress);
/* Remove a package that can never be applied, then write the result file the
 * host reads back after the application restarts. */
void sealed_update_finish(sealed_update_result_t result, uint32_t checksum);

#endif
