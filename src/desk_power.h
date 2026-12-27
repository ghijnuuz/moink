#ifndef MOINK_DESK_POWER_H
#define MOINK_DESK_POWER_H

#include <stdbool.h>
#include <stdint.h>

/*
 * MoInk Desk 版电源管理（无 Wi-Fi、默认常开不自动关机）：
 *   - 遵循 CONTRACT.md §7.2-§7.3 供电安全契约：
 *       · 整合板 / 默认档 / 新排线 / 自定义：硬件侧无倒灌路径，冷启动立即拉高 GPIO2 自锁；
 *       · FPC 老排线（preset=1 && line_ver=0）：无反向阻断，冷启动走按键判据 + 运行期 200 ms
 *         ADC 监控（>4500 mV 连续 3 次自动释放 GPIO2），避免 USB 向电池倒灌；
 *   - 不做空闲自动关机/自动休眠，插 USB 或放 MagSafe 无线充均可长期在线收图；
 *   - 主动重启一律走 desk_power_restart()（深睡 100ms 锁存当前 s_lock_want 电平），
 *     绝不调用 esp_restart()，避免整合板重启瞬间失电或老排线 USB 态误导通；
 *   - 保留手动关机（长按按键 3 秒）与低电保护（脱离 USB 且电池连续低于 3450 mV 时安全关机）。
 */

/* 上电最先调用（NVS 之前）：冷启动先把 GPIO2 置低防老排线倒灌；软重启/深睡唤醒保留 hold。 */
void desk_power_boot_gpio_init(void);

/* 必须在 settings_init() 之后立即调用：按硬件档位决定自锁或走老排线按键判据。 */
bool desk_power_lock_boot(void);

/* 初始化按键输入（上拉）、电池 ADC 与老排线 USB 电压监控。 */
void desk_power_init(void);

/* 幂等启动/刷新老排线 200 ms USB 倒灌监控（切换 preset 到老排线时亦可调用）。 */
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
