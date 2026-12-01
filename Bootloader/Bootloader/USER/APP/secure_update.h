#ifndef SECURE_UPDATE_H
#define SECURE_UPDATE_H

#include <stdint.h>

#define SECURE_UPDATE_KEY_ADDRESS     0x0800BF40UL
#define SECURE_UPDATE_KEY_RECORD_SIZE 64U
#define SECURE_UPDATE_STATE_ADDRESS   0x0803D800UL

typedef enum {
    SECURE_UPDATE_OK = 0,
    SECURE_UPDATE_MISSING,
    SECURE_UPDATE_INVALID,
    SECURE_UPDATE_IO_ERROR,
    SECURE_UPDATE_FLASH_ERROR
} secure_update_result_t;

uint8_t secure_update_available(void);
uint8_t secure_update_pending(void);
/* Apply the package on a mounted drive 0 with USB storage disconnected. */
secure_update_result_t secure_update_apply(void);

#endif
