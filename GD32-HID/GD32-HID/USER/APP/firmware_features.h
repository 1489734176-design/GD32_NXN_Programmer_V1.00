/* 烧录器应用的编译开关，分别控制在线仿真和离线主固件的传输顺序。 */
#ifndef FIRMWARE_FEATURES_H
#define FIRMWARE_FEATURES_H

/* 在线仿真总开关：0=仅离线烧录器+USB文件传输/CDC；1=额外启用CMSIS-DAP HID。
 * 两种配置都保留SWD，离线Flash/OPT编程依赖它。
 * 可在Keil编译器预定义宏里覆盖；工程未指定时默认0（关闭在线仿真）。 */
#ifndef DAP_ONLINE_ENABLE
#define DAP_ONLINE_ENABLE 0
#endif

/* 编译期检查：该开关仅允许0或1，其他数值报错。 */
#if (DAP_ONLINE_ENABLE != 0) && (DAP_ONLINE_ENABLE != 1)
#error "DAP_ONLINE_ENABLE must be 0 or 1"
#endif

/* 离线主固件的写入和读回顺序：1 每次按通道打乱，0 按地址递增。此功能不加密 SWD 数据。 */
#ifndef SWD_SHUFFLE_ENABLE
#define SWD_SHUFFLE_ENABLE 1
#endif

#if (SWD_SHUFFLE_ENABLE != 0) && (SWD_SHUFFLE_ENABLE != 1)
#error "SWD_SHUFFLE_ENABLE must be 0 or 1"
#endif

#endif /* FIRMWARE_FEATURES_H */
