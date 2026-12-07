#ifndef __RUN_H__
#define __RUN_H__

#include <stdint.h>


typedef enum {
    BOOT_STOPPED, BOOT_APP, BOOT_MAINTENANCE_DISK
} boot_mode_t;

boot_mode_t start_up(void);
void run(void);

#endif

