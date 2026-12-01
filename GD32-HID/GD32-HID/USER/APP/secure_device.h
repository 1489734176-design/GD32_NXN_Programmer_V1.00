#ifndef SECURE_DEVICE_H
#define SECURE_DEVICE_H

#include <stdint.h>

#define SECURE_DEVICE_KEY_SIZE 32U

/* Success requires a valid factory record, internal read protection and an
 * offline build. */
uint8_t secure_image_ready(void);
/* On failure, a supplied output buffer is zeroed. */
uint8_t secure_device_key(uint8_t out[SECURE_DEVICE_KEY_SIZE]);

#endif
