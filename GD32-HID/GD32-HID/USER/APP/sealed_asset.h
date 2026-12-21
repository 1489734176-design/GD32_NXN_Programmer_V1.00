#ifndef SEALED_ASSET_H
#define SEALED_ASSET_H

#include <stdint.h>
#include "ff.h"

#define SEALED_SLOT_ANY        0xFFU
#define SEALED_ROLE_PROGRAM    1U
#define SEALED_ROLE_ALGORITHM  2U
#define SEALED_ROLE_OPT        3U
#define SEALED_REQUIRES_OPT    0x80U
#define SEALED_MAGIC           "NXS4"
#define SEALED_LEGACY_V1_MAGIC "NXS1"
#define SEALED_LEGACY_V2_MAGIC "NXS2"
#define SEALED_LEGACY_V3_MAGIC "NXS3"
#define SEALED_REVISION_SIZE   16U
#define SEALED_HEADER_SIZE     26U
#define SEALED_BLOCK_SIZE      512U

typedef struct {
    FIL file;
    uint8_t header[SEALED_HEADER_SIZE];
    uint8_t enc_key[32];
    uint8_t mac_key[32];
    uint32_t length;
    uint32_t offset;
    uint8_t active;
} sealed_file_t;

/* Initialize the reader to zero before first use. Serialize calls across readers.
 * A null revision accepts any authenticated revision. Close before reopening. */
FRESULT sealed_open(sealed_file_t *asset, const char *path, uint8_t slot,
                    uint8_t role, const uint8_t revision[SEALED_REVISION_SIZE]);
/* A disk or authentication failure closes the reader and clears any output
 * already written by this call. A short successful read indicates end of file. */
FRESULT sealed_read(sealed_file_t *asset, void *buf, UINT len, UINT *read_len);
/* 从明文偏移 offset（字节）开始认证并读取，成功时不改变顺序游标，出错处理同上。 */
FRESULT sealed_read_at(sealed_file_t *asset, uint32_t offset, void *buf, UINT len, UINT *read_len);
FRESULT sealed_close(sealed_file_t *asset);
uint32_t sealed_size(const sealed_file_t *asset);
const uint8_t *sealed_revision(const sealed_file_t *asset);

#endif
