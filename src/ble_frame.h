#ifndef MOINK_BLE_FRAME_H
#define MOINK_BLE_FRAME_H

#include <stdbool.h>
#include <stdint.h>

/*
 * MoInk Desk 版 BLE 5.0 (NimBLE) 加密 GATT 收帧与控制服务。
 *
 * 安全模型（默认模式 A，支持切换模式 B）：
 *   - 强制 BLE 5.0 LE Secure Connections（ECDH P-256 + AES-128-CCM）+ Bonding；
 *   - 所有特征值（INFO / CTRL / DATA / STATUS）均要求链路已加密且来自已绑定主机；
 *   - 单机绑定锁定（MAX_BONDS=1，拒绝淘汰旧绑定）：首次绑定 1 台 Mac 后拒绝陌生设备抢绑；
 *   - 模式 A（默认，未设 PIN）：Just Works 免输码配对 + 加密绑定锁定；
 *   - 模式 B（设置 6 位 PIN 000000..999999）：Passkey Entry + MITM 校验 + 加密绑定锁定。
 */

#define BLE_PIN_NONE 0xFFFFFFFFu

void ble_frame_start(void);
bool ble_frame_connected(void);

/* 查询当前 BLE 安全状态：是否启用 6 位 PIN 模式、已绑定主机数（0 或 1）。 */
bool ble_frame_pin_enabled(void);
int  ble_frame_bonded_count(void);

/* 切换到模式 B（6 位 PIN 0..999999，自动清除旧绑定要求重新 MITM 配对）。成功返回 0。 */
int  ble_frame_set_pin(uint32_t pin);

/* 切回模式 A（免码 Just Works，自动清除旧绑定）。成功返回 0。 */
int  ble_frame_clear_pin(void);

/* 仅清除当前绑定（保持当前模式 A/B 不变，用于换绑新 Mac）。成功返回 0。 */
int  ble_frame_unpair(void);

/* 恢复出厂：清除绑定与 PIN 并返回结果（0=成功，-1=失败）。 */
int  ble_frame_factory_reset(void);

#endif /* MOINK_BLE_FRAME_H */
