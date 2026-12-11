/* 应用状态：2为竖屏主界面、3为手动固件列表、4为内部烧录执行；烧录和结果留在主界面。 */
#ifndef __RUN_H__
#define __RUN_H__

#include "firmware_features.h"
#include "main.h"


typedef struct
{	
	uint8_t mode; //状态2:主界面（USB后台通信），3:固件列表，4:执行烧录；0/1不再使用
	uint8_t head;
	
	uint8_t bin_name[32];					//用于记录bin文件名
	uint8_t firmware_name[32];		//用于记录算法文件名
	uint8_t opt_enable;						/* 1: 上位机已导入OPT文件，需要编程OPT；0: 跳过OPT */
	
/* 在线仿真专用部分：宏为0时不编译；离线SWD/OPT及WinUSB传输继续保留。 */
#if DAP_ONLINE_ENABLE
	uint8_t hid_led_blink;
#endif
	uint8_t cb_led_blink;
	uint8_t cdc_led_blink;
	
/* 在线仿真专用部分：宏为0时不编译；离线SWD/OPT及WinUSB传输继续保留。 */
#if DAP_ONLINE_ENABLE
	uint16_t hid_cnt;
#endif
	uint16_t cb_cnt;
	uint16_t cdc_cnt;
/* 在线仿真专用部分：宏为0时不编译；离线SWD/OPT及WinUSB传输继续保留。 */
#if DAP_ONLINE_ENABLE
	uint16_t hid_max;
	uint16_t cb_max;
	uint16_t cdc_max;
	
	uint8_t hid_d[10];
	uint8_t cb_d[10];
	uint8_t cdc_d[10];
#endif
	
}app_TypeDef;

extern usb_dev usb_hid;
extern app_TypeDef app_data;
/* 实际目标烧录占用标志；结果页面不占用USB文件服务。 */
extern volatile uint8_t g_programming_active;
/* 主任务在修改文件前持久化不可烧录状态；失败返回0并拒绝文件变更。 */
uint8_t app_selection_invalidate(void);
/* 应用指定镜像：校验算法/固件/OPT/SUM/次数，保存选择并更新当前镜像。
 * id - 0..99；IMAGE_ID_NONE 表示清空选择。
 * 返回 - IMG_OK 或 image_task.h 中的 IMG_ERR_*。 */
uint8_t image_apply(uint8_t id);
/* 烧录器固件升级只在待机主界面进行：不在固件/镜像列表和烧录耗时页，也没有烧录。
 * 返回 - 1=可以接收升级包，0=不在主界面或正在烧录 */
uint8_t app_fw_update_ready(void);
/* A wipe may repair a bad selection journal, but never interrupt programming. */
uint8_t app_storage_wipe_ready(void);
/* 在线仿真专用部分：宏为0时不编译；离线SWD/OPT及WinUSB传输继续保留。 */
#if DAP_ONLINE_ENABLE
extern EventGroupHandle_t  EventGroupHandle;
#endif

/* 初始化硬件并创建任务；循环先处理上位机延后请求，再运行当前界面/烧录状态机。 */
void run_task(void *pvParameters);
/* 启动时挂载文件系统，恢复选择和次数，直接绘制固定主界面。 */
void start_page(void);
/* 启动程序读取应用升级文件并写入应用分区，显示进度，随后跳转应用。 */
void run(void);

#endif

