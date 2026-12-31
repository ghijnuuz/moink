#ifndef MOINK_DESK_POWER_H
#define MOINK_DESK_POWER_H

#include <stdbool.h>
#include <stdint.h>

/*
 * MoInk Desk 版电源管理（无 Wi-Fi、默认常开不自动关机，R1.5.0+ 按 board_variant.h 编译期固定）：
 *   - 遵循 CONTRACT.md §7.2-§7.3 供电安全契约：
 *       · 有自锁且无倒灌硬件（board_old / fpc_new / fpc_dec）：冷启动立即拉高 MOINK_PIN_SELF_LOCK；
 *       · FPC 老排线（fpc_old，MOINK_FPC_OLD=1）：冷启动走按键判据 + 运行期 200 ms ADC 监控
 *         （>4500 mV 连续 3 次自动释放自锁），避免 USB 向电池倒灌；
 *       · 无自锁硬件（fly / board_new，MOINK_HAS_SELF_LOCK=0）：不操作自锁脚（新整合板 GPIO2
 *         为系统 LED），主动重启走 esp_restart()，长按 3 秒关机退化为按键唤醒深睡；
 *   - 不做空闲自动关机/自动休眠，插 USB 或放 MagSafe 无线充均可长期在线收图；
 *   - 主动重启统一走 desk_power_restart()（有自锁硬件走 100ms 深睡锁存，无自锁硬件走 esp_restart()）；
 *   - 保留手动关机（长按按键 3 秒）与低电保护（脱离 USB 且电池连续低于 3450 mV 时安全关机）。
 */

/* 上电最先调用（NVS 之前）：有自锁硬件冷启动先置低自锁脚防倒灌；无自锁硬件初始化 LED。 */
void desk_power_boot_gpio_init(void);

/* 必须在 settings_init() 之后立即调用：按硬件变体决定自锁或走老排线按键判据。 */
bool desk_power_lock_boot(void);

/* 初始化按键输入（上拉）、电池 ADC、LED 与老排线 USB 电压监控。 */
void desk_power_init(void);

/* 幂等启动老排线 200 ms USB 倒灌监控（非老排线变体为空操作）。 */
void desk_power_usb_monitor_start(void);

/* 当前是否处于 USB 供电态（老排线释放自锁时为 true）。 */
bool desk_power_usb_powered(void);

/* 电池电压 mV（12 次采样中位数，极差 >500mV 或越界判悬空返回 -1）。 */
int desk_power_battery_mv(void);

/* 安全软重启：锁存当前自锁电平 + 100ms 深睡唤醒，整合板不断电、老排线 USB 不倒灌。 */
void desk_power_restart(void);

/* 主动关机：释放 GPIO2 拉低切断 LDO（若无自锁电路则退回深睡，按键可唤醒）。 */
void desk_power_off(void);

/* 长操作（刷屏 / 清残影）期间标记忙碌，避免低电检测在刷屏中途误判。 */
void desk_power_busy_begin(void);
void desk_power_busy_end(void);
bool desk_power_is_busy(void);

#endif /* MOINK_DESK_POWER_H */
