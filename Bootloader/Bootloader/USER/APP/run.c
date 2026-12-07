#include "run.h"
#include "main.h"
#include "stdio.h"
#include "string.h"
#include "ff.h"
#include "sealed_update.h"
#include "maintenance_handoff.h"
#if defined(NX_USB_AUTH_UPDATE)
#include "secure_update.h"
#endif

static FATFS fs;
static uint8_t data[128];
#if defined(NX_RAW_BIN_UPDATE)
FIL fd;
FILINFO  	bin_log;
FILINFO	 	*old_log;
static uint8_t update_flag; /* Development raw image selected for installation. */
uint32_t 	update_size;
uint8_t 	iap_buff[4*1024]; 
#endif

static uint8_t app_image_valid(void);

static boot_mode_t boot_after_update(uint8_t pending)
{
    if (!pending && app_image_valid())
        return BOOT_APP;
    OLED_ShowString(0, 0, (uint8_t *)"BOOT STOPPED", 8, 1);
    OLED_ShowString(16, 0, (uint8_t *)(pending ? "UPDATE INCOMPLETE" : "NO VALID APP"), 8, 1);
    OLED_Refresh();
    return BOOT_STOPPED;
}

#if defined(NX_USB_AUTH_UPDATE)
/* Factory records are below the application and outside the linker region. */
#define LEGACY_RECORD_BASE 0x0803D000UL
#define LEGACY_RECORD_END  0x0803E000UL

static uint8_t flash_words_programmed(uint32_t base, uint32_t end)
{
	const volatile uint32_t *word = (const volatile uint32_t *)base;
	for (; word < (const volatile uint32_t *)end; ++word)
	{
		if (*word != 0xFFFFFFFFUL)
			return 1;
	}
	return 0;
}

static boot_mode_t start_protected_app(void)
{
    secure_update_result_t result = SECURE_UPDATE_IO_ERROR;

    if (!secure_update_available())
        return boot_after_update(secure_update_pending());

    if (f_mount(&fs, "0:", 1) == FR_OK)
        result = secure_update_apply();
    f_mount(NULL, "0:", 0);

    if (result != SECURE_UPDATE_OK && result != SECURE_UPDATE_MISSING)
    {
        OLED_ShowString(0, 0, "UPDATE REJECTED", 8, 1);
        OLED_Refresh();
        delay_ms(600);
    }
    return boot_after_update(secure_update_pending());
}

#endif
static uint8_t app_image_valid(void)
{
	uint32_t sp = *(vu32*)FLASH_APP_ADDR;
	uint32_t reset = *(vu32*)(FLASH_APP_ADDR + 4);
	return sp > 0x20000000U && sp <= 0x2000C000U && (sp & 7U) == 0U &&
	       (reset & 1U) != 0U && reset >= FLASH_APP_ADDR && reset < 0x0803C000U;
}

/* Progress line used by both sealed update passes (phase 0 verify, 1 write). */
static void sealed_progress(uint8_t phase, uint32_t done, uint32_t total)
{
	uint8_t d = (uint8_t)(total ? done * 100U / total : 100U);
	OLED_ShowString(32, 0, (uint8_t *)(phase ? "WRITING...     " : "VERIFYING...   "), 8, 1);
	sprintf((char*)data, "[%6lu/%6lu]", (unsigned long)done, (unsigned long)total);
	OLED_ShowString(48, 19, data, 8, 1);
	sprintf((char*)data, "           %3d%% ", d);
	OLED_ShowString(56, 19, data, 8, 1);
	data[d / 10U + 1U] = '\0';
	OLED_ShowString(56, 19, data, 8, 0);
	OLED_Refresh();
}

/* Install update/DAPlink.nxu sealed by NX Writer, then leave update/result.txt
 * for the host. The application area changes only after every block authenticates. */
static void apply_sealed_update(void)
{
	static FILINFO info;
	uint32_t checksum = 0U;
	sealed_update_result_t result;
	const char *text;

	if(f_stat(SEALED_UPDATE_PATH, &info) != FR_OK)
		return;
	OLED_Clear();
	OLED_ShowString(0, 0, (uint8_t *)"FW UPDATE", 8, 1);
	OLED_ShowString(8, 0, (uint8_t *)"DO NOT POWER OFF", 8, 1);
	OLED_Refresh();
	result = sealed_update_apply(&checksum, sealed_progress);
	sealed_update_finish(result, checksum);
	OLED_Clear(); /* Discard the in-progress power warning before showing the result. */
	switch(result)
	{
	case SEALED_UPDATE_OK:       text = "UPDATE OK      "; break;
	case SEALED_UPDATE_RDP_OFF:     text = "RDP OFF"; break;
	case SEALED_UPDATE_BAD_OPTIONS: text = "OPTION BYTE ERR"; break;
	case SEALED_UPDATE_BAD_RECORD:  text = "KEY RECORD ERR"; break;
	case SEALED_UPDATE_INVALID:  text = "UPDATE REJECTED"; break;
	case SEALED_UPDATE_IO_ERROR: text = "READ ERROR     "; break;
	default:                     text = "FLASH ERROR    "; break;
	}
	OLED_ShowString(32, 0, (uint8_t *)text, 8, 1);
	if(result == SEALED_UPDATE_OK)
	{
		sprintf((char*)data, "CS:%08lX", (unsigned long)checksum);
		OLED_ShowString(16, 0, data, 8, 1);
	}
	OLED_Refresh();
	delay_ms(result == SEALED_UPDATE_OK ? 1500U : 3000U);
}

boot_mode_t start_up(void)
{
	uint8_t ret;
	uint8_t disk_request = maintenance_disk_consume();
#if defined(NX_RAW_BIN_UPDATE)
	uint32_t ulReadNum;
#endif
	pwr_init();
	GD25QXX_Init();
	OLED_Init();
	led_init();
	key_init();
	
	CDC_LED_OFF;
	MSC_LED_OFF;
	HID_LED_OFF;

#if !defined(NX_USB_AUTH_UPDATE) && !defined(NX_RAW_BIN_UPDATE)
	if (disk_request && !sealed_update_pending() && app_image_valid()) {
		/* A live reference keeps the complete NUL-terminated capability in Flash. */
		static const char marker[] = "NXBL-PRIVATE-MSC1";
		OLED_ShowString(0, 0, (uint8_t *)"MAINTENANCE DISK", 8, 1);
		OLED_ShowString(16, 0, (uint8_t *)marker, 8, 1);
		OLED_Refresh();
		return BOOT_MAINTENANCE_DISK; /* No FatFs mount when the PC owns the media. */
	}
#else
	(void)disk_request; /* No maintenance disk or capability marker on these variants. */
#endif
#if defined(NX_USB_AUTH_UPDATE)
	if (flash_words_programmed(SECURE_UPDATE_KEY_ADDRESS, FLASH_APP_ADDR) ||
	    flash_words_programmed(LEGACY_RECORD_BASE, LEGACY_RECORD_END))
		return start_protected_app();
#endif
	
	ret = f_mount(&fs, "0:", 1);
	if(ret != FR_OK)
	{
		OLED_ShowString(56, 0, "FATFS FAIL", 8, 1);
	}
	else
	{
		apply_sealed_update();
	}
/* Plain DAPlink.bin from the USB disk is a development entry; release builds
 * accept only sealed DAPlink.nxu packages. */
#if defined(NX_RAW_BIN_UPDATE)
	if(ret == FR_OK)
	{
		ret = f_open(&fd, "0:/update/DAPlink.bin", FA_READ);
		if(ret == FR_OK)
		{
			update_size = f_size(&fd);
			/* 新增: 更新文件大小硬校验, 防止超过应用区 0x30000 覆盖选择/次数页 */
			if(update_size < 8U || update_size > 0x30000U)
			{
				f_close(&fd);
				OLED_ShowString(0, 0, "BIN SIZE ERR", 8, 1);
				OLED_Refresh();
				return boot_after_update(sealed_update_pending());
			}
			ret = f_stat("0:/update/DAPlink.bin",&bin_log);
			if(ret != FR_OK)
				OLED_ShowString(56, 0, "BIN LOG FAIL", 8, 1);
			f_close(&fd);
		}
		else
		{
			OLED_ShowString(56, 0, "BIN FAIL", 8, 1);
			OLED_Refresh();
			return boot_after_update(sealed_update_pending());
		}
		
		ret = f_open(&fd, "0:/update/log.txt", FA_OPEN_ALWAYS|FA_WRITE|FA_READ);
		if(ret == FR_OK)
		{
			ret = f_read(&fd, data, sizeof(FILINFO), &ulReadNum);
			if(ret == FR_OK && ulReadNum == sizeof(FILINFO))
			{
				old_log = (FILINFO *)data;
				if((old_log->fdate != bin_log.fdate) || (old_log->ftime != bin_log.ftime))
					{
						f_lseek(&fd,0);
						ret = f_write(&fd, &bin_log, sizeof(FILINFO), &ulReadNum);
						OLED_ShowString(0, 0, "APP UPDATE", 8, 1);
						update_flag = 1;

				}
			}
			else
			{
				OLED_ShowString(56, 0, "LOG INIT", 8, 1);
				f_lseek(&fd,0);
				f_write(&fd, &bin_log, sizeof(FILINFO), &ulReadNum);
				update_flag = 1; /* 新日志首次建立时也执行本次更新, 避免格式化后不升级 */
			}
					
			f_close(&fd);
		}
		else
			OLED_ShowString(56, 0, "LOG FAIL", 8, 1);
		
	}
	
	if(((*(vu32*)(FLASH_APP_ADDR+4))&0xFF000000)!=0x08000000) //判断是否有应用程序
	{
		OLED_ShowString(0, 0, "APP UPDATE", 8, 1);
		update_flag = 1;
	}
	memcpy(&bin_log, (char*)data, sizeof(FILINFO));
	if(update_flag == 1)
	{
		sprintf((char*)data, "%d/%d/%d\0", ((bin_log.fdate&0xFE00)>>9)+1980, (bin_log.fdate&0x1E0)>>5, bin_log.fdate&0x1F );
		OLED_ShowString(8, 0, data, 8, 1);
		sprintf((char*)data, "%d:%d:%d\0", (bin_log.ftime&0xF800)>>11, (bin_log.ftime&0x7E0)>>5, (bin_log.ftime&0x1F)*2 );
		OLED_ShowString(16, 0, data, 8, 1);
	}
	
#endif
	OLED_Refresh();
#if defined(NX_RAW_BIN_UPDATE)
	if (update_flag && !sealed_update_pending())
		return BOOT_APP; /* run() installs the development BIN before the jump. */
#endif
	return boot_after_update(sealed_update_pending());
}


void run(void)
{
#if defined(NX_RAW_BIN_UPDATE)
	uint8_t ret;
	uint8_t d;
	uint32_t i;
	uint32_t ulReadNum;
#endif
	while(1)
	{
#if defined(NX_RAW_BIN_UPDATE)
		if(update_flag == 1)
		{
			ret = f_open(&fd, "0:/update/DAPlink.bin", FA_READ);
			if(ret == FR_OK)
			{
				for(i = 0; i < update_size;)
				{
					ret = f_read(&fd, iap_buff, 4*1024, &ulReadNum);
					if(ret == FR_OK)
					{
						iap_write_appbin(FLASH_APP_ADDR + i, iap_buff, ulReadNum);//更新APP程序
						i += ulReadNum;
					}
					else
					{
						OLED_ShowString(48, 0, "FLASH UPDATE FAIL", 8, 1);
						OLED_Refresh();
						while(1)
						{
							//add flash update fail show
						};
					}
						
					
					d = (uint8_t)(i*100.0/update_size);
					d = d < 100 ? d : 100;
					
					sprintf((char*)data, "[%6d/%6d]", i, update_size);
					OLED_ShowString(48, 19, data, 8, 1);
					sprintf((char*)data, "           %3d%% ", d);
					OLED_ShowString(56, 19, data, 8, 1);
					data[(uint8_t)(d/10.0+1)] = '\0';
					OLED_ShowString(56, 19, data, 8, 0);
					OLED_Refresh();
				}
			}
			else
				OLED_ShowString(56, 0, "BIN FAIL", 8, 1);
		}
		if (boot_after_update(sealed_update_pending()) != BOOT_APP)
			return;
#endif
		
		iap_load_app(FLASH_APP_ADDR); //跳转APP程序
		while(1);
	}
}




