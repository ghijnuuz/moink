#ifndef MOINK_DESK_CMD_H
#define MOINK_DESK_CMD_H

#include <stddef.h>
#include <stdint.h>

/*
 * USB 与 BLE 共享的 MOUS 命令处理层（单一真源）：
 *   - 统一处理 PING（含轻量 keepalive 短回包与 live_tag）、CONFIG、CLEAR、WALLPAPER；
 *   - 提供统一的硬件芯片 ID（与蓝牙名 MoInk-XXXX 后缀一致，供客户端跨通道共用缓存）；
 *   - 传输层（usb_frame.c / ble_frame.c）仅负责各自的帧流收发、链路安全与回复发送。
 */

#define DESK_CMD_PING      'P'
#define DESK_CMD_FRAME     'F'
#define DESK_CMD_ABORT     'A'
#define DESK_CMD_CONFIG    'C'
#define DESK_CMD_CLEAR     'K'
#define DESK_CMD_REBOOT    'R'
#define DESK_CMD_BLESEC    'B'
#define DESK_CMD_WALLPAPER 'W'
#define DESK_ARG_KEEP      0xFF

typedef void (*desk_reply_fn)(void *ctx, const char *line);

/* 获取 4 位十六进制芯片后缀（如 "A1B2"，与蓝牙广播名 MoInk-XXXX 一致）。 */
const char *desk_cmd_device_id(void);

/* 格式化完整状态行（不含末尾 '\n'）；mtu_chunk > 0 时附带 mtu=%d（供 BLE）。 */
int desk_cmd_format_status(char *out, size_t cap, int mtu_chunk);

/* 处理 PING：a0==1 为保活续期并回发短报文（含 id/disp/disp_err/wp_act/live/tag）；a0==0 回全量状态。 */
void desk_cmd_handle_ping(desk_reply_fn reply, void *ctx, uint8_t a0, int mtu_chunk);

/* 处理硬件配置（屏型 / 翻转 / 引脚预设）。 */
void desk_cmd_handle_config(desk_reply_fn reply, void *ctx, uint8_t a0, uint8_t a1, uint8_t a2);

/* 处理异步清残影（1..4 轮）。 */
void desk_cmd_handle_clear(desk_reply_fn reply, void *ctx, uint8_t a0);

/* 处理壁纸管理同步路径（0=配置[ext=8B]，1=显示[a1=槽号]，2=删除[a1=槽号]，3=清空）。 */
void desk_cmd_handle_wallpaper(desk_reply_fn reply, void *ctx,
                               uint8_t subcmd, uint8_t a1, uint8_t a2,
                               const uint8_t *ext, size_t ext_len);

#endif /* MOINK_DESK_CMD_H */
