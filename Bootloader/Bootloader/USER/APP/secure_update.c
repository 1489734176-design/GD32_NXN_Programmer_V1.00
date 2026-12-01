#include "secure_update.h"

#include <string.h>
#include "ff.h"
#include "gd32f10x_fmc.h"
#include "quota_auth.h"

#define APP_ADDRESS     0x0800C000UL
#define APP_MAX_SIZE    0x00030000UL
#define FLASH_PAGE_SIZE 2048U
#define HEADER_SIZE     28U
#define KEY_SIZE        32U
#define KEY_BODY_SIZE   (8U + KEY_SIZE)

static const uint8_t key_magic[8] = {'N', 'X', 'U', 'P', 'K', 'E', 'Y', '1'};
static const uint8_t update_magic[8] = {'N', 'X', 'U', 'P', 'D', '1', 0, 0};
static const char update_domain[] = "NX-USB-APP-v1";
static FIL update_file;
static uint8_t page[FLASH_PAGE_SIZE];

static uint32_t load_le32(const uint8_t *bytes)
{
    return (uint32_t)bytes[0] | ((uint32_t)bytes[1] << 8) |
           ((uint32_t)bytes[2] << 16) | ((uint32_t)bytes[3] << 24);
}

static uint32_t record_crc(const uint8_t *bytes, uint32_t length)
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

static const uint8_t *update_key(void)
{
    const uint8_t *record = (const uint8_t *)(uintptr_t)SECURE_UPDATE_KEY_ADDRESS;
    const uint8_t *key = record + sizeof(key_magic);
    uint8_t difference = 0;
    uint32_t i;

    if (memcmp(record, key_magic, sizeof(key_magic)) != 0 ||
        load_le32(record + KEY_BODY_SIZE) != record_crc(record, KEY_BODY_SIZE))
        return NULL;
    for (i = KEY_BODY_SIZE + 4U; i < SECURE_UPDATE_KEY_RECORD_SIZE; ++i) {
        if (record[i] != 0xFFU)
            return NULL;
    }
    for (i = 1; i < KEY_SIZE; ++i)
        difference |= key[i] ^ key[0];
    return difference != 0U ? key : NULL;
}

uint8_t secure_update_available(void)
{
    return update_key() != NULL;
}

uint8_t secure_update_pending(void)
{
    const volatile uint32_t *marker = (const volatile uint32_t *)(uintptr_t)SECURE_UPDATE_STATE_ADDRESS;

    return *marker != 0xFFFFFFFFUL;
}

static secure_update_result_t read_exact(void *buffer, UINT length)
{
    UINT actual = 0;

    if (f_read(&update_file, buffer, length, &actual) != FR_OK)
        return SECURE_UPDATE_IO_ERROR;
    return actual == length ? SECURE_UPDATE_OK : SECURE_UPDATE_INVALID;
}

static uint8_t vectors_valid(uint32_t size)
{
    uint32_t stack = load_le32(page);
    uint32_t reset = load_le32(page + 4U);
    uint32_t entry = reset & ~1UL;

    return stack > 0x20000000UL && stack <= 0x2000C000UL && (stack & 7U) == 0U &&
           (reset & 1U) != 0U && entry >= APP_ADDRESS && reset < APP_ADDRESS + size;
}

static secure_update_result_t read_page(const uint8_t *key, const uint8_t *header,
                                        uint32_t index, uint32_t length)
{
    quota_auth_ctx_t ctx;
    uint8_t tag[QUOTA_AUTH_TAG_SIZE];
    uint8_t digest[32];
    uint8_t page_number[4];
    secure_update_result_t result;

    result = read_exact(page, length);
    if (result != SECURE_UPDATE_OK)
        return result;
    result = read_exact(tag, sizeof(tag));
    if (result != SECURE_UPDATE_OK)
        return result;

    page_number[0] = (uint8_t)index;
    page_number[1] = (uint8_t)(index >> 8);
    page_number[2] = (uint8_t)(index >> 16);
    page_number[3] = (uint8_t)(index >> 24);
    quota_hmac_init(&ctx, key, KEY_SIZE);
    quota_auth_update(&ctx, update_domain, sizeof(update_domain) - 1U);
    quota_auth_update(&ctx, header, HEADER_SIZE);
    quota_auth_update(&ctx, page_number, sizeof(page_number));
    quota_auth_update(&ctx, page, length);
    quota_hmac_final(&ctx, digest);
    if (!quota_auth_equal(tag, digest, sizeof(tag)))
        return SECURE_UPDATE_INVALID;

    memset(page + length, 0xFF, FLASH_PAGE_SIZE - length);
    return SECURE_UPDATE_OK;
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

static uint8_t mark_pending(void)
{
    const volatile uint32_t *marker = (const volatile uint32_t *)(uintptr_t)SECURE_UPDATE_STATE_ADDRESS;
    fmc_state_enum status;

    if (secure_update_pending())
        return 1;
    begin_flash_write();
    status = fmc_word_program(SECURE_UPDATE_STATE_ADDRESS, 0U);
    fmc_lock();
    return status == FMC_READY && *marker == 0U;
}

static uint8_t clear_pending(void)
{
    fmc_state_enum status;

    if (!secure_update_pending())
        return 1;
    begin_flash_write();
    status = fmc_page_erase(SECURE_UPDATE_STATE_ADDRESS);
    fmc_lock();
    return status == FMC_READY && !secure_update_pending();
}

static uint8_t write_app_page(uint32_t address, uint32_t length)
{
    fmc_state_enum status;
    uint32_t i, word;

    begin_flash_write();
    status = fmc_page_erase(address);
    for (i = 0; i < length && status == FMC_READY; i += 4U) {
        word = load_le32(page + i);
        if (word != 0xFFFFFFFFUL)
            status = fmc_word_program(address + i, word);
    }
    fmc_lock();
    return status == FMC_READY && app_page_equal(address);
}

/* Both passes read and authenticate every block against the same header. */
static secure_update_result_t scan_pages(const uint8_t *key, const uint8_t *header,
                                         uint32_t size, uint8_t *different, uint8_t write)
{
    uint32_t offset, length, address;
    secure_update_result_t result;

    for (offset = 0; offset < size; offset += FLASH_PAGE_SIZE) {
        length = size - offset;
        if (length > FLASH_PAGE_SIZE)
            length = FLASH_PAGE_SIZE;
        result = read_page(key, header, offset / FLASH_PAGE_SIZE, length);
        if (result != SECURE_UPDATE_OK)
            return result;
        if (offset == 0U && !vectors_valid(size))
            return SECURE_UPDATE_INVALID;

        address = APP_ADDRESS + offset;
        if (!app_page_equal(address)) {
            *different = 1;
            if (write && !write_app_page(address, length))
                return SECURE_UPDATE_FLASH_ERROR;
        }
    }
    return SECURE_UPDATE_OK;
}

secure_update_result_t secure_update_apply(void)
{
    const uint8_t *key = update_key();
    uint8_t header[HEADER_SIZE];
    uint8_t different = 0;
    uint32_t size, blocks;
    FRESULT fs_result;
    secure_update_result_t result;

    if (key == NULL)
        return SECURE_UPDATE_INVALID;
    fs_result = f_open(&update_file, "0:/update/DAPlink.upd", FA_READ);
    if (fs_result == FR_NO_FILE || fs_result == FR_NO_PATH)
        return SECURE_UPDATE_MISSING;
    if (fs_result != FR_OK)
        return SECURE_UPDATE_IO_ERROR;

    result = read_exact(header, sizeof(header));
    if (result == SECURE_UPDATE_OK) {
        size = load_le32(header + 8U);
        if (memcmp(header, update_magic, sizeof(update_magic)) != 0 || size < 8U || size > APP_MAX_SIZE) {
            result = SECURE_UPDATE_INVALID;
        } else {
            blocks = (size + FLASH_PAGE_SIZE - 1U) / FLASH_PAGE_SIZE;
            if (f_size(&update_file) != HEADER_SIZE + size + blocks * QUOTA_AUTH_TAG_SIZE)
                result = SECURE_UPDATE_INVALID;
            else
                result = scan_pages(key, header, size, &different, 0);
        }
    }

    if (result == SECURE_UPDATE_OK && different) {
        if (f_lseek(&update_file, HEADER_SIZE) != FR_OK)
            result = SECURE_UPDATE_IO_ERROR;
        else if (!mark_pending())
            result = SECURE_UPDATE_FLASH_ERROR;
        else
            result = scan_pages(key, header, size, &different, 1);
    }
    if (f_close(&update_file) != FR_OK && result == SECURE_UPDATE_OK)
        result = SECURE_UPDATE_IO_ERROR;
    if (result == SECURE_UPDATE_OK && !clear_pending())
        result = SECURE_UPDATE_FLASH_ERROR;
    return result;
}
