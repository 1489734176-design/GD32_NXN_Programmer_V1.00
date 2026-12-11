#ifndef NX_MAINTENANCE_AUTH_H
#define NX_MAINTENANCE_AUTH_H
#include <stdint.h>

/* Called from the serialized file service, except invalidate on USB reset. */
uint8_t maintenance_challenge(uint8_t nonce[32]);
uint8_t maintenance_authorize(const uint8_t proof[32]);
/* Storage wipe; same challenge and counter, separate HMAC domain. */
uint8_t maintenance_authorize_wipe(const uint8_t proof[32]);
/* Public nonce of the accepted wipe, valid until reset/the next challenge. */
const uint8_t *maintenance_wipe_receipt(void);
void maintenance_invalidate(void);
#endif
