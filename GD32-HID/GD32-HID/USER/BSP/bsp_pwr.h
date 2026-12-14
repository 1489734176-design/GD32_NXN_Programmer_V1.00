#ifndef __BSP_PWR_H__
#define __BSP_PWR_H__

#include "gd32f10x.h"

#define	POWER_OFF	gpio_bit_reset(PWR_EN_GPIO_Port, PWR_EN_Pin)
#define POWER_ON  gpio_bit_set(PWR_EN_GPIO_Port, PWR_EN_Pin)

/* 保持本机供电，初始化 USB 控制和双路目标供电。 */
void pwr_init(void);
/* ch=0 为 A 路，ch=1 为 B 路。 */
void target_power(uint8_t ch, uint8_t on);

#endif
