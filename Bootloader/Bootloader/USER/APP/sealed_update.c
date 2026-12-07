#include "sealed_update.h"

#include <stdio.h>
#include <string.h>
#include "ff.h"
#include "gd32f10x_fmc.h"
#include "quota_auth.h"

#define APP_ADDRESS      0x0800C000UL
#define APP_MAX_SIZE     0x00030000UL
#define FLASH_PAGE_SIZE  2048U
#define BLOCK_SIZE       512U
#define STREAM_SIZE      64U
#define KEY_SIZE         32U
#define REVISION_SIZE    16U
/* NXS4 header: magic[4] revision[16] slot[1] role[1] length[4]. */
#define HEADER_SIZE      26U
#define REVISION_OFFSET  4U
#define SLOT_OFFSET      20U
#define ROLE_OFFSET      21U
#define LENGTH_OFFSET    22U
/* Firmware packages use their own slot and role, so their keys differ from images. */
#define FIRMWARE_SLOT    0xFEU
#define FIRMWARE_ROLE    4U

/* Image key record, same layout and rules as USER/APP/secure_device.c. */
#define FLEET_RECORD_ADDR 0x0800BF80UL
#define FLEET_RECORD_SIZE 128U
#define FLEET_KEY_OFFSET  8U
#define FLEET_CRC_OFFSET  (FLEET_KEY_OFFSET + KEY_SIZE + 32U)

/* The application and host tools look for this text to detect sealed update support. */
static const char marker[] = "NXBL-SEALED-UPD1";

static FIL update_file;
static quota_auth_ctx_t hmac;
static uint8_t header[HEADER_SIZE];
static uint8_t enc_key[32];
static uint8_t mac_key[32];
static uint8_t page[FLASH_PAGE_SIZE];

static void clear_bytes(void *data, uint32_t length)
{
    volatile uint8_t *p = (volatile uint8_t *)data;
    while (length--)
        *p++ = 0;
}

static uint32_t load_le32(const uint8_t *bytes)
{
    return (uint32_t)bytes[0] | ((uint32_t)bytes[1] << 8) |
           ((uint32_t)bytes[2] << 16) | ((uint32_t)bytes[3] << 24);
}

static uint32_t record_crc(const volatile uint8_t *bytes, uint32_t length)
{
    uint32_t crc = 0xFFFFFFFFUL;
    uint32_t bit;

    while (length-- != 0U) {
        crc ^= *bytes++;
        for (bit = 0; bit < 8U; ++bit)
            crc = (crc >> 1) ^ ((crc & 1U) ? 0xEDB88320UL : 0U);
    }
    return ~crc;
}

/* The key is used only while read protection hides it, as in the application. */
static sealed_update_result_t read_fleet_key(uint8_t key[KEY_SIZE])
{
    static const uint8_t magic[FLEET_KEY_OFFSET] = {'N', 'X', 'F', 'L', 'E', 'E', 'T', '1'};
    const volatile uint8_t *record = (const volatile uint8_t *)FLEET_RECORD_ADDR;
    uint32_t stored = 0U, i;
    uint8_t any = 0U, all = 0xFFU;

    uint32_t options = FMC_OBSTAT;
    if (options & FMC_OBSTAT_OBERR)
        return SEALED_UPDATE_BAD_OPTIONS;
    if (!(options & FMC_OBSTAT_SPC))
        return SEALED_UPDATE_RDP_OFF;
    for (i = 0; i < FLEET_KEY_OFFSET; ++i) {
        if (record[i] != magic[i])
            return SEALED_UPDATE_BAD_RECORD;
    }
    for (i = FLEET_CRC_OFFSET + 4U; i < FLEET_RECORD_SIZE; ++i) {
        if (record[i] != 0xFFU)
            return SEALED_UPDATE_BAD_RECORD;
    }
    for (i = 0; i < 4U; ++i)
        stored |= (uint32_t)record[FLEET_CRC_OFFSET + i] << (8U * i);
    if (record_crc(record, FLEET_CRC_OFFSET) != stored)
        return SEALED_UPDATE_BAD_RECORD;
    for (i = 0; i < KEY_SIZE; ++i) {
        key[i] = record[FLEET_KEY_OFFSET + i];
        any |= key[i];
        all &= key[i];
    }
    if (any == 0U || all == 0xFFU) {
        clear_bytes(key, KEY_SIZE);
        return SEALED_UPDATE_BAD_RECORD;
    }
    return SEALED_UPDATE_OK;
}

/* RFC 5869 HKDF-SHA256, identical to publisher_seal._seal_asset. */
static void derive_keys(const uint8_t fleet_key[KEY_SIZE])
{
    static const uint8_t label[] = "NX sealed asset v4";
    uint8_t prk[32];
    uint8_t info[sizeof(label) - 1U + 3U];

    memcpy(info, label, sizeof(label) - 1U);
    info[sizeof(info) - 3U] = header[SLOT_OFFSET];
    info[sizeof(info) - 2U] = header[ROLE_OFFSET];
    info[sizeof(info) - 1U] = 1U;

    quota_hmac_init(&hmac, header + REVISION_OFFSET, REVISION_SIZE);
    quota_auth_update(&hmac, fleet_key, KEY_SIZE);
    quota_hmac_final(&hmac, prk);

    quota_hmac_init(&hmac, prk, sizeof(prk));
    quota_auth_update(&hmac, info, sizeof(info));
    quota_hmac_final(&hmac, enc_key);

    info[sizeof(info) - 1U] = 2U;
    quota_hmac_init(&hmac, prk, sizeof(prk));
    quota_auth_update(&hmac, enc_key, sizeof(enc_key));
    quota_auth_update(&hmac, info, sizeof(info));
    quota_hmac_final(&hmac, mac_key);
    clear_bytes(prk, sizeof(prk));
    clear_bytes(&hmac, sizeof(hmac));
}

static uint32_t rotate_left(uint32_t word, uint32_t bits)
{
    return (word << bits) | (word >> (32U - bits));
}

/* RFC 8439 quarter round. */
static void quarter_round(uint32_t *a, uint32_t *b, uint32_t *c, uint32_t *d)
{
    *a += *b;
    *d = rotate_left(*d ^ *a, 16U);
    *c += *d;
    *b = rotate_left(*b ^ *c, 12U);
    *a += *b;
    *d = rotate_left(*d ^ *a, 8U);
    *c += *d;
    *b = rotate_left(*b ^ *c, 7U);
}

/* ChaCha20 with a zero nonce and counter offset / 64. Works in place. */
static void decrypt_range(uint32_t offset, uint8_t *data, uint32_t count)
{
    uint32_t state[16] = {0x61707865U, 0x3320646eU, 0x79622d32U, 0x6b206574U};
    uint32_t words[16];
    uint32_t i, begin = offset % STREAM_SIZE, take, word;

    for (i = 0; i < 8U; i++)
        state[4U + i] = load_le32(enc_key + 4U * i);
    state[12] = offset / STREAM_SIZE;

    while (count) {
        memcpy(words, state, sizeof(words));
        for (i = 0; i < 10U; i++) {
            quarter_round(words + 0, words + 4, words + 8, words + 12);
            quarter_round(words + 1, words + 5, words + 9, words + 13);
            quarter_round(words + 2, words + 6, words + 10, words + 14);
            quarter_round(words + 3, words + 7, words + 11, words + 15);
            quarter_round(words + 0, words + 5, words + 10, words + 15);
            quarter_round(words + 1, words + 6, words + 11, words + 12);
            quarter_round(words + 2, words + 7, words + 8, words + 13);
            quarter_round(words + 3, words + 4, words + 9, words + 14);
        }
        for (i = 0; i < 16U; i++)
            words[i] += state[i];
        take = STREAM_SIZE - begin;
        if (take > count)
            take = count;
        for (i = begin; i < begin + take; i++) {
            word = words[i / 4U];
            *data++ ^= (uint8_t)(word >> ((i % 4U) * 8U));
        }
        count -= take;
        begin = 0;
        state[12]++;
    }
    clear_bytes(words, sizeof(words));
    clear_bytes(state, sizeof(state));
}

static sealed_update_result_t read_exact(void *buffer, UINT length)
{
    UINT actual = 0;

    if (f_read(&update_file, buffer, length, &actual) != FR_OK)
        return SEALED_UPDATE_IO_ERROR;
    return actual == length ? SEALED_UPDATE_OK : SEALED_UPDATE_INVALID;
}

/* Read, authenticate and decrypt one block in place. */
static sealed_update_result_t read_block(uint32_t index, uint8_t *data, uint32_t length)
{
    uint8_t tag[QUOTA_AUTH_TAG_SIZE];
    uint8_t digest[32];
    uint8_t number[4];
    uint8_t valid;
    sealed_update_result_t result;

    result = read_exact(data, (UINT)length);
    if (result == SEALED_UPDATE_OK)
        result = read_exact(tag, sizeof(tag));
    if (result != SEALED_UPDATE_OK)
        return result;

    number[0] = (uint8_t)index;
    number[1] = (uint8_t)(index >> 8);
    number[2] = (uint8_t)(index >> 16);
    number[3] = (uint8_t)(index >> 24);
    quota_hmac_init(&hmac, mac_key, sizeof(mac_key));
    quota_auth_update(&hmac, header, sizeof(header));
    quota_auth_update(&hmac, number, sizeof(number));
    quota_auth_update(&hmac, data, length);
    quota_hmac_final(&hmac, digest);
    valid = quota_auth_equal(tag, digest, sizeof(tag));
    clear_bytes(digest, sizeof(digest));
    clear_bytes(&hmac, sizeof(hmac));
    if (!valid)
        return SEALED_UPDATE_INVALID;
    decrypt_range(index * BLOCK_SIZE, data, length);
    return SEALED_UPDATE_OK;
}

static uint8_t vectors_valid(uint32_t size)
{
    uint32_t stack = load_le32(page);
    uint32_t reset = load_le32(page + 4U);
    uint32_t entry = reset & ~1UL;

    return stack > 0x20000000UL && stack <= 0x2000C000UL && (stack & 7U) == 0U &&
           (reset & 1U) != 0U && entry >= APP_ADDRESS && entry < APP_ADDRESS + size;
}

static uint8_t app_page_equal(uint32_t address)
{
    const volatile uint8_t *flash = (const volatile uint8_t *)(uintptr_t)address;
    uint32_t i;

    for (i = 0; i < FLASH_PAGE_SIZE; ++i) {
        if (flash[i] != page[i])
            return 0;
    }
    return 1;
}

static void begin_flash_write(void)
{
    fmc_unlock();
    fmc_flag_clear(FMC_FLAG_BANK0_PGERR);
    fmc_flag_clear(FMC_FLAG_BANK0_WPERR);
    fmc_flag_clear(FMC_FLAG_BANK0_END);
}

uint8_t sealed_update_pending(void)
{
    return *(const volatile uint32_t *)(uintptr_t)SEALED_UPDATE_STATE_ADDRESS != 0xFFFFFFFFUL;
}

static uint8_t mark_pending(void)
{
    fmc_state_enum status;

    if (sealed_update_pending())
        return 1;
    begin_flash_write();
    status = fmc_word_program(SEALED_UPDATE_STATE_ADDRESS, 0U);
    fmc_lock();
    return status == FMC_READY &&
           *(const volatile uint32_t *)(uintptr_t)SEALED_UPDATE_STATE_ADDRESS == 0U;
}

static uint8_t clear_pending(void)
{
    fmc_state_enum status;

    if (!sealed_update_pending())
        return 1;
    begin_flash_write();
    status = fmc_page_erase(SEALED_UPDATE_STATE_ADDRESS);
    fmc_lock();
    return status == FMC_READY && !sealed_update_pending();
}

static uint8_t write_app_page(uint32_t address)
{
    fmc_state_enum status;
    uint32_t i, word;

    begin_flash_write();
    status = fmc_page_erase(address);
    for (i = 0; i < FLASH_PAGE_SIZE && status == FMC_READY; i += 4U) {
        word = load_le32(page + i);
        if (word != 0xFFFFFFFFUL)
            status = fmc_word_program(address + i, word);
    }
    fmc_lock();
    return status == FMC_READY && app_page_equal(address);
}

/* Both passes read every block and authenticate it against the header kept in
 * RAM, so a package swapped between the passes cannot mix into the flash. */
static sealed_update_result_t scan_pages(uint32_t size, uint8_t write, uint8_t *different,
                                         uint32_t *checksum, sealed_update_progress_t progress)
{
    uint32_t offset, length, block, chunk, i, sum = 0U;
    sealed_update_result_t result;

    for (offset = 0; offset < size; offset += FLASH_PAGE_SIZE) {
        length = size - offset;
        if (length > FLASH_PAGE_SIZE)
            length = FLASH_PAGE_SIZE;
        for (block = 0; block < length; block += BLOCK_SIZE) {
            chunk = length - block;
            if (chunk > BLOCK_SIZE)
                chunk = BLOCK_SIZE;
            result = read_block((offset + block) / BLOCK_SIZE, page + block, chunk);
            if (result != SEALED_UPDATE_OK)
                return result;
        }
        memset(page + length, 0xFF, FLASH_PAGE_SIZE - length);
        if (offset == 0U && !vectors_valid(size))
            return SEALED_UPDATE_INVALID;
        for (i = 0; i < length; ++i)
            sum += page[i];
        if (!app_page_equal(APP_ADDRESS + offset)) {
            *different = 1U;
            if (write && !write_app_page(APP_ADDRESS + offset))
                return SEALED_UPDATE_FLASH_ERROR;
        }
        if (progress)
            progress(write, offset + length, size);
    }
    *checksum = sum;
    return SEALED_UPDATE_OK;
}

static sealed_update_result_t open_package(uint32_t *size)
{
    uint32_t length, blocks;
    sealed_update_result_t result;

    result = read_exact(header, sizeof(header));
    if (result != SEALED_UPDATE_OK)
        return result;
    length = load_le32(header + LENGTH_OFFSET);
    if (memcmp(header, "NXS4", 4U) != 0 || header[SLOT_OFFSET] != FIRMWARE_SLOT ||
        header[ROLE_OFFSET] != FIRMWARE_ROLE || length < 8U || length > APP_MAX_SIZE)
        return SEALED_UPDATE_INVALID;
    blocks = (length + BLOCK_SIZE - 1U) / BLOCK_SIZE;
    if (f_size(&update_file) != HEADER_SIZE + length + blocks * QUOTA_AUTH_TAG_SIZE)
        return SEALED_UPDATE_INVALID;
    *size = length;
    return SEALED_UPDATE_OK;
}

sealed_update_result_t sealed_update_apply(uint32_t *checksum, sealed_update_progress_t progress)
{
    uint8_t fleet_key[KEY_SIZE];
    uint8_t different = 0U;
    uint32_t size = 0U, sum = 0U, written_sum = 0U;
    FRESULT fs_result;
    sealed_update_result_t result;

    fs_result = f_open(&update_file, SEALED_UPDATE_PATH, FA_READ);
    if (fs_result == FR_NO_FILE || fs_result == FR_NO_PATH)
        return SEALED_UPDATE_MISSING;
    if (fs_result != FR_OK)
        return SEALED_UPDATE_IO_ERROR;

    result = open_package(&size);
    if (result == SEALED_UPDATE_OK) {
        result = read_fleet_key(fleet_key);
        if (result == SEALED_UPDATE_OK) {
            derive_keys(fleet_key);
            result = scan_pages(size, 0U, &different, &sum, progress);
        }
        clear_bytes(fleet_key, sizeof(fleet_key));
    }
    if (result == SEALED_UPDATE_OK && checksum)
        *checksum = sum;

    if (result == SEALED_UPDATE_OK && different) {
        if (f_lseek(&update_file, HEADER_SIZE) != FR_OK)
            result = SEALED_UPDATE_IO_ERROR;
        else if (!mark_pending())
            result = SEALED_UPDATE_FLASH_ERROR;
        else
            result = scan_pages(size, 1U, &different, &written_sum, progress);
        if (result == SEALED_UPDATE_OK && written_sum != sum)
            result = SEALED_UPDATE_INVALID;
    }
    clear_bytes(enc_key, sizeof(enc_key));
    clear_bytes(mac_key, sizeof(mac_key));
    clear_bytes(page, sizeof(page));
    if (f_close(&update_file) != FR_OK && result == SEALED_UPDATE_OK)
        result = SEALED_UPDATE_IO_ERROR;
    if (result == SEALED_UPDATE_OK && !clear_pending())
        result = SEALED_UPDATE_FLASH_ERROR;
    return result;
}

void sealed_update_finish(sealed_update_result_t result, uint32_t checksum)
{
    FIL report;
    UINT written = 0;
    char line[48];
    int length;

    if (result == SEALED_UPDATE_MISSING)
        return;
    /* Keep the package after read or flash errors so the next start retries it. */
    if (result == SEALED_UPDATE_OK || result == SEALED_UPDATE_INVALID ||
        result == SEALED_UPDATE_RDP_OFF || result == SEALED_UPDATE_BAD_OPTIONS ||
        result == SEALED_UPDATE_BAD_RECORD)
        (void)f_unlink(SEALED_UPDATE_PATH);
    if (result == SEALED_UPDATE_OK)
        length = sprintf(line, "%s OK %08lX\r\n", marker, (unsigned long)checksum);
    else
        length = sprintf(line, "%s ERR %u\r\n", marker, (unsigned)result);
    if (f_open(&report, SEALED_UPDATE_RESULT_PATH, FA_WRITE | FA_CREATE_ALWAYS) == FR_OK) {
        (void)f_write(&report, line, (UINT)length, &written);
        (void)f_close(&report);
    }
}
