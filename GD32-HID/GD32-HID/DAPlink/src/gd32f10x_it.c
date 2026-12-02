/*!
    \file    gd32f10x_it.c
    \brief   主要中断服务程序

    \version 2021-04-30, V3.0.0, demo for GD32F10x
*/

/*
    Copyright (c) 2021, GigaDevice Semiconductor Inc.

    Redistribution and use in source and binary forms, with or without modification, 
are permitted provided that the following conditions are met:

    1. Redistributions of source code must retain the above copyright notice, this 
       list of conditions and the following disclaimer.
    2. Redistributions in binary form must reproduce the above copyright notice, 
       this list of conditions and the following disclaimer in the documentation 
       and/or other materials provided with the distribution.
    3. Neither the name of the copyright holder nor the names of its contributors 
       may be used to endorse or promote products derived from this software without 
       specific prior written permission.

    THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" 
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED 
WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED. 
IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, 
INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT 
NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR 
PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, 
WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) 
ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY 
OF SUCH DAMAGE.
*/

#include "gd32f10x_it.h"
#include "usbd_lld_int.h"
#include "usbd_lld_core.h"
#include "FreeRTOS.h"
#include "task.h"
#include "bsp_lcd.h"
#include "fault_diag.h"

/*!
    \brief      NMI异常处理函数
    \param[in]  无
    \param[out] 无
    \retval     无
*/
void NMI_Handler(void)
{
}

/*!
    \brief      HardFault异常处理函数
    \param[in]  无
    \param[out] 无
    \retval     无
*/
extern const uint8_t Image$$ER_IROM1$$Base[];
extern const uint8_t Image$$ER_IROM1$$Limit[];
static volatile uint32_t app_ro_crc;
static volatile uint8_t app_ro_ready;

/* Take the CRC once at startup, never scan flash while servicing a fault. */
void fault_diag_prepare(void)
{
    static const uint32_t half[16] = {
        0x00000000U,0x1DB71064U,0x3B6E20C8U,0x26D930ACU,
        0x76DC4190U,0x6B6B51F4U,0x4DB26158U,0x5005713CU,
        0xEDB88320U,0xF00F9344U,0xD6D6A3E8U,0xCB61B38CU,
        0x9B64C2B0U,0x86D3D2D4U,0xA00AE278U,0xBDBDF21CU
    };
    const uint8_t *p = Image$$ER_IROM1$$Base;
    uint32_t crc = 0xFFFFFFFFU;
    while (p != Image$$ER_IROM1$$Limit) {
        crc ^= *p++;
        crc = (crc >> 4) ^ half[crc & 15U];
        crc = (crc >> 4) ^ half[crc & 15U];
    }
    app_ro_crc = ~crc;
    app_ro_ready = 1U;
}

static void fault_word(uint16_t y, const char *label, uint32_t n, uint8_t valid, uint16_t color)
{
    static const char hex[] = "0123456789ABCDEF";
    char line[24], *p = line;
    unsigned i;
    while (*label) *p++ = *label++;
    *p++ = ' ';
    for (i = 0; i < 8U; ++i, n <<= 4) *p++ = valid ? hex[n >> 28] : '-';
    *p = '\0';
    LCD_ShowString(8, y, line, color, LCD_BLACK, 1);
}

/* Independent MSP for reporting even if the faulting MSP was exhausted. */
#define FAULT_STACK_BYTES 768
__align(8) uint8_t fault_emergency_stack[FAULT_STACK_BYTES];

void fault_report(const volatile uint32_t *frame, uint32_t exc, uint32_t msp, uint32_t psp)
{
    const uint32_t cfsr = SCB->CFSR, hfsr = SCB->HFSR;
    const uint32_t stacking = SCB_CFSR_MSTKERR_Msk | SCB_CFSR_MUNSTKERR_Msk |
                              SCB_CFSR_STKERR_Msk | SCB_CFSR_UNSTKERR_Msk;
    const uint32_t addr = (uint32_t)frame;
    const uint8_t valid = (exc == 0xFFFFFFF1U || exc == 0xFFFFFFF9U || exc == 0xFFFFFFFDU) &&
                          !(cfsr & stacking) && !(addr & 3U) && addr >= SRAM_BASE &&
                          addr <= SRAM_BASE + 0xC000U - 32U; /* RCT6 project: 48 KiB SRAM */
    const uint32_t mmfar = (cfsr & SCB_CFSR_MMARVALID_Msk) ? SCB->MMFAR : 0U;
    const uint32_t bfar = (cfsr & SCB_CFSR_BFARVALID_Msk) ? SCB->BFAR : 0U;
    uint32_t regs[8] = {0};
    const char *task = exc == 0xFFFFFFFDU ? app_fault_task() :
                       exc == 0xFFFFFFF1U ? "IN HANDLER" : "THREAD/UNKNOWN";
    volatile uint32_t i;

    if (valid) for (i = 0; i < 8U; ++i) regs[i] = frame[i];

    LCD_Clear(LCD_BLACK);
    LCD_ShowString(8, 8, "FAULT " FAULT_BUILD_ID, LCD_RED, LCD_BLACK, 1);
    fault_word(24, "PC", regs[6], valid, LCD_WHITE);
    fault_word(40, "LR", regs[5], valid, LCD_WHITE);
    fault_word(56, "CFSR", cfsr, 1, LCD_YELLOW);
    fault_word(72, "HFSR", hfsr, 1, LCD_YELLOW);
    fault_word(88, "R0", regs[0], valid, LCD_WHITE);
    fault_word(104, "R1", regs[1], valid, LCD_WHITE);
    fault_word(120, "R2", regs[2], valid, LCD_WHITE);
    fault_word(136, "R3", regs[3], valid, LCD_WHITE);
    fault_word(152, "MMF", mmfar, (cfsr & SCB_CFSR_MMARVALID_Msk) != 0, LCD_GRAY);
    fault_word(168, "BFA", bfar, (cfsr & SCB_CFSR_BFARVALID_Msk) != 0, LCD_GRAY);
    fault_word(184, "EXC", exc, 1, LCD_WHITE);
    fault_word(200, "MSP", msp, 1, LCD_WHITE);
    fault_word(216, "PSP", psp, 1, LCD_WHITE);
    fault_word(232, "XPSR", regs[7], valid, LCD_WHITE);
    LCD_ShowString(8, 248, task, LCD_WHITE, LCD_BLACK, 1);
    fault_word(264, "RO-CRC", app_ro_crc, app_ro_ready, LCD_WHITE);
    if (!valid) LCD_ShowString(8, 280, "FRAME INVALID", LCD_RED, LCD_BLACK, 1);

    rcu_periph_clock_enable(RCU_GPIOC);
    gpio_init(GPIOC, GPIO_MODE_OUT_PP, GPIO_OSPEED_50MHZ, GPIO_PIN_5);
    while(1)
    {
        GPIO_BOP(GPIOC) = GPIO_PIN_5;
        for(i = 0; i < 200000U; i++) { }
        GPIO_BC(GPIOC) = GPIO_PIN_5;
        for(i = 0; i < 200000U; i++) { }
    }
}

/* 汇编入口：按 EXC_RETURN 的 bit2 选择异常压栈的 MSP/PSP，再跳到 C 处理函数。
 * 不能直接在 C 入口里读 LR，因为 BL 调用会覆盖它。 */
__asm void HardFault_Handler(void)
{
    IMPORT fault_report
    IMPORT fault_emergency_stack
    MRS     R2, MSP
    MRS     R3, PSP
    MOV     R1, LR
    TST     LR, #4
    ITE     EQ
    MOVEQ   R0, R2
    MOVNE   R0, R3
    LDR     R12, =fault_emergency_stack
    ADD     R12, R12, #FAULT_STACK_BYTES
    MSR     MSP, R12
    B       fault_report
}

/* MemManage/BusFault/UsageFault 默认未使能，异常都会升级到 HardFault；
 * 打开时至少保留 LED3 快闪指示，避免静默死循环。 */
static void fault_indicator(void)
{
    volatile uint32_t i;
    rcu_periph_clock_enable(RCU_GPIOC);
    gpio_init(GPIOC, GPIO_MODE_OUT_PP, GPIO_OSPEED_50MHZ, GPIO_PIN_5);
    while(1)
    {
        GPIO_BOP(GPIOC) = GPIO_PIN_5;
        for(i = 0; i < 200000U; i++) { }
        GPIO_BC(GPIOC) = GPIO_PIN_5;
        for(i = 0; i < 200000U; i++) { }
    }
}

/*!
    \brief      MemManage异常处理函数
    \param[in]  无
    \param[out] 无
    \retval     无
*/
void MemManage_Handler(void)
{
    fault_indicator();
}

/*!
    \brief      BusFault异常处理函数
    \param[in]  无
    \param[out] 无
    \retval     无
*/
void BusFault_Handler(void)
{
    fault_indicator();
}

/*!
    \brief      UsageFault异常处理函数
    \param[in]  无
    \param[out] 无
    \retval     无
*/
void UsageFault_Handler(void)
{
    fault_indicator();
}

/*!
    \brief      SVC异常处理函数
    \param[in]  无
    \param[out] 无
    \retval     无
*/
//void SVC_Handler(void)
//{
//}

extern void xPortSysTickHandler(void);

void SysTick_Handler(void)
{
    if(xTaskGetSchedulerState()!=taskSCHEDULER_NOT_STARTED)//系统已经运行
    {
        xPortSysTickHandler();	
    }	
}

/*!
    \brief      DebugMon异常处理函数
    \param[in]  无
    \param[out] 无
    \retval     无
*/
void DebugMon_Handler(void)
{
}

/*!
    \brief      PendSV异常处理函数
    \param[in]  无
    \param[out] 无
    \retval     无
*/
//void PendSV_Handler(void)
//{
//}

/*!
    \brief      USBD中断处理函数
    \param[in]  无
    \param[out] 无
    \retval     无
*/
void USBD_LP_CAN0_RX0_IRQHandler (void)
{
    usbd_isr();
}

/*!
    \brief      EXTI10_15外部中断处理函数
    \param[in]  无
    \param[out] 无
    \retval     无
*/
//void EXTI10_15_IRQHandler (void)
//{
//    if (RESET != exti_interrupt_flag_get(TAMPER_KEY_EXTI_LINE)) {
//        /* 检查是否已使能远程唤醒 */
//        if (usbd_core.dev->pm.remote_wakeup) {
//            /* 退出低功耗模式并重新配置时钟 */
//            usbd_remote_wakeup_active(usbd_core.dev);

//            usbd_core.dev->cur_status = usbd_core.dev->backup_status;

//            /* 关闭远程唤醒功能 */
//            usbd_core.dev->pm.remote_wakeup = 0U;
//        }

//        /* 清除EXTI线挂起标志 */
//        exti_interrupt_flag_clear(TAMPER_KEY_EXTI_LINE);
//    }
//}

#ifdef USBD_LOWPWR_MODE_ENABLE

/*!
    \brief      USBD唤醒中断处理函数
    \param[in]  无
    \param[out] 无
    \retval     无
*/
void USBD_WKUP_IRQHandler (void)
{
    exti_interrupt_flag_clear(EXTI_18);
}

#endif /* USBD_LOWPWR_MODE_ENABLE */
