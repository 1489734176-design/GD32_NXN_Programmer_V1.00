#include "bsp_pwr.h"
#include "main.h"

void pwr_init(void)
{
    rcu_periph_clock_enable(RCU_GPIOB);
    rcu_periph_clock_enable(RCU_GPIOC);
    /* PC0 独立保持本机供电，PC14 初始断开 USB 上拉。 */
    POWER_ON;
    gpio_init(PWR_EN_GPIO_Port, GPIO_MODE_OUT_PP, GPIO_OSPEED_50MHZ, PWR_EN_Pin);
    gpio_bit_set(USB_EN_GPIO_Port, USB_EN_Pin);
    gpio_init(USB_EN_GPIO_Port, GPIO_MODE_OUT_PP, GPIO_OSPEED_50MHZ, USB_EN_Pin);

    /* 先置高再切推挽，两路目标供电默认关闭，由烧录流程控制。 */
	GPIO_BOP(TARGET_PWR_GPIO_Port) = TARGET_PWR_Pin | TGT_B_VCC_EN_Pin;
	gpio_init(TARGET_PWR_GPIO_Port, GPIO_MODE_OUT_PP, GPIO_OSPEED_50MHZ,
	          TARGET_PWR_Pin | TGT_B_VCC_EN_Pin);

	/* 通道 B 待机时：RST/SWDIO/SWCLK 与状态线全部高阻，不驱动目标。 */
	gpio_init(TGT_B_RST_GPIO_Port, GPIO_MODE_IN_FLOATING, GPIO_OSPEED_2MHZ, TGT_B_RST_Pin);
	gpio_init(TGT_B_SWDIO_GPIO_Port, GPIO_MODE_IN_FLOATING, GPIO_OSPEED_2MHZ, TGT_B_SWDIO_Pin);
	gpio_init(TGT_B_SWCLK_GPIO_Port, GPIO_MODE_IN_FLOATING, GPIO_OSPEED_2MHZ, TGT_B_SWCLK_Pin);
	gpio_init(TGT_B_START_GPIO_Port, GPIO_MODE_IN_FLOATING, GPIO_OSPEED_2MHZ,
	          TGT_B_START_Pin | TGT_B_BUSY_Pin | TGT_B_NG_Pin | TGT_B_OK_Pin);
}

/* 目标供电低有效，A 路 PC11，B 路 PC7。 */
void target_power(uint8_t ch, uint8_t on)
{
    if(ch == 0U)
    {
        if(on) TARGET_PWR_ON; else TARGET_PWR_OFF;
    }
    else
    {
        if(on) TGT_B_VCC_ON; else TGT_B_VCC_OFF;
    }
}
