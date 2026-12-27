#ifndef MOINK_DESK_FRAME_H
#define MOINK_DESK_FRAME_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/*
 * MoInk Desk 版流式帧缓冲与显示调度：
 *   - 使用片上静态 DRAM 帧缓冲（106,000 B，零 Flash 擦写磨损，消除高频推图寿命限制，
 *     且避免擦写 Flash 阻塞 BLE 中断）；
 *   - 双击按键离线轮播仍复用原版 8 槽 store 分区与 api=2 帧头契约；
 *   - 采用短临界区状态机 + 接收会话代号（generation），彻底杜绝跨任务释放互斥锁与
 *     提交后被抢占覆盖的竞态，并支持 BLE 收帧空闲超时自动回收与刷屏错误回传。
 */

#define DESK_FRAME_HDR_LEN     16
#define DESK_FRAME_MAGIC0      0xA5
#define DESK_FRAME_MAGIC1      0x5A
#define DESK_FRAME_FMT_VERSION 1

#define DESK_OWNER_NONE        0
#define DESK_OWNER_USB         1
#define DESK_OWNER_BLE         2

/* 初始化 RAM 帧缓冲状态机与显示信号量。 */
void desk_frame_init(void);

/* 阻塞等待下一帧提交（由 frame_task 消费）。 */
void desk_frame_wait(void);

/* 执行一次整屏刷新 + 面板深睡，并记录最后一次刷屏错误码。成功返回 0。 */
int desk_frame_display_now(void);

/* 当前是否正在待刷 / 刷屏 / 清残影（提交帧后立刻为 true，无竞态窗口）。 */
bool desk_frame_busy(void);

/* 最近一次刷屏/槽位显示的返回码（0 = 成功，非 0 = 驱动/显示失败）。 */
int desk_frame_last_error(void);

/* 流式写入 RAM 帧缓冲：
 *   begin(owner, total, wait_ms) -> 返回非 0 会话代号 gen（0 表示忙或参数非法）
 *   append(gen, d, n)            -> 0 成功，-2 会话已过期/被取消，-1 越界
 *   commit_async(gen, w, h)      -> 原子切入 PENDING 状态并唤醒 frame_task
 *   abort(gen)                   -> 安全中止指定会话（任意任务可调用）
 */
uint32_t desk_frame_blob_begin(int owner, size_t total, uint32_t wait_ms);
int      desk_frame_blob_append(uint32_t gen, const void *d, size_t n);
int      desk_frame_blob_commit_async(uint32_t gen, uint16_t w, uint16_t h);
void     desk_frame_blob_abort(uint32_t gen);

/* 安全中止指定通道的在途接收（跨任务安全，例如 USB 解绑时清理 BLE 在途收帧）。 */
void desk_frame_abort_owner(int owner);

/* 回收超时的 BLE 半帧（默认空闲 >10 s）。若发生回收返回 true。 */
bool desk_frame_reap_stale_rx(void);

/* 异步清残影（1..4 轮），忙时返回 -1，成功起任务返回 0。 */
int desk_frame_clear_async(int cycles);

/* 从 store 轮播槽显示指定槽位（供双击按键离线切图）。成功返回 0。 */
int desk_frame_display_slot(int slot);

/* 校验 16 字节标准 MoInk 帧头，解析宽/高/载荷长/CRC16。合法返回 0。 */
int desk_frame_parse_hdr(const uint8_t hdr[DESK_FRAME_HDR_LEN],
                         uint16_t *w, uint16_t *h, uint32_t *len, uint16_t *crc);

/* CRC-16/CCITT-FALSE（poly 0x1021, init 0xFFFF）。 */
uint16_t desk_crc16_update(uint16_t crc, const uint8_t *d, size_t n);

#endif /* MOINK_DESK_FRAME_H */
