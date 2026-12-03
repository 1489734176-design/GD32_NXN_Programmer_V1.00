/**************************************************************************//**
 * @file     FlashPrg.c
 * @brief    Flash Programming Functions for MM32G0001
 * @version  V1.0.0
 * @date     10. January 2018
 ******************************************************************************/
/*
 * Copyright (c) 2010-2018 Arm Limited. All rights reserved.
 *
 * SPDX-License-Identifier: Apache-2.0
 *
 * Licensed under the Apache License, Version 2.0 (the License); you may
 * not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an AS IS BASIS, WITHOUT
 * WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#include "FlashOS.H"        // FlashOS Structures

/* Hardware Register Definitions */
#define FLASH_BASE              ((volatile unsigned long *)0x40022000)
#define IWDG_BASE               ((volatile unsigned long *)0x40003000)

/* FLASH Register Offsets (word-aligned) */
#define FLASH_ACR               0x00
#define FLASH_KEYR              0x01
#define FLASH_OPTKEYR           0x02
#define FLASH_SR                0x03
#define FLASH_CR                0x04
#define FLASH_AR                0x05
#define FLASH_OBR               0x07

/* IWDG Register Offsets */
#define IWDG_KR                 0x00
#define IWDG_PR                 0x01
#define IWDG_RLR                0x02

/* FLASH Keys */
#define FLASH_KEY1              0x45670123
#define FLASH_KEY2              0xCDEF89AB

/* IWDG Keys */
#define IWDG_KEY_ENABLE         0x5555
#define IWDG_KEY_REFRESH        0xAAAA

/* FLASH_CR Bits */
#define FLASH_CR_PG             0x00000001
#define FLASH_CR_PER            0x00000002
#define FLASH_CR_MER            0x00000004
#define FLASH_CR_OPTPG          0x00000010
#define FLASH_CR_OPTER          0x00000020
#define FLASH_CR_STRT           0x00000040
#define FLASH_CR_LOCK           0x00000080

/* FLASH_SR Bits */
#define FLASH_SR_BSY            0x00000001
#define FLASH_SR_PGERR          0x00000004
#define FLASH_SR_WRPRTERR       0x00000010
#define FLASH_SR_EOP            0x00000020

/* Error flags (for clearing/checking) */
#define FLASH_SR_ERR            (FLASH_SR_WRPRTERR | FLASH_SR_PGERR)

/* Option Byte Address */
#define FLASH_OPTB_ADDR         0x1FFFF800

/* Option Byte Unlock Value */
#define FLASH_OPTB_KEY          0x5AA5

/*
 * Helper Functions
 */

static void FLASH_Unlock(void)
{
    FLASH_BASE[FLASH_KEYR] = FLASH_KEY1;
    FLASH_BASE[FLASH_KEYR] = FLASH_KEY2;
}

static void FLASH_OPTB_Unlock(void)
{
    FLASH_BASE[FLASH_OPTKEYR] = FLASH_KEY1;
    FLASH_BASE[FLASH_OPTKEYR] = FLASH_KEY2;
}

static void FLASH_WaitBusy(void)
{
    while (FLASH_BASE[FLASH_SR] & FLASH_SR_BSY)
    {
        IWDG_BASE[IWDG_KR] = IWDG_KEY_REFRESH;
    }
}

static int FLASH_CheckError(void)
{
    if (FLASH_BASE[FLASH_SR] & FLASH_SR_ERR)
    {
        FLASH_BASE[FLASH_SR] = FLASH_SR_ERR;
        return 1;  /* Error */
    }
    return 0;  /* OK */
}

/*
 *  Erase Option Byte Block
 *    Parameter:      adr:  Option Byte Address
 *    Return Value:   0 - OK,  1 - Failed
 */

static int FLASH_EraseOptionBlock(unsigned long adr)
{
    /* Clear error flags */
    FLASH_BASE[FLASH_SR] = FLASH_SR_ERR;

    /* Unlock Option Byte */
    FLASH_OPTB_Unlock();

    /* Set option byte address */
    FLASH_BASE[FLASH_AR] = adr;

    /* Enable option byte erase */
    FLASH_BASE[FLASH_CR] |= FLASH_CR_OPTER;

    /* Start erase */
    FLASH_BASE[FLASH_CR] |= FLASH_CR_STRT;

    /* Wait with IWDG refresh */
    FLASH_WaitBusy();

    /* Clear OPTER bit */
    FLASH_BASE[FLASH_CR] &= ~FLASH_CR_OPTER;

    /* Check for errors */
    if (FLASH_CheckError())
        return 1;

    return 0;
}

/*
 *  Erase Option Block and Write 0x5AA5
 *    Return Value:   0 - OK,  1 - Failed
 */

static int EraseBlockAndWriteKey(void)
{
    /* Unlock Flash */
    FLASH_Unlock();

    /* Erase option block at 0x1FFFF800 */
    FLASH_EraseOptionBlock(FLASH_OPTB_ADDR);

    /* Enable option byte write (OPTWRE) then programming */
    FLASH_BASE[FLASH_CR] |= 0x00000100U; /* OPTWRE, as in the official FLM */
    FLASH_BASE[FLASH_CR] |= FLASH_CR_OPTPG;

    /* Write 0x5AA5 to option byte address */
    *((volatile unsigned short *)FLASH_OPTB_ADDR) = FLASH_OPTB_KEY;

    /* Wait with IWDG refresh */
    FLASH_WaitBusy();

    /* Clear OPTPG bit */
    FLASH_BASE[FLASH_CR] &= ~FLASH_CR_OPTPG;

    /* Check for errors */
    if (FLASH_CheckError())
        return 1;

    return 0;
}

/*
 *  Initialize Flash Programming Functions
 *    Parameter:      adr:  Device Base Address
 *                    clk:  Clock Frequency (Hz)
 *                    fnc:  Function Code (1 - Erase, 2 - Program, 3 - Verify)
 *    Return Value:   0 - OK,  1 - Failed
 */

int Init (unsigned long adr, unsigned long clk, unsigned long fnc) {

    /* Unlock Flash */
    FLASH_Unlock();

    /* Unlock Option Byte */
    FLASH_OPTB_Unlock();

    /* Configure ACR: 0 wait states, no prefetch */
    FLASH_BASE[FLASH_ACR] = 0;

    /* Clear error flags only (not EOP) */
    FLASH_BASE[FLASH_SR] = FLASH_SR_ERR;

    /* Check OBR bit 30, if NOT set, configure IWDG */
    if (!(FLASH_BASE[FLASH_OBR] & (1 << 30)))
    {
        IWDG_BASE[IWDG_KR]  = IWDG_KEY_ENABLE;
        IWDG_BASE[IWDG_PR]  = 6;
        IWDG_BASE[IWDG_RLR] = 0xFFF;
    }

    return (0);                                  // Finished without Errors
}


/*
 *  De-Initialize Flash Programming Functions
 *    Parameter:      fnc:  Function Code (1 - Erase, 2 - Program, 3 - Verify)
 *    Return Value:   0 - OK,  1 - Failed
 */

int UnInit (unsigned long fnc) {

    /* Lock Flash */
    FLASH_BASE[FLASH_CR] |= FLASH_CR_LOCK;

    /* Clear PER and MER bits */
    FLASH_BASE[FLASH_CR] &= ~(FLASH_CR_PER | FLASH_CR_MER);

    return (0);                                  // Finished without Errors
}


/*
 *  Erase complete Flash Memory
 *    Return Value:   0 - OK,  1 - Failed
 */

int EraseChip (void) {

    /* Erase option block and write key */
    EraseBlockAndWriteKey();

    /* Unlock Flash */
    FLASH_Unlock();

    /* Set flash start address */
    FLASH_BASE[FLASH_AR] = 0x08000000;

    /* Clear error flags */
    FLASH_BASE[FLASH_SR] = FLASH_SR_ERR;

    /* Enable mass erase */
    FLASH_BASE[FLASH_CR] |= FLASH_CR_MER;

    /* Start erase */
    FLASH_BASE[FLASH_CR] |= FLASH_CR_STRT;

    /* Wait with IWDG refresh */
    FLASH_WaitBusy();

    /* Clear MER bit */
    FLASH_BASE[FLASH_CR] &= ~FLASH_CR_MER;

    /* Check for errors */
    if (FLASH_CheckError())
        return 1;

    return (0);                                  // Finished without Errors
}


/*
 *  Erase Sector in Flash Memory
 *    Parameter:      adr:  Sector Address
 *    Return Value:   0 - OK,  1 - Failed
 */

int EraseSector (unsigned long adr) {

    /* Clear error flags */
    FLASH_BASE[FLASH_SR] = FLASH_SR_ERR;

    /* Enable page erase */
    FLASH_BASE[FLASH_CR] |= FLASH_CR_PER;

    /* Set page address */
    FLASH_BASE[FLASH_AR] = adr;

    /* Start erase */
    FLASH_BASE[FLASH_CR] |= FLASH_CR_STRT;

    /* Wait with IWDG refresh */
    FLASH_WaitBusy();

    /* Clear PER bit */
    FLASH_BASE[FLASH_CR] &= ~FLASH_CR_PER;

    /* Check for errors */
    if (FLASH_CheckError())
        return 1;

    return (0);                                  // Finished without Errors
}


/*
 *  Blank Check in Flash Memory
 *    Parameter:      adr:  Block Start Address
 *                    sz:   Block Size (in bytes)
 *                    pat:  Pattern to compare (not used)
 *    Return Value:   0 - OK,  1 - Failed
 */

int BlankCheck (unsigned long adr, unsigned long sz, unsigned char pat) {

    /* Always return 1 (not blank) */
    return (1);
}


/*
 *  Program Page in Flash Memory
 *    Parameter:      adr:  Page Start Address
 *                    sz:   Page Size
 *                    buf:  Page Data
 *    Return Value:   0 - OK,  1 - Failed
 */

int ProgramPage (unsigned long adr, unsigned long sz, unsigned char *buf) {

    unsigned long i;
    unsigned short data;

    /* Round up sz to even */
    sz = (sz + 1) & ~1;

    /* Clear PGERR only */
    FLASH_BASE[FLASH_SR] = FLASH_SR_PGERR;

    /* Program half-words (16-bit) */
    for (i = 0; i < sz; i += 2)
    {
        /* Enable programming */
        FLASH_BASE[FLASH_CR] |= FLASH_CR_PG;

        /* Get data from buffer (little-endian) */
        data = (unsigned short)(buf[i] | (buf[i + 1] << 8));

        /* Program half-word */
        *((volatile unsigned short *)(adr + i)) = data;

        /* Wait with IWDG refresh */
        FLASH_WaitBusy();

        /* Clear programming bit */
        FLASH_BASE[FLASH_CR] &= ~FLASH_CR_PG;

        /* Check for errors */
        if (FLASH_CheckError())
            return 1;
    }

    return (0);                                  // Finished without Errors
}


/*
 *  Program Option Bytes
 *    Parameter:      adr:  Option Byte Start Address
 *                    sz:   Data Size (in bytes)
 *                    buf:  Data Buffer
 *    Return Value:   0 - OK,  1 - Failed
 */

int ProgramOpt (unsigned long adr, unsigned long sz, unsigned char *buf) {

    unsigned long i;
    unsigned short data;

    /* Round up sz to even */
    sz = (sz + 1) & ~1;

    /* Unlock Flash */
    FLASH_Unlock();

    /* Erase option byte block */
    if (FLASH_EraseOptionBlock(adr))
        return 1;

    /* Program half-words (16-bit) */
    for (i = 0; i < sz; i += 2)
    {
        /* Enable option byte write (OPTWRE) then programming */
        FLASH_BASE[FLASH_CR] |= 0x00000100U; /* OPTWRE, as in the official FLM */
        FLASH_BASE[FLASH_CR] |= FLASH_CR_OPTPG;

        /* Get data from buffer (little-endian) */
        data = (unsigned short)(buf[i] | (buf[i + 1] << 8));

        /* Program half-word */
        *((volatile unsigned short *)(adr + i)) = data;

        /* Wait with IWDG refresh */
        FLASH_WaitBusy();

        /* Clear OPTPG bit */
        FLASH_BASE[FLASH_CR] &= ~FLASH_CR_OPTPG;

        /* Check for errors */
        if (FLASH_CheckError())
            return 1;
    }

    return (0);                                  // Finished without Errors
}
