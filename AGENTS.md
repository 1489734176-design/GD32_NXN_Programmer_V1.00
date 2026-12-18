# DAPlink 离线烧录器与 NX Writer

## 先选对工程和版本

| 任务 | 从这里开始 |
|---|---|
| 烧录器应用 | `GD32-HID/GD32-HID/`。看 `DAPlink/src/main.c` 的向量表、任务创建和调度，再看 `USER/APP/run.c` 的 `run_task()`、`mode2()` 和 `channel_burn()`。 |
| 引导程序 | `Bootloader/Bootloader/`。看 `USER/APP/run.c`、`sealed_update.c`、`secure_update.c`。应用起始地址为 `0x0800C000`。 |
| 上位机和镜像服务 | 以下 `tools/` 均指 `GD32-HID/GD32-HID/tools/`。按功能看 `full_writer.py`、`customer_writer.py`、`remote_image_*.py` 与 `windows_release/`。 |
| 算法和参考资料 | `资料/烧录算法转换工具/烧录算法转换工具/`、`资料/_Template-opt/`、`资料/G0001-FLM/APP/flash_loader.c`。标准 FLM 版及旧文件系统镜像只供对照。 |

- 先分清客户程序、烧录器应用、引导程序和上位机。修改指定一端时，检查关联接口，保留其他端的现有行为。区分开发版、客户版和 NoDisk 等发布目标。核对 `windows_release/release_policy.py`、`windows_release/build.py` 和现有配对要求，保留原版本和既有批次。
- 新版本放独立目录。交付物按角色检查文件清单、版本、目标、校验值和实际路径。禁止把工位私有目录、密钥、原始客户固件或调试数据带进客户包、截图或日志。未明确要求时不重新配对、不发布、不清空设备。

## 维护固件、显示和数据格式

- 修改原始 `.c`、`.h` 时，给函数头、参数和改动逻辑加中文注释。逐文件核实编码。当前应用的 `USER/APP/run.c`、`USER/BSP/font.h` 和 `ui_chinese_font.h` 为 UTF-8，Bootloader 的 `USER/APP/run.c`、`USER/BSP/font.h` 与应用 USB 库的 `usbd_custombulk.c/.h` 为 GBK。保留原换行和编码。
- 两个 Bootloader 目标都直接编入应用目录下的 `USER/BSP/bsp_lcd.c`、`USER/BSP/bsp_spi0_bus.c` 和 `USER/APP/quota_auth.c`。改动这些共用文件时核对应用和两种引导的影响，验证时分别记录目标。
- 屏幕文字的字节编码与源码编码分开处理。沿 `run.c` → `BSP/bsp_oled.c` → `bsp_lcd.c` 检查。固定中文字形看 `ui_chinese_font.h`，动态说明与文件名看 `tools/note_font.py` 和 `UI_SetDynamicGlyphs()`。按现有 GBK 字节约定核对缺字回退、完整字符换行及边界，区分 NXNF 说明和 NXFN 文件名。开机图路径为 `0:/system/boot_logo.bin`。
- 烧录流程对照 `USER/DAPlink/SWD_flash.c`、`SWD_host.c`、`SWD_opt.c`。A、B 两通道均有执行逻辑，按 `DAP_config.h` 核对 SWCLK、SWDIO、nRESET，分别为 A 的 PA15、PC10、PC12 和 B 的 PB15、PC6、PC8。核查单通道、双通道、重试与失败退出，不假设 B 始终开启。
- 区分目标芯片的 OPT/RDP 读保护、烧录资产的封装校验和烧录器自身升级。目标 RAM 执行的 FLM 算法经转换后由设备读取，`flm2c_opt.py` 必须与 `USER/ALGO/flash_blob.h` 的字段顺序、偏移和长度一致。普通头 `program_target_t` 为 14 个字段、56 字节，扩展头 `program_target_ext_t` 为 17 个字段、68 字节，增加 `opt_program`、`opt_addr`、`opt_size`。修改时同时检查两种格式和 `target_opt_program_ext()` 的调用条件。
- 镜像导入看 `tools/remote_image_device.py` 的 `install_image()`，以及 `USER/APP/` 下的 `image_task.c`、`sealed_asset.c`、`selection_store.c` 和 `burn_quota*.c`。区分显示名、物理文件名、槽位、版本和次数。核对 `0:/download/firmware/` 的算法、`0:/download/bin/` 的程序与可选 `_opt.bin`。覆盖重新导入、切换槽位、校验失败、断电恢复和次数边界，确认失败不会误报成功。
- 应用的 USB 描述符见 `hidmsccdc/usbd_composite.c`，VID/PID 为 `28E9:128A`。在线 HID 受 `USER/APP/firmware_features.h` 中 `DAP_ONLINE_ENABLE` 控制。常规文件传输走 WinUSB，应用升级从 `tools/firmware_upgrade.py` 的 `upgrade_firmware()` 查到引导端 `USER/APP/sealed_update.h`，核对 `0:/update/DAPlink.nxu` 和结果文件 `0:/update/result.txt`。区分生产引导与维护引导，勿把裸 BIN 拖盘当作量产升级方法。

## 构建和验证

- 两个固件工程相对各自目录均为 `DAPlink/MDK-ARM/DAPlink.uvprojx`。**只用 AC5（armcc）**，检查目标 `uAC6=0`、ARMCC V5 和本次构建日志，不用 AC6 或 armclang 替代。应用目标为 `DAPlink`，引导目标为 `DAPlink` 或 `DAPlink-USBDISK`。以工程路径和目标共同识别同名产物。保留引导工程的 `keil_bootloader.py` 构建后处理，模板文件不可直接交付。
- 上位机使用 `tools/.venv` 的 Python 3.12。Windows 用 `run.bat`，Git Bash 用 `run.sh`，当前都启动 `full_writer.py`。中文路径下注意 Qt 插件路径。按改动选择离线测试，先读入口，部分文件有独立 `main()`，仅跑 unittest 自动发现会漏测。
- 在 `tools/` 中可用 `.\.venv\Scripts\python.exe -B test_note_font.py` 查字库，用 `.\.venv\Scripts\python.exe -B test_image_protocol.py` 查镜像协议。镜像流程、固件升级、配对与发布另查 `test_remote_image_flow.py`、`test_firmware_upgrade.py`、`test_release_pair.py`、`windows_release/test_release.py`。使用隔离样本和测试目录，不碰工位真实材料。
- 纯规则或注释变更查差异和编码。涉及硬件时分开报告离线测试、AC5 编译和上板实测。未实测时给出最小复现步骤、屏幕预期、设备状态和失败恢复检查点。
