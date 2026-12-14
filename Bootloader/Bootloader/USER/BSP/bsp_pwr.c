#include "bsp_pwr.h"
#include "main.h"

/* 两个启动版本均保持本机供电，USB 上拉和两路目标电源默认关闭。 */
void pwr_init(void)
{
    rcu_periph_clock_enable(RCU_GPIOC);
    POWER_ON;
    gpio_init(PWR_EN_GPIO_Port, GPIO_MODE_OUT_PP, GPIO_OSPEED_50MHZ, PWR_EN_Pin);

    gpio_bit_set(USB_EN_GPIO_Port, USB_EN_Pin);
    gpio_init(USB_EN_GPIO_Port, GPIO_MODE_OUT_PP, GPIO_OSPEED_50MHZ, USB_EN_Pin);

    GPIO_BOP(GPIOC) = TGT_A_VCC_EN_Pin | TGT_B_VCC_EN_Pin;
    gpio_init(GPIOC, GPIO_MODE_OUT_PP, GPIO_OSPEED_50MHZ, TGT_A_VCC_EN_Pin | TGT_B_VCC_EN_Pin);
}
