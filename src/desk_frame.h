#ifndef MOINK_DESK_FRAME_H
#define MOINK_DESK_FRAME_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/*
 * MoInk Desk 版统一串行帧缓冲、图库与显示调度：
 *   - 片上静态 DRAM 帧缓冲（106,000 B，实时推图零 Flash 擦写磨损）；
 *   - 全部显示与 store 变更由单一状态机 + frame_task 串行保护；
 *   - 维护轻量停机门禁 s_quiescing 与持久化写入计数 s_nvs_writers，关机/重启/复位前
 *     有界等待在途 Flash/NVS 落盘结束。
 */

#define DESK_FRAME_HDR_LEN     16
#define DESK_FRAME_MAGIC0      0xA5
#define DESK_FRAME_MAGIC1      0x5A
#define DESK_FRAME_FMT_VERSION 1

#define DESK_OWNER_NONE        0
#define DESK_OWNER_USB         1
#define DESK_OWNER_BLE         2

typedef void (*desk_save_done_fn)(void *ctx, int rc, int slot, int wp_cnt,
                                  uint32_t payload_len, uint16_t crc,
                                  bool shown);

/* 初始化 RAM 帧缓冲状态机与显示信号量。 */
void desk_frame_init(void);

/* 阻塞等待下一项任务提交（由 frame_task 消费）。 */
void desk_frame_wait(void);

/* 消费一项待执行帧/图库/显示任务，由 frame_task 调用。 */
int desk_frame_process_pending(void);

/* 当前是否正在保存 / 图库变更 / 待刷 / 刷屏 / 清残影。 */
bool desk_frame_busy(void);

/* 当前状态机是否完全空闲（且未进入 quiesce）。 */
bool desk_frame_is_idle(void);

/* 当前是否处于停机/复位门禁状态。 */
bool desk_frame_is_quiescing(void);

/* 最近一次刷屏/槽位显示的返回码（0 = 成功，非 0 = 驱动/显示失败）。 */
int desk_frame_last_error(void);

/* 持久化写入登记（供 CONFIG / WALLPAPER config / BLESEC / 刷后 store_meta_set 使用）：
 * 停机期间返回 false 拒绝新写入；成功返回 true 并自动计入电源忙保护。 */
bool desk_frame_nvs_write_begin(void);
void desk_frame_nvs_write_end(void);

/* 独占停机门禁（关机 / 重启 / 恢复出厂前调用）：
 *   begin_quiesce(ms, wait_all) -> 原子置位 s_quiescing 并有界等待在途写入完成；
 *                                  已被占用或超时时自动释放并返回 false。
 *   end_quiesce()               -> 复位失败保持运行时解除停机门禁。
 *   lowbat_quiesce(ms)          -> 低电保护专用：强制置位 s_quiescing 并有界等待写入完成。 */
bool desk_frame_begin_quiesce(uint32_t wait_ms, bool wait_all);
void desk_frame_end_quiesce(void);
void desk_frame_lowbat_quiesce(uint32_t wait_ms);

/* 流式写入 RAM 帧缓冲 */
uint32_t desk_frame_blob_begin(int owner, size_t total, uint32_t wait_ms);
int      desk_frame_blob_append(uint32_t gen, const void *d, size_t n);
int      desk_frame_blob_commit_async(uint32_t gen, uint16_t w, uint16_t h);

/* 同步存入壁纸（供 USB 独立任务调用）。 */
int desk_frame_blob_save_wallpaper(uint32_t gen, uint16_t w, uint16_t h,
                                   bool show_now, int *out_slot, int *out_cnt,
                                   bool *out_shown);

/* 异步投递给 frame_task 写入 Flash 并回调通知（供 BLE 使用，避免阻塞 NimBLE 主任务）。 */
int desk_frame_blob_save_wallpaper_async(uint32_t gen, uint16_t w, uint16_t h,
                                         bool show_now, uint16_t crc,
                                         desk_save_done_fn done_cb, void *cb_ctx);
void desk_frame_blob_abort(uint32_t gen);

/* 安全中止指定通道的在途接收（跨任务安全）。 */
void desk_frame_abort_owner(int owner);

/* 回收超时的 BLE 半帧（默认空闲 >10 s）。若发生回收返回 true。 */
bool desk_frame_reap_stale_rx(void);

/* 异步清残影（1..4 轮），忙/关机中返回 -1，成功入队返回 0。 */
int desk_frame_clear_async(int cycles);

/* 原子预留并异步显示指定槽位壁纸（slot=0xFF 表示下一张，优先基于有效 shown_slot）。 */
int desk_frame_display_slot_async(uint8_t slot, bool from_auto, bool expected_active, int *out_slot);

/* 串行化删除 / 清空 store 元数据（O(1) 纯 NVS 提交，USB/BLE 共享）。 */
int desk_frame_store_delete_sync(int slot, int *out_cnt, int *out_cur);
int desk_frame_store_clear_sync(void);

/* 恢复出厂时在停机门禁下清除 store RAM 与 "store" NVS 命名空间，成功返回 0。 */
int desk_frame_factory_reset_store(void);

/* 校验 16 字节标准 MoInk 帧头，解析宽/高/载荷长/CRC16。合法返回 0。 */
int desk_frame_parse_hdr(const uint8_t hdr[DESK_FRAME_HDR_LEN],
                         uint16_t *w, uint16_t *h, uint32_t *len, uint16_t *crc);

/* CRC-16/CCITT-FALSE（poly 0x1021, init 0xFFFF）。 */
uint16_t desk_crc16_update(uint16_t crc, const uint8_t *d, size_t n);

/* 64 位 FNV-1a 内容摘要（与 Python frame_tag64_hex 位级一致；永不返回 0）。 */
uint64_t desk_frame_hash64(const uint8_t *d, size_t n);

#endif /* MOINK_DESK_FRAME_H */
