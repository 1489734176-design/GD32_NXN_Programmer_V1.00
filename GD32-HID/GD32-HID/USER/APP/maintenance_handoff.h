#ifndef NX_MAINTENANCE_HANDOFF_H
#define NX_MAINTENANCE_HANDOFF_H

#include "gd32f10x_bkp.h"
#include "gd32f10x_pmu.h"
#include "gd32f10x_rcu.h"

/* Retained across SYSRESETREQ. Not a credential: authorize in the app before
 * arming. Reserve only DATA8/9 (16-bit words at 0x40006C24/28), not the RTC. */
#define NX_DISK_TAG   0x4D53U
#define NX_DISK_CHECK 0xB2ACU
#define NX_RESET_CAUSES (RCU_RSTSCK_SWRSTF | RCU_RSTSCK_EPRSTF | RCU_RSTSCK_PORRSTF | \
                         RCU_RSTSCK_FWDGTRSTF | RCU_RSTSCK_WWDGTRSTF | RCU_RSTSCK_LPRSTF)

static inline void maintenance_bkp_unlock(void)
{
    RCU_APB1EN |= RCU_APB1EN_BKPIEN | RCU_APB1EN_PMUEN;
    (void)RCU_APB1EN;
    PMU_CTL |= PMU_CTL_BKPWEN;
    (void)PMU_CTL;
}

/* Call immediately before NVIC_SystemReset(). */
static inline uint8_t maintenance_disk_arm(void)
{
    uint8_t armed;
    maintenance_bkp_unlock();
    BKP_DATA8 = 0U;
    rcu_all_reset_flag_clear(); /* Do not inherit an old software-reset flag. */
    BKP_DATA9 = NX_DISK_CHECK;
    BKP_DATA8 = NX_DISK_TAG;   /* Commit last. */
    armed = (RCU_RSTSCK & NX_RESET_CAUSES) == 0U &&
            BKP_DATA8 == NX_DISK_TAG && BKP_DATA9 == NX_DISK_CHECK;
    if (!armed) {
        BKP_DATA8 = 0U;
        BKP_DATA9 = 0U;
    }
    PMU_CTL &= ~PMU_CTL_BKPWEN;
    return armed;
}

/* Consume even for a denied reset. A request is accepted only after the
 * consumed state has been read back, never from mixed sticky reset causes. */
static inline uint8_t maintenance_disk_consume(void)
{
    uint32_t cause = RCU_RSTSCK & NX_RESET_CAUSES;
    uint8_t requested;
    maintenance_bkp_unlock();
    requested = BKP_DATA8 == NX_DISK_TAG && BKP_DATA9 == NX_DISK_CHECK;
    BKP_DATA8 = 0U;
    BKP_DATA9 = 0U;
    requested = requested && BKP_DATA8 == 0U && BKP_DATA9 == 0U;
    PMU_CTL &= ~PMU_CTL_BKPWEN;
    rcu_all_reset_flag_clear();
    return requested && cause == RCU_RSTSCK_SWRSTF;
}

#endif
