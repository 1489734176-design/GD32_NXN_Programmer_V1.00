#include "secure_device.h"
#include "firmware_features.h"
#include <string.h>

#if !DAP_ONLINE_ENABLE
#include "gd32f10x_fmc.h"
#include "quota_auth.h"

/* Keep the Bootloader slot and factory provisioning tool layout in sync. */
#define BOOT_FLASH_BASE 0x08000000UL
#define FLEET_RECORD_ADDR 0x0800BF80UL
#define FLEET_RECORD_SIZE 128U
#define FLEET_KEY_OFFSET 8U
#define FLEET_BOOT_OFFSET (FLEET_KEY_OFFSET + SECURE_DEVICE_KEY_SIZE)
#define FLEET_CRC_OFFSET (FLEET_BOOT_OFFSET + 32U)

static uint8_t matches_installed_bootloader(const volatile uint8_t *expected)
{
    static uint8_t digest[32];
    static uint8_t measured;
    uint32_t i;

    if (!measured) {
        quota_sha256_ctx_t ctx;
        quota_sha256_init(&ctx);
        quota_sha256_update(&ctx, (const void *)BOOT_FLASH_BASE, FLEET_RECORD_ADDR - BOOT_FLASH_BASE);
        quota_sha256_final(&ctx, digest);
        measured = 1;
    }
    for (i = 0; i < sizeof(digest); ++i) {
        if (digest[i] != expected[i])
            return 0;
    }
    return 1;
}

static uint32_t record_crc(const volatile uint8_t *record)
{
    uint32_t crc = 0xFFFFFFFFUL;
    uint32_t i, bit;
    for (i = 0; i < FLEET_CRC_OFFSET; ++i) {
        crc ^= record[i];
        for (bit = 0; bit < 8U; ++bit)
            crc = (crc >> 1) ^ ((crc & 1U) ? 0xEDB88320UL : 0U);
    }
    return crc ^ 0xFFFFFFFFUL;
}

static const volatile uint8_t *fleet_record(void)
{
    static const uint8_t magic[FLEET_KEY_OFFSET] = "NXFLEET1";
    const volatile uint8_t *record = (const volatile uint8_t *)FLEET_RECORD_ADDR;
    uint32_t stored_crc = 0U;
    uint32_t i;
    uint8_t key_bits = 0U;
    uint8_t key_common_bits = 0xFFU;

    if ((FMC_OBSTAT & (FMC_OBSTAT_SPC | FMC_OBSTAT_OBERR)) != FMC_OBSTAT_SPC)
        return 0;
    for (i = 0; i < sizeof(magic); ++i) {
        if (record[i] != magic[i])
            return 0;
    }

    for (i = FLEET_CRC_OFFSET + 4U; i < FLEET_RECORD_SIZE; ++i) {
        if (record[i] != 0xFFU)
            return 0;
    }
    for (i = 0; i < 4U; ++i)
        stored_crc |= (uint32_t)record[FLEET_CRC_OFFSET + i] << (8U * i);
    if (record_crc(record) != stored_crc)
        return 0;

    for (i = 0; i < SECURE_DEVICE_KEY_SIZE; ++i) {
        uint8_t value = record[FLEET_KEY_OFFSET + i];
        key_bits |= value;
        key_common_bits &= value;
    }
    if (key_bits == 0U || key_common_bits == 0xFFU ||
        !matches_installed_bootloader(record + FLEET_BOOT_OFFSET))
        return 0;
    return record;
}

#endif

uint8_t secure_image_ready(void)
{
#if DAP_ONLINE_ENABLE
    return 0;
#else
    return fleet_record() != NULL;
#endif
}

uint8_t secure_device_key(uint8_t out[SECURE_DEVICE_KEY_SIZE])
{
#if DAP_ONLINE_ENABLE
    if (out)
        memset(out, 0, SECURE_DEVICE_KEY_SIZE);
    return 0;
#else
    const volatile uint8_t *record;
    uint32_t i;
    if (!out)
        return 0;
    record = fleet_record();
    if (!record) {
        memset(out, 0, SECURE_DEVICE_KEY_SIZE);
        return 0;
    }
    for (i = 0; i < SECURE_DEVICE_KEY_SIZE; ++i)
        out[i] = record[FLEET_KEY_OFFSET + i];
    return 1;
#endif
}
