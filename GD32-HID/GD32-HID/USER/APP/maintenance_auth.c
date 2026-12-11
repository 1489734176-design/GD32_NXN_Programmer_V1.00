/* Publisher-only maintenance disk and storage wipe authorization. Nothing in the filesystem
 * or backup domain is accepted as a credential. */
#include "maintenance_auth.h"
#include "main.h"
#include "quota_auth.h"
#include "secure_device.h"
#include "gd32f10x_fmc.h"
#include <string.h>

/* GD32F103RC: last two 2 KiB pages. Quota ends at 0x0803F000.
 * Keep the last accepted counter in the other page throughout rollover. */
#define LOG_START 0x0803F000UL
#define LOG_PAGE  2048U
#define LOG_END   (LOG_START + 2U * LOG_PAGE)
static uint8_t challenge[32], wipe_accepted;
static uint32_t generation, sequence, next_slot;
static TickType_t issued;
static volatile uint8_t outstanding;
static volatile uint32_t session;
static uint32_t issued_session;

static void wipe(void *ptr, unsigned n)
{
    volatile uint8_t *p = ptr;
    while(n--) *p++ = 0;
}

static uint32_t word(uint32_t address)
{
    return *(volatile const uint32_t *)address;
}

static uint8_t next_counter(void)
{
    uint32_t best = 0, bank = LOG_START, addr, n, inv;
    for(addr = LOG_START; addr < LOG_END; addr += 8U) {
        n = word(addr); inv = word(addr + 4U);
        if(n != 0xFFFFFFFFUL && n > best && inv == ~n) {
            best = n; bank = addr & ~(LOG_PAGE - 1U);
        }
    }
    if(best >= 0xFFFFFFFEUL) return 0;
    generation = best + 1U;
    for(addr = bank; addr < bank + LOG_PAGE; addr += 8U) {
        if(word(addr) == 0xFFFFFFFFUL && word(addr + 4U) == 0xFFFFFFFFUL) break;
    }
    next_slot = addr < bank + LOG_PAGE ? addr : (bank == LOG_START ? LOG_START + LOG_PAGE : LOG_START);
    return 1;
}

static uint8_t consume_counter(void)
{
    fmc_state_enum status = FMC_READY;
    taskENTER_CRITICAL();
    fmc_unlock();
    fmc_flag_clear(FMC_FLAG_BANK0_END);
    fmc_flag_clear(FMC_FLAG_BANK0_PGERR);
    fmc_flag_clear(FMC_FLAG_BANK0_WPERR);
    if(word(next_slot) != 0xFFFFFFFFUL || word(next_slot + 4U) != 0xFFFFFFFFUL)
        status = fmc_page_erase(next_slot); /* first slot of the older page */
    if(status == FMC_READY) status = fmc_word_program(next_slot, generation);
    if(status == FMC_READY) status = fmc_word_program(next_slot + 4U, ~generation);
    fmc_lock();
    taskEXIT_CRITICAL();
    return status == FMC_READY && word(next_slot) == generation && word(next_slot + 4U) == ~generation;
}

void maintenance_invalidate(void)
{
    outstanding = 0;
    ++session;
}

uint8_t maintenance_challenge(uint8_t nonce[32])
{
    uint32_t material[7], current = session;
    quota_sha256_ctx_t hash;
    outstanding = 0;
    wipe_accepted = 0;
    if(!secure_image_ready() || !next_counter()) return 0;
    burn_quota_device_id(material);
    issued = xTaskGetTickCount();
    material[3] = generation;
    material[4] = ++sequence;
    material[5] = issued;
    material[6] = DWT->CYCCNT;
    quota_sha256_init(&hash);
    quota_sha256_update(&hash, material, sizeof(material));
    quota_sha256_final(&hash, challenge);
    memcpy(nonce, challenge, sizeof(challenge));
    issued_session = current;
    outstanding = 1;
    return current == session;
}

/* Each action has its own HMAC domain, so a proof for one never authorizes another. */
static uint8_t authorize(const char *domain, uint32_t domain_len, const uint8_t proof[32])
{
    uint8_t key[32], tag[32], valid;
    quota_auth_ctx_t ctx;
    uint8_t active = outstanding;
    outstanding = 0; /* Every proof attempt consumes the pending challenge. */
    if(!active || session != issued_session ||
       (TickType_t)(xTaskGetTickCount() - issued) >= pdMS_TO_TICKS(10000U) || !secure_device_key(key)) return 0;
    quota_hmac_init(&ctx, key, sizeof(key)); wipe(key, sizeof(key));
    quota_auth_update(&ctx, domain, domain_len);
    quota_auth_update(&ctx, challenge, sizeof(challenge));
    quota_hmac_final(&ctx, tag); wipe(&ctx, sizeof(ctx));
    valid = quota_auth_equal(tag, proof, sizeof(tag)); wipe(tag, sizeof(tag));
    return valid && session == issued_session && consume_counter() && session == issued_session;
}

uint8_t maintenance_authorize(const uint8_t proof[32])
{
    static const char domain[] = "NX Writer maintenance disk v1";
    return authorize(domain, sizeof(domain) - 1U, proof);
}

uint8_t maintenance_authorize_wipe(const uint8_t proof[32])
{
    static const char domain[] = "NX Writer storage wipe v1";
    wipe_accepted = authorize(domain, sizeof(domain) - 1U, proof);
    return wipe_accepted;
}

const uint8_t *maintenance_wipe_receipt(void)
{
    /* Once accepted the USB service rejects further commands until reset.
     * The expected USB disconnect must not clear this public completion token. */
    return wipe_accepted ? challenge : NULL;
}
