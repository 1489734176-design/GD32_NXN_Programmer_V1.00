#include "sealed_asset.h"
#include "image_task.h"
#include "quota_auth.h"
#include "secure_device.h"
#include <string.h>

#define REVISION_OFFSET  4U
#define SLOT_OFFSET      20U
#define ROLE_OFFSET      21U
#define LENGTH_OFFSET    22U
#define STREAM_SIZE      64U

/* Calls are serialized by the image and burn tasks' filesystem lock. */
static uint8_t ciphertext[SEALED_BLOCK_SIZE + QUOTA_AUTH_TAG_SIZE];
static quota_auth_ctx_t hmac;

static void clear_bytes(void *data, size_t length)
{
    volatile uint8_t *p = (volatile uint8_t *)data;
    while (length--)
        *p++ = 0;
}

static uint32_t load_le32(const uint8_t data[4])
{
    return (uint32_t)data[0] | ((uint32_t)data[1] << 8) |
           ((uint32_t)data[2] << 16) | ((uint32_t)data[3] << 24);
}

static void store_le32(uint8_t data[4], uint32_t value)
{
    data[0] = (uint8_t)value;
    data[1] = (uint8_t)(value >> 8);
    data[2] = (uint8_t)(value >> 16);
    data[3] = (uint8_t)(value >> 24);
}

static uint32_t role_limit(uint8_t role)
{
    switch (role & ~SEALED_REQUIRES_OPT) {
    case SEALED_ROLE_PROGRAM: return IMAGE_FW_MAX;
    case SEALED_ROLE_ALGORITHM: return 2048U;
    case SEALED_ROLE_OPT: return 128U;
    default: return 0;
    }
}

static void derive_keys(sealed_file_t *asset, const uint8_t fleet_key[SECURE_DEVICE_KEY_SIZE])
{
    static const uint8_t label[] = "NX sealed asset v4";
    uint8_t prk[32];
    uint8_t info[sizeof(label) - 1U + 2U + 1U];

    /* RFC 5869 extract with the server revision, expand for the slot and role. */
    memcpy(info, label, sizeof(label) - 1U);
    info[sizeof(info) - 3U] = asset->header[SLOT_OFFSET];
    info[sizeof(info) - 2U] = asset->header[ROLE_OFFSET];
    info[sizeof(info) - 1U] = 1U;

    quota_hmac_init(&hmac, asset->header + REVISION_OFFSET, SEALED_REVISION_SIZE);
    quota_auth_update(&hmac, fleet_key, SECURE_DEVICE_KEY_SIZE);
    quota_hmac_final(&hmac, prk);

    quota_hmac_init(&hmac, prk, sizeof(prk));
    quota_auth_update(&hmac, info, sizeof(info));
    quota_hmac_final(&hmac, asset->enc_key);

    info[sizeof(info) - 1U] = 2U;
    quota_hmac_init(&hmac, prk, sizeof(prk));
    quota_auth_update(&hmac, asset->enc_key, sizeof(asset->enc_key));
    quota_auth_update(&hmac, info, sizeof(info));
    quota_hmac_final(&hmac, asset->mac_key);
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

static void decrypt_range(const uint8_t key[32], uint32_t offset,
                          const uint8_t *input, uint8_t *output, UINT count)
{
    uint32_t state[16] = {0x61707865U, 0x3320646eU, 0x79622d32U, 0x6b206574U};
    uint32_t words[16];
    uint32_t i, begin = offset % STREAM_SIZE, take, word;

    for (i = 0; i < 8U; i++)
        state[4U + i] = load_le32(key + 4U * i);
    /* Words 13..15 stay zero. The derived key is scoped to one asset revision. */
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
            *output++ = *input++ ^ (uint8_t)(word >> ((i % 4U) * 8U));
        }
        count -= take;
        begin = 0;
        state[12]++;
    }
    clear_bytes(words, sizeof(words));
    clear_bytes(state, sizeof(state));
}

static FRESULT read_exact(FIL *file, void *buf, UINT length)
{
    UINT actual = 0;
    FRESULT result = f_read(file, buf, length, &actual);
    if (result == FR_OK && actual != length)
        return FR_DISK_ERR;
    return result;
}

static FRESULT auth_block(sealed_file_t *asset, uint32_t block, UINT length)
{
    uint8_t number[4], tag[32], valid;
    FRESULT result = f_lseek(&asset->file, sizeof(asset->header) +
                                           block * sizeof(ciphertext));
    if (result == FR_OK)
        result = read_exact(&asset->file, ciphertext, length + QUOTA_AUTH_TAG_SIZE);
    if (result != FR_OK)
        return result;

    store_le32(number, block);
    quota_hmac_init(&hmac, asset->mac_key, sizeof(asset->mac_key));
    quota_auth_update(&hmac, asset->header, sizeof(asset->header));
    quota_auth_update(&hmac, number, sizeof(number));
    quota_auth_update(&hmac, ciphertext, length);
    quota_hmac_final(&hmac, tag);
    valid = quota_auth_equal(tag, ciphertext + length, QUOTA_AUTH_TAG_SIZE);
    clear_bytes(tag, sizeof(tag));
    clear_bytes(&hmac, sizeof(hmac));
    return valid ? FR_OK : FR_DENIED;
}

static UINT block_length(const sealed_file_t *asset, uint32_t block)
{
    uint32_t remaining = asset->length - block * SEALED_BLOCK_SIZE;
    return (UINT)(remaining > SEALED_BLOCK_SIZE ? SEALED_BLOCK_SIZE : remaining);
}

FRESULT sealed_open(sealed_file_t *asset, const char *path, uint8_t slot,
                    uint8_t role, const uint8_t revision[SEALED_REVISION_SIZE])
{
    uint8_t fleet_key[SECURE_DEVICE_KEY_SIZE];
    uint32_t length, blocks;
    uint32_t maximum = role_limit(role);
    FRESULT result;

    if (asset == NULL || path == NULL || maximum == 0 ||
        (slot != SEALED_SLOT_ANY && slot >= IMAGE_SLOTS))
        return FR_INVALID_PARAMETER;
    if (asset->active)
        return FR_INVALID_OBJECT;
    result = f_open(&asset->file, path, FA_READ);
    if (result != FR_OK)
        return result;
    asset->active = 1;

    result = FR_DENIED;
    if (f_size(&asset->file) < sizeof(asset->header))
        goto fail;
    result = read_exact(&asset->file, asset->header, sizeof(asset->header));
    if (result != FR_OK)
        goto fail;
    result = FR_DENIED;
    length = load_le32(asset->header + LENGTH_OFFSET);
    if (memcmp(asset->header, SEALED_MAGIC, 4U) != 0 || length == 0 || length > maximum ||
        asset->header[SLOT_OFFSET] >= IMAGE_SLOTS || asset->header[ROLE_OFFSET] != role ||
        (slot != SEALED_SLOT_ANY && asset->header[SLOT_OFFSET] != slot) ||
        (revision != NULL && memcmp(revision, asset->header + REVISION_OFFSET,
                                    SEALED_REVISION_SIZE) != 0))
        goto fail;
    blocks = (length + SEALED_BLOCK_SIZE - 1U) / SEALED_BLOCK_SIZE;
    if (f_size(&asset->file) != sizeof(asset->header) + length + blocks * QUOTA_AUTH_TAG_SIZE)
        goto fail;
    if (!secure_device_key(fleet_key)) {
        clear_bytes(fleet_key, sizeof(fleet_key));
        goto fail;
    }

    derive_keys(asset, fleet_key);
    clear_bytes(fleet_key, sizeof(fleet_key));
    asset->length = length;
    asset->offset = 0;
    result = auth_block(asset, 0, block_length(asset, 0));
    if (result == FR_OK)
        return FR_OK;

fail:
    sealed_close(asset);
    return result;
}

/* 从顺序游标读取，成功才按实际明文字节数推进，保留算法和 OPT 的顺序读语义。 */
FRESULT sealed_read(sealed_file_t *asset, void *buf, UINT len, UINT *read_len)
{
    FRESULT result = sealed_read_at(asset, asset ? asset->offset : 0U, buf, len, read_len);
    if (result == FR_OK)
        asset->offset += *read_len;
    return result;
}

/* 从明文偏移 offset 读取至多 len 字节，不改变顺序游标。失败时清除本次已输出的明文。 */
FRESULT sealed_read_at(sealed_file_t *asset, uint32_t offset, void *buf, UINT len, UINT *read_len)
{
    uint8_t *output = (uint8_t *)buf;
    uint32_t block, begin, written = 0;
    UINT length, take;
    FRESULT result;

    if (read_len == NULL)
        return FR_INVALID_PARAMETER;
    *read_len = 0;
    if (asset == NULL || !asset->active)
        return FR_INVALID_OBJECT;
    if (buf == NULL && len != 0)
        return FR_INVALID_PARAMETER;

    /* 随机定位后仍逐块认证，再按绝对偏移解密，包括不对齐的首尾片段。 */
    while (written < len && offset < asset->length) {
        block = offset / SEALED_BLOCK_SIZE;
        begin = offset % SEALED_BLOCK_SIZE;
        length = block_length(asset, block);
        result = auth_block(asset, block, length);
        if (result != FR_OK) {
            clear_bytes(output, written);
            sealed_close(asset);
            return result;
        }
        take = length - begin;
        if (take > len - written)
            take = len - written;
        decrypt_range(asset->enc_key, offset, ciphertext + begin, output + written, take);
        offset += take;
        written += take;
    }
    *read_len = (UINT)written;
    return FR_OK;
}

FRESULT sealed_close(sealed_file_t *asset)
{
    FRESULT result = FR_OK;
    if (asset == NULL)
        return FR_INVALID_PARAMETER;
    if (asset->active)
        result = f_close(&asset->file);
    clear_bytes(asset, sizeof(*asset));
    return result;
}

uint32_t sealed_size(const sealed_file_t *asset)
{
    return asset != NULL && asset->active ? asset->length : 0;
}

const uint8_t *sealed_revision(const sealed_file_t *asset)
{
    return asset != NULL && asset->active ? asset->header + REVISION_OFFSET : NULL;
}
