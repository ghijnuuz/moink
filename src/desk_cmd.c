#include "desk_cmd.h"
#include "ble_frame.h"
#include "board_variant.h"
#include "desk_frame.h"
#include "desk_power.h"
#include "desk_wallpaper.h"
#include "epd_drv.h"
#include "settings.h"
#include "store.h"
#include "usb_frame.h"
#include "version.h"

#include "esp_mac.h"
#include "esp_system.h"

#include <inttypes.h>
#include <stdarg.h>
#include <stdio.h>

/* 兼容 R1.4.x 客户端的只读 preset 映射（R1.5.0+ 引脚已由 MOINK_HW 编译期固定）。 */
#if MOINK_HW == MOINK_HW_FLY
#define DESK_LEGACY_PRESET 0u
#elif MOINK_HW == MOINK_HW_FPC_OLD || MOINK_HW == MOINK_HW_FPC_NEW || MOINK_HW == MOINK_HW_FPC_DEC
#define DESK_LEGACY_PRESET 1u
#else
#define DESK_LEGACY_PRESET 2u
#endif

static char s_dev_id[8] = "";

static void replyf(desk_reply_fn fn, void *ctx, const char *fmt, ...)
{
    if (!fn) return;
    char buf[384];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    if (n <= 0) return;
    if ((size_t)n >= sizeof(buf)) buf[sizeof(buf) - 1] = '\0';
    fn(ctx, buf);
}

const char *desk_cmd_device_id(void)
{
    if (s_dev_id[0] == '\0') {
        uint8_t mac[6] = {0};
        if (esp_read_mac(mac, ESP_MAC_BT) == ESP_OK) {
            snprintf(s_dev_id, sizeof(s_dev_id), "%02X%02X",
                     (unsigned)mac[4], (unsigned)mac[5]);
        } else {
            snprintf(s_dev_id, sizeof(s_dev_id), "DESK");
        }
    }
    return s_dev_id;
}

int desk_cmd_format_status(char *out, size_t cap, int mtu_chunk)
{
    const moink_settings_t *st = settings_get();
    desk_wp_status_t wp;
    desk_wallpaper_get_status(&wp);
    unsigned long long tag = wp.live_shown ? (unsigned long long)wp.live_tag : 0ULL;
    char mtu_buf[16] = "";
    if (mtu_chunk > 0) {
        snprintf(mtu_buf, sizeof(mtu_buf), " mtu=%d", mtu_chunk);
    }

    return snprintf(
        out, cap,
        "MOINK_USB PONG id=%s ver=%s-desk api=%d hw=%s has_lock=%d panel=%s preset=%u vrot=%u "
        "disp=%d disp_err=%d bat_mv=%d heap=%u usb=%d ble=1 ble_sec=%s bonded=%d%s "
        "wp_cnt=%d wp_cur=%d wp_act=%d wp_idle=%lu wp_rot=%lu live=%d tag=%016llX",
        desk_cmd_device_id(),
        MOINK_VERSION,
        MOINK_API_VERSION,
        MOINK_HW_ID,
        MOINK_HAS_SELF_LOCK,
        epd_panel_name((epd_panel_t)st->panel),
        (unsigned)DESK_LEGACY_PRESET,
        (unsigned)st->vrot,
        desk_frame_busy() ? 1 : 0,
        desk_frame_last_error(),
        desk_power_battery_mv(),
        (unsigned)esp_get_free_heap_size(),
        usb_frame_host_connected() ? 1 : 0,
        ble_frame_pin_enabled() ? "pin" : "just_works",
        ble_frame_bonded_count(),
        mtu_buf,
        wp.count,
        wp.cur,
        wp.active ? 1 : 0,
        (unsigned long)wp.idle_s,
        (unsigned long)wp.rot_s,
        wp.live_shown ? 1 : 0,
        tag
    );
}

void desk_cmd_handle_ping(desk_reply_fn reply, void *ctx, uint8_t a0, int mtu_chunk)
{
    if (a0 == 1) {
        desk_wallpaper_on_keepalive();
        desk_wp_status_t wp;
        desk_wallpaper_get_status(&wp);
        unsigned long long tag = wp.live_shown ? (unsigned long long)wp.live_tag : 0ULL;
        /* 轻量保活短报文（~76 B，含 live 与 64 位内容摘要 tag；BLE 侧按 MTU-3 分片并以 '\n' 重组） */
        replyf(reply, ctx,
               "MOINK_USB PONG id=%s disp=%d disp_err=%d wp_act=%d live=%d tag=%016llX\n",
               desk_cmd_device_id(),
               desk_frame_busy() ? 1 : 0,
               desk_frame_last_error(),
               wp.active ? 1 : 0,
               wp.live_shown ? 1 : 0,
               tag);
        return;
    }

    char info[384];
    desk_cmd_format_status(info, sizeof(info), mtu_chunk);
    replyf(reply, ctx, "%s\n", info);
}

void desk_cmd_handle_config(desk_reply_fn reply, void *ctx, uint8_t a0, uint8_t a1, uint8_t a2)
{
    if (!desk_frame_nvs_write_begin()) {
        replyf(reply, ctx, "MOINK_USB ERR busy\n");
        return;
    }

    /* R1.5.0+ 引脚表由 MOINK_HW 编译期固定：校验在任何写入之前执行，保持原子性。
       若客户端仍传历史 preset 且与本镜像一致则平滑兼容；不同则返回 hw_fixed。 */
    if (a2 != DESK_ARG_KEEP && a2 != DESK_LEGACY_PRESET) {
        desk_frame_nvs_write_end();
        replyf(reply, ctx, "MOINK_USB ERR hw_fixed\n");
        return;
    }

    if (a0 == 0xFE) {
        settings_set_setup_done(1);
    } else if (a0 != DESK_ARG_KEEP) {
        uint8_t panel = a0 & 0x7F;
        if (panel >= EPD_PANEL_COUNT) {
            desk_frame_nvs_write_end();
            replyf(reply, ctx, "MOINK_USB ERR bad_panel\n");
            return;
        }
        settings_set_panel(panel);
        epd_set_panel((epd_panel_t)panel);
        if (a0 & 0x80) settings_set_setup_done(1);
    }

    if (a1 != DESK_ARG_KEEP) {
        uint8_t vrot = a1 ? 1 : 0;
        settings_set_vrot(vrot);
        epd_set_vrot(vrot != 0);
    }

    const moink_settings_t *st = settings_get();
    desk_frame_nvs_write_end();
    replyf(reply, ctx,
           "MOINK_USB OK panel=%s vrot=%u hw=%s preset=%u reboot_needed=0\n",
           epd_panel_name((epd_panel_t)st->panel),
           (unsigned)st->vrot,
           MOINK_HW_ID,
           (unsigned)DESK_LEGACY_PRESET);
}

void desk_cmd_handle_clear(desk_reply_fn reply, void *ctx, uint8_t a0)
{
    int cycles = (a0 >= 1 && a0 <= 4) ? (int)a0 : 2;
    int r = desk_frame_clear_async(cycles);
    if (r == -1)      replyf(reply, ctx, "MOINK_USB ERR busy\n");
    else if (r != 0)  replyf(reply, ctx, "MOINK_USB ERR oom\n");
    else              replyf(reply, ctx, "MOINK_USB OK clearing cycles=%d\n", cycles);
}

void desk_cmd_handle_wallpaper(desk_reply_fn reply, void *ctx,
                               uint8_t subcmd, uint8_t a1, uint8_t a2,
                               const uint8_t *ext, size_t ext_len)
{
    (void)a2;
    if (subcmd == 0) {
        if (!ext || ext_len < 8) {
            replyf(reply, ctx, "MOINK_USB ERR bad_arg\n");
            return;
        }
        uint32_t idle_s = ((uint32_t)ext[0] << 24) | ((uint32_t)ext[1] << 16) |
                          ((uint32_t)ext[2] << 8) | ext[3];
        uint32_t rot_s  = ((uint32_t)ext[4] << 24) | ((uint32_t)ext[5] << 16) |
                          ((uint32_t)ext[6] << 8) | ext[7];
        int rc = desk_wallpaper_set_config(idle_s, rot_s);
        if (rc == -1) {
            replyf(reply, ctx, "MOINK_USB ERR bad_arg\n");
            return;
        }
        if (rc == -3) {
            replyf(reply, ctx, "MOINK_USB ERR busy\n");
            return;
        }
        if (rc != 0) {
            replyf(reply, ctx, "MOINK_USB ERR nvs\n");
            return;
        }
        desk_wp_status_t wp;
        desk_wallpaper_get_status(&wp);
        replyf(reply, ctx,
               "MOINK_USB OK wp_idle=%lu wp_rot=%lu wp_cnt=%d wp_cur=%d wp_act=%d\n",
               (unsigned long)wp.idle_s, (unsigned long)wp.rot_s,
               wp.count, wp.cur, wp.active ? 1 : 0);
    } else if (subcmd == 1) {
        if (a1 != 0xFFu && a1 >= STORE_SLOT_MAX) {
            replyf(reply, ctx, "MOINK_USB ERR bad_slot\n");
            return;
        }
        int shown = 0;
        int rc = desk_wallpaper_show_slot_async(a1, &shown);
        if (rc == -1)      replyf(reply, ctx, "MOINK_USB ERR empty\n");
        else if (rc == -2) replyf(reply, ctx, "MOINK_USB ERR bad_slot\n");
        else if (rc == -3) replyf(reply, ctx, "MOINK_USB ERR busy\n");
        else {
            int cnt = 0;
            store_meta_get(&cnt, NULL);
            replyf(reply, ctx, "MOINK_USB OK slot=%d wp_cnt=%d\n", shown, cnt);
        }
    } else if (subcmd == 2) {
        if (a1 >= STORE_SLOT_MAX) {
            replyf(reply, ctx, "MOINK_USB ERR bad_slot\n");
            return;
        }
        int cnt = 0, cur = 0;
        int rc = desk_frame_store_delete_sync((int)a1, &cnt, &cur);
        if (rc == STORE_DEL_OK) {
            replyf(reply, ctx, "MOINK_USB OK deleted=%u wp_cnt=%d wp_cur=%d\n",
                   (unsigned)a1, cnt, cur);
        } else if (rc == STORE_DEL_EBUSY) {
            replyf(reply, ctx, "MOINK_USB ERR busy\n");
        } else if (rc == STORE_DEL_EBAD) {
            replyf(reply, ctx, "MOINK_USB ERR bad_slot\n");
        } else {
            replyf(reply, ctx, "MOINK_USB ERR flash\n");
        }
    } else if (subcmd == 3) {
        int rc = desk_frame_store_clear_sync();
        if (rc == -1) {
            replyf(reply, ctx, "MOINK_USB ERR busy\n");
        } else if (rc != 0) {
            replyf(reply, ctx, "MOINK_USB ERR nvs\n");
        } else {
            replyf(reply, ctx, "MOINK_USB OK wp_cnt=0 wp_cur=0\n");
        }
    } else {
        replyf(reply, ctx, "MOINK_USB ERR bad_subcmd\n");
    }
}
