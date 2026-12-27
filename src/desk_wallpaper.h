#ifndef MOINK_DESK_WALLPAPER_H
#define MOINK_DESK_WALLPAPER_H

#include <stdbool.h>
#include <stdint.h>

/*
 * MoInk Desk 空闲壁纸与轮换状态机：
 *   - 壁纸复用原版 8 槽 store 分区（128 KB/槽），不改 partitions.csv，与原版图库完全互通；
 *   - 满 8 张时拒绝写入（STORE_ERR_FULL），提示先删除或清空；
 *   - 出厂默认策略：idle_s = 0（关闭）、rot_s = 1800（30 分钟轮换）；
 *   - 独立配置写锁 s_cfg_mtx 串行化 NVS 写入，RAM 状态锁 s_mtx 仅做微秒级读写，
 *     避免慢 NVS 阻塞刷屏与插删槽回调；
 *   - 记录当前屏幕上实时看板的 64 位 FNV-1a 内容摘要 live_tag，供客户端零误差判重。
 */

#define DESK_WP_DEFAULT_IDLE_S  0u
#define DESK_WP_DEFAULT_ROT_S   1800u
#define DESK_WP_MIN_SEC         30u
#define DESK_WP_MAX_SEC         (7u * 86400u)
#define DESK_WP_KEEP_U32        0xFFFFFFFFu

typedef struct {
    int      count;      /* 当前已存壁纸数 0..8 */
    int      cur;        /* 若 active=true 为当前屏幕展示槽号，否则为图库游标 0..count-1 */
    bool     active;     /* true = 最近一次成功刷上屏的是有效壁纸槽 */
    bool     live_shown; /* true = 本次开机以来最近一次成功刷上屏的是实时推图看板 */
    uint64_t live_tag;   /* 最近一次成功刷上屏的实时帧 64 位 FNV-1a 摘要（0 表示无实时帧） */
    uint32_t idle_s;     /* 无推送自动切壁纸超时（0 = 关闭） */
    uint32_t rot_s;      /* 壁纸态自动轮换间隔（0 = 固定单张不换） */
} desk_wp_status_t;

/* 初始化 NVS 配置与运行态（必须在 store_init() 之后调用）。 */
void desk_wallpaper_init(void);

/* 获取当前壁纸状态快照（微秒级状态锁，不被慢 NVS 阻塞）。 */
void desk_wallpaper_get_status(desk_wp_status_t *out);

/* 返回当前屏幕实际展示的壁纸槽号（0..count-1），未处于有效壁纸态返回 -1。 */
int desk_wallpaper_current_shown_slot(void);

/* 修改并持久化空闲超时与轮换间隔（传 DESK_WP_KEEP_U32 保持原值）。
 * 返回：0 成功，-1 越界，-2 NVS 失败，-3 关机/复位停机中或忙。 */
int desk_wallpaper_set_config(uint32_t idle_s, uint32_t rot_s);

/* 开始刷屏/清残影瞬间清空旧 live_shown 与 live_tag，杜绝刷屏中 PING 报出旧帧摘要。 */
void desk_wallpaper_on_display_started(void);

/* 仅当实时推图刷屏成功（r==0）后调用：清除壁纸态、标记 live_shown=true、记录 live_tag、重置空闲计时。 */
void desk_wallpaper_on_live_displayed(uint64_t live_tag);

/* 仅当壁纸槽刷屏成功（r==0）后调用：记录实际展示槽号、清除 live_shown/live_tag、重置轮换计时。 */
void desk_wallpaper_on_shown(int slot);

/* 清残影完成后调用：清除壁纸态与 live_shown/live_tag。 */
void desk_wallpaper_on_cleared(void);

/* 收到客户端显式保活（CMD_PING a0=1）-> 若未进入壁纸态则续期空闲计时。 */
void desk_wallpaper_on_keepalive(void);

/* 自动切壁纸或轮换刷屏失败时退避 60s，避免每 2s 紧循环重试。 */
void desk_wallpaper_on_auto_display_failed(bool was_active);

/* 图库增删清后的纯内存状态同步（维护 s_shown_slot 与逻辑槽号一致）。 */
void desk_wallpaper_on_slot_inserted(int inserted_slot);
void desk_wallpaper_on_slot_deleted(int deleted_slot);
void desk_wallpaper_on_store_cleared(void);

/* 供 frame_task 执行自动切壁纸/轮换任务前复核策略开关与保活计时是否仍满足条件。 */
bool desk_wallpaper_auto_still_due(bool expected_active);

/* 异步显示指定槽位壁纸（slot=0xFF 表示下一张，优先基于有效 shown_slot 推进）。 */
int desk_wallpaper_show_slot_async(uint8_t slot, int *out_slot);

/* 供双击按键调用：异步切换到下一张壁纸。 */
void desk_wallpaper_show_next_async(void);

/* 每 2 秒由后台巡检调用：检查是否触发空闲切壁纸或定时轮换。 */
void desk_wallpaper_tick(void);

/* 20 秒长按恢复出厂时清除 "desk_wp" NVS 并重置默认策略，成功返回 0。 */
int desk_wallpaper_factory_reset(void);

#endif /* MOINK_DESK_WALLPAPER_H */
