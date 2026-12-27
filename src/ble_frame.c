#include "ble_frame.h"
#include "desk_cmd.h"
#include "desk_frame.h"
#include "desk_power.h"
#include "desk_wallpaper.h"
#include "store.h"

#include "esp_log.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "nvs.h"

#include "host/ble_att.h"
#include "host/ble_gap.h"
#include "host/ble_gatt.h"
#include "host/ble_hs.h"
#include "host/ble_sm.h"
#include "host/ble_store.h"
#include "host/util/util.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

extern void ble_store_config_init(void);

static const char *TAG = "ble_frame";

#define BLE_NVS_NS      "desk_ble"
#define BLE_NVS_KEY_PIN "pin"

/* 自定义 128-bit UUID（小端序存储）：
 * Service : 6d6f696e-6b00-4000-8000-000000000001 ("moink")
 * INFO    : 6d6f696e-6b00-4000-8000-000000000002 (Read, Encrypted)
 * CTRL    : 6d6f696e-6b00-4000-8000-000000000003 (Write, Encrypted)
 * DATA    : 6d6f696e-6b00-4000-8000-000000000004 (WriteWithoutResponse|Write, Encrypted)
 * STATUS  : 6d6f696e-6b00-4000-8000-000000000005 (Notify)
 */
static const ble_uuid128_t UUID_SVC = BLE_UUID128_INIT(
    0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x80,
    0x00, 0x40, 0x00, 0x6b, 0x6e, 0x69, 0x6f, 0x6d);
static const ble_uuid128_t UUID_CHR_INFO = BLE_UUID128_INIT(
    0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x80,
    0x00, 0x40, 0x00, 0x6b, 0x6e, 0x69, 0x6f, 0x6d);
static const ble_uuid128_t UUID_CHR_CTRL = BLE_UUID128_INIT(
    0x03, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x80,
    0x00, 0x40, 0x00, 0x6b, 0x6e, 0x69, 0x6f, 0x6d);
static const ble_uuid128_t UUID_CHR_DATA = BLE_UUID128_INIT(
    0x04, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x80,
    0x00, 0x40, 0x00, 0x6b, 0x6e, 0x69, 0x6f, 0x6d);
static const ble_uuid128_t UUID_CHR_STATUS = BLE_UUID128_INIT(
    0x05, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x80,
    0x00, 0x40, 0x00, 0x6b, 0x6e, 0x69, 0x6f, 0x6d);

#define BLE_PREFERRED_MTU 256
#define BLE_PKT_MAX       516

typedef struct {
    uint16_t conn_handle;
    uint32_t conn_gen;
} ble_conn_target_t;

typedef struct {
    uint16_t conn_handle;
    uint32_t conn_gen;
    char line[384];
} ble_async_reply_t;

/* 静态 FreeRTOS 队列 + 常驻 NPL 事件：零运行时分配失败，零 NPL 事件池泄漏 */
#define BLE_REPLY_Q_LEN 4
static struct ble_npl_event s_reply_ev;
static StaticQueue_t s_reply_q_struct;
static uint8_t s_reply_q_storage[BLE_REPLY_Q_LEN * sizeof(ble_async_reply_t)];
static QueueHandle_t s_reply_q = NULL;

static ble_conn_target_t s_save_target;
static ble_conn_target_t s_reboot_target;

static uint8_t  s_own_addr_type = BLE_OWN_ADDR_PUBLIC;
static char     s_dev_name[20]  = "MoInk-DESK";
static uint16_t s_conn_handle   = BLE_HS_CONN_HANDLE_NONE;
static uint32_t s_conn_gen      = 0;
static uint16_t s_status_handle = 0;
static bool     s_notify_en     = false;
static uint16_t s_mtu           = 23;
static uint32_t s_ble_pin       = BLE_PIN_NONE;   /* BLE_PIN_NONE=模式A，0..999999=模式B */
static volatile bool s_unpair_pending = false;
static volatile bool s_reboot_pending = false;

/* 正在进行的 BLE 流式收帧状态（仅 NimBLE host 任务读写；跨任务取消走 desk_frame_abort_owner） */
static uint32_t s_rx_gen        = 0;
static uint16_t s_rx_conn_h     = BLE_HS_CONN_HANDLE_NONE;
static uint32_t s_rx_conn_gen   = 0;
static bool     s_rx_save_wp    = false;
static bool     s_rx_show_wp    = false;
static uint16_t s_rx_w          = 0;
static uint16_t s_rx_h          = 0;
static uint32_t s_rx_len        = 0;
static uint32_t s_rx_off        = 0;
static uint16_t s_rx_expect_crc = 0;
static uint16_t s_rx_crc        = 0xFFFF;
static uint16_t s_rx_seq        = 0;
static uint8_t  s_pkt_buf[BLE_PKT_MAX];

static void ble_start_adv(void);

/* ---------------- BLE 安全配置（NVS + 单机绑定锁定） ---------------- */

static void ble_nvs_load_pin(void)
{
    s_ble_pin = BLE_PIN_NONE;
    nvs_handle_t h;
    if (nvs_open(BLE_NVS_NS, NVS_READONLY, &h) != ESP_OK) return;
    uint32_t v = BLE_PIN_NONE;
    if (nvs_get_u32(h, BLE_NVS_KEY_PIN, &v) == ESP_OK && v <= 999999u) {
        s_ble_pin = v;
    }
    nvs_close(h);
}

static int ble_nvs_save_pin(uint32_t pin)
{
    nvs_handle_t h;
    if (nvs_open(BLE_NVS_NS, NVS_READWRITE, &h) != ESP_OK) return -1;
    esp_err_t e;
    if (pin == BLE_PIN_NONE) {
        e = nvs_erase_key(h, BLE_NVS_KEY_PIN);
        if (e == ESP_ERR_NVS_NOT_FOUND) e = ESP_OK;
    } else {
        e = nvs_set_u32(h, BLE_NVS_KEY_PIN, pin);
    }
    if (e == ESP_OK) e = nvs_commit(h);
    nvs_close(h);
    return (e == ESP_OK) ? 0 : -1;
}

static bool s_nimble_ready = false;

static void ble_apply_sm_cfg(void)
{
    int bonded = s_nimble_ready ? ble_frame_bonded_count() : 0;
    ble_hs_cfg.sm_bonding = (bonded == 0 && !desk_frame_is_quiescing()) ? 1 : 0;
    ble_hs_cfg.sm_sc = 1;
    ble_hs_cfg.sm_our_key_dist   = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;
    ble_hs_cfg.sm_their_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;

    if (s_ble_pin <= 999999u) {
        ble_hs_cfg.sm_io_cap = BLE_SM_IO_CAP_DISP_ONLY;
        ble_hs_cfg.sm_mitm = 1;
        ble_hs_cfg.sm_sc_only = 1;
    } else {
        ble_hs_cfg.sm_io_cap = BLE_SM_IO_CAP_NO_IO;
        ble_hs_cfg.sm_mitm = 0;
        ble_hs_cfg.sm_sc_only = 0;
    }
}

static int ble_store_status_lock_cb(struct ble_store_status_event *event, void *arg)
{
    (void)arg;
    if (event->event_code == BLE_STORE_EVENT_OVERFLOW) {
        ESP_LOGW(TAG, "bond table full (locked to 1 peer), rejecting new bond");
        return BLE_HS_ENOMEM;
    }
    return 0;
}

bool ble_frame_pin_enabled(void)
{
    return s_ble_pin <= 999999u;
}

int ble_frame_bonded_count(void)
{
    ble_addr_t peers[2];
    int num = 0;
    if (ble_store_util_bonded_peers(peers, &num, 2) != 0) return 0;
    return num;
}

static bool ble_peer_authorized(uint16_t conn_handle)
{
    struct ble_gap_conn_desc desc;
    if (ble_gap_conn_find(conn_handle, &desc) != 0) return false;
    if (!desc.sec_state.encrypted || !desc.sec_state.bonded) return false;
    if (desc.sec_state.key_size < 16) return false;
    if (ble_frame_pin_enabled() && !desc.sec_state.authenticated) return false;
    return true;
}

static void ble_rx_abort_if_active(void)
{
    if (s_rx_gen == 0) return;
    uint32_t g = s_rx_gen;
    s_rx_gen = 0;
    desk_frame_blob_abort(g);
}

static void ble_disconnect_active(void)
{
    desk_frame_abort_owner(DESK_OWNER_BLE);
    uint16_t ch = s_conn_handle;
    if (ch != BLE_HS_CONN_HANDLE_NONE) {
        ble_gap_terminate(ch, BLE_ERR_REM_USER_CONN_TERM);
    }
}

int ble_frame_unpair(void)
{
    ble_disconnect_active();
    int rc = ble_store_clear();
    ble_apply_sm_cfg();
    return (rc == 0) ? 0 : -1;
}

int ble_frame_set_pin(uint32_t pin)
{
    if (pin > 999999u) return -1;
    if (ble_nvs_save_pin(pin) != 0) return -1;
    s_ble_pin = pin;
    ble_apply_sm_cfg();
    return (ble_frame_unpair() == 0) ? 0 : -2;
}

int ble_frame_clear_pin(void)
{
    if (ble_nvs_save_pin(BLE_PIN_NONE) != 0) return -1;
    s_ble_pin = BLE_PIN_NONE;
    ble_apply_sm_cfg();
    return (ble_frame_unpair() == 0) ? 0 : -2;
}

int ble_frame_factory_reset(void)
{
    /* PIN 擦除失败立刻中止，避免失败后顺手清掉已有绑定 */
    uint32_t old_pin = s_ble_pin;
    if (ble_nvs_save_pin(BLE_PIN_NONE) != 0) {
        return -1;
    }
    ble_disconnect_active();
    int rc_clr = ble_store_clear();
    if (rc_clr != 0) {
        if (old_pin <= 999999u) {
            (void)ble_nvs_save_pin(old_pin);
        }
        ble_apply_sm_cfg();
        return -1;
    }
    s_ble_pin = BLE_PIN_NONE;
    ble_apply_sm_cfg();
    return 0;
}

/* ---------------- 协议通知（仅在 NimBLE host 任务上执行，按 MTU-3 分片防截断） ---------------- */

static int ble_chunk_max(void)
{
    int chunk_max = (s_mtu > 5) ? (int)(s_mtu - 5) : 18;
    if (chunk_max > BLE_PKT_MAX - 2) chunk_max = BLE_PKT_MAX - 2;
    return chunk_max;
}

/* 必须在 nimble_host_task 中调用：按 ATT Notify 上限 (s_mtu - 3) 顺序分片发送，
   确保即使在最小合法 MTU=23（每片 20 B）下完整 '\n' 结尾行也不会被 NimBLE 截断。 */
static void ble_notify_raw(void *ctx, const char *line)
{
    (void)ctx;
    if (!line || !line[0]) return;
    if (s_conn_handle == BLE_HS_CONN_HANDLE_NONE || !s_notify_en || s_status_handle == 0) {
        return;
    }
    size_t total = strlen(line);
    size_t max_piece = (s_mtu > 3) ? (size_t)(s_mtu - 3) : 20u;
    if (max_piece < 20u) max_piece = 20u;

    size_t off = 0;
    while (off < total) {
        size_t chunk = total - off;
        if (chunk > max_piece) chunk = max_piece;
        struct os_mbuf *om = ble_hs_mbuf_from_flat(line + off, (uint16_t)chunk);
        if (!om) {
            ESP_LOGW(TAG, "ble_notify_raw: mbuf alloc failed at %u/%u",
                     (unsigned)off, (unsigned)total);
            return;
        }
        int rc = ble_gatts_notify_custom(s_conn_handle, s_status_handle, om);
        if (rc != 0) {
            ESP_LOGW(TAG, "ble_gatts_notify_custom rc=%d at %u/%u",
                     rc, (unsigned)off, (unsigned)total);
            return;
        }
        off += chunk;
    }
}

static void ble_notifyf(const char *fmt, ...)
{
    char buf[384];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    if (n <= 0) return;
    if ((size_t)n >= sizeof(buf)) buf[sizeof(buf) - 1] = '\0';
    ble_notify_raw(NULL, buf);
}

/* 在 nimble_host_task 上排空静态队列并复核 (conn_handle, conn_gen) + 授权后再发 Notify */
static void ble_async_reply_ev_cb(struct ble_npl_event *ev)
{
    (void)ev;
    if (!s_reply_q) return;
    ble_async_reply_t msg;
    while (xQueueReceive(s_reply_q, &msg, 0) == pdTRUE) {
        if (s_conn_handle != msg.conn_handle || s_conn_gen != msg.conn_gen) {
            ESP_LOGW(TAG, "dropping stale async BLE reply (gen %lu != %lu)",
                     (unsigned long)msg.conn_gen, (unsigned long)s_conn_gen);
            continue;
        }
        if (!ble_peer_authorized(msg.conn_handle)) {
            continue;
        }
        ble_notify_raw(NULL, msg.line);
    }
}

/* 从任意工作任务安全切回 nimble_host_task 发送目标会话回复 */
static void ble_post_reply_for_target(uint16_t conn_handle, uint32_t conn_gen,
                                      const char *fmt, ...)
{
    if (!s_nimble_ready || !s_reply_q) return;
    struct ble_npl_eventq *evq = nimble_port_get_dflt_eventq();
    if (!evq) return;

    ble_async_reply_t msg;
    memset(&msg, 0, sizeof(msg));
    msg.conn_handle = conn_handle;
    msg.conn_gen = conn_gen;
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(msg.line, sizeof(msg.line), fmt, ap);
    va_end(ap);
    if (n <= 0) return;
    if ((size_t)n >= sizeof(msg.line)) msg.line[sizeof(msg.line) - 1] = '\0';

    if (xQueueSend(s_reply_q, &msg, pdMS_TO_TICKS(100)) == pdTRUE) {
        ble_npl_eventq_put(evq, &s_reply_ev);
    } else {
        ESP_LOGW(TAG, "BLE async reply queue full, dropping message");
    }
}

/* frame_task 完成异步存壁纸后的回调：切回 nimble_host_task 发 Notify */
static void ble_on_wallpaper_saved(void *ctx, int rc, int slot, int wp_cnt,
                                   uint32_t payload_len, uint16_t crc,
                                   bool shown)
{
    const ble_conn_target_t *tgt = (const ble_conn_target_t *)ctx;
    if (!tgt) return;
    uint16_t ch = tgt->conn_handle;
    uint32_t cg = tgt->conn_gen;

    if (rc == STORE_ERR_FULL) {
        ble_post_reply_for_target(ch, cg, "MOINK_USB ERR store_full\n");
    } else if (rc != 0) {
        ble_post_reply_for_target(ch, cg, "MOINK_USB ERR flash\n");
    } else {
        ble_post_reply_for_target(
            ch, cg,
            "MOINK_USB OK slot=%d wp_cnt=%d show=%d bytes=%lu crc=%04X\n",
            slot, wp_cnt, shown ? 1 : 0, (unsigned long)payload_len, (unsigned)crc);
    }
}

/* 等待在途 Flash/NVS 提交完成再回复 OK rebooting；超时或忙则回 ERR busy */
static void ble_reboot_task(void *arg)
{
    const ble_conn_target_t *req = (const ble_conn_target_t *)arg;
    uint16_t ch = req->conn_handle;
    uint32_t cg = req->conn_gen;

    if (!desk_frame_begin_quiesce(5000, false)) {
        ESP_LOGE(TAG, "BLE reboot aborted: quiesce busy or timed out");
        s_reboot_pending = false;
        ble_post_reply_for_target(ch, cg, "MOINK_USB ERR busy\n");
        vTaskDelete(NULL);
        return;
    }
    ble_post_reply_for_target(ch, cg, "MOINK_USB OK rebooting\n");
    vTaskDelay(pdMS_TO_TICKS(250));
    desk_power_restart();
    s_reboot_pending = false;
    vTaskDelete(NULL);
}

/* 由 DESK_CMD_BLESEC 预登记并移交 nvs_write 所有权：整个延迟与解绑提交期间均阻塞停机 */
static void ble_unpair_delay_task(void *arg)
{
    (void)arg;
    vTaskDelay(pdMS_TO_TICKS(250));
    ble_frame_unpair();
    s_unpair_pending = false;
    desk_frame_nvs_write_end();
    vTaskDelete(NULL);
}

static void handle_ctrl_cmd(const uint8_t *buf, uint16_t len)
{
    if (len < 8 || buf[0] != 'M' || buf[1] != 'O' || buf[2] != 'U' || buf[3] != 'S') {
        ble_notifyf("MOINK_USB ERR bad_cmd\n");
        return;
    }

    uint8_t cmd = buf[4];
    uint8_t a0 = buf[5], a1 = buf[6], a2 = buf[7];

    switch (cmd) {
    case DESK_CMD_PING:
        desk_cmd_handle_ping(ble_notify_raw, NULL, a0, ble_chunk_max());
        break;

    case DESK_CMD_ABORT:
        ble_rx_abort_if_active();
        ble_notifyf("MOINK_USB OK aborted\n");
        break;

    case DESK_CMD_FRAME: {
        if (len < 8 + DESK_FRAME_HDR_LEN) {
            ble_notifyf("MOINK_USB ERR bad_header\n");
            return;
        }
        ble_rx_abort_if_active();

        bool save_wp = (a0 == 1);
        bool show_wp = (a1 != 0);

        const uint8_t *hdr = buf + 8;
        uint16_t w = 0, h = 0, crc_h = 0;
        uint32_t plen = 0;
        if (desk_frame_parse_hdr(hdr, &w, &h, &plen, &crc_h) != 0) {
            ble_notifyf("MOINK_USB ERR bad_header\n");
            return;
        }
        if (save_wp) {
            int cnt = 0;
            store_meta_get(&cnt, NULL);
            if (store_slots() <= 0 || cnt >= store_slots()) {
                ble_notifyf("MOINK_USB ERR store_full\n");
                return;
            }
        }
        uint32_t gen = desk_frame_blob_begin(DESK_OWNER_BLE, (size_t)(DESK_FRAME_HDR_LEN + plen), 250);
        if (gen == 0) {
            ble_notifyf("MOINK_USB ERR busy\n");
            return;
        }
        if (desk_frame_blob_append(gen, hdr, DESK_FRAME_HDR_LEN) != 0) {
            desk_frame_blob_abort(gen);
            ble_notifyf("MOINK_USB ERR buf\n");
            return;
        }

        s_rx_gen        = gen;
        s_rx_conn_h     = s_conn_handle;
        s_rx_conn_gen   = s_conn_gen;
        s_rx_save_wp    = save_wp;
        s_rx_show_wp    = show_wp;
        s_rx_w          = w;
        s_rx_h          = h;
        s_rx_len        = plen;
        s_rx_off        = 0;
        s_rx_expect_crc = crc_h;
        s_rx_crc        = 0xFFFF;
        s_rx_seq        = 0;

        ble_notifyf("MOINK_USB READY mtu=%d\n", ble_chunk_max());
        break;
    }

    case DESK_CMD_CONFIG:
        desk_cmd_handle_config(ble_notify_raw, NULL, a0, a1, a2);
        break;

    case DESK_CMD_BLESEC: {
        if (a0 > 2) {
            ble_notifyf("MOINK_USB ERR bad_subcmd\n");
            break;
        }
        uint32_t new_pin = s_ble_pin;
        bool pin_changed = false;
        if (a0 == 0) {
            new_pin = BLE_PIN_NONE;
            pin_changed = true;
        } else if (a0 == 1) {
            if (len < 12) {
                ble_notifyf("MOINK_USB ERR bad_pin\n");
                return;
            }
            new_pin = ((uint32_t)buf[8] << 24) | ((uint32_t)buf[9] << 16) |
                      ((uint32_t)buf[10] << 8) | buf[11];
            if (new_pin > 999999u) {
                ble_notifyf("MOINK_USB ERR bad_pin\n");
                return;
            }
            pin_changed = true;
        }

        if (s_unpair_pending || !desk_frame_nvs_write_begin()) {
            ble_notifyf("MOINK_USB ERR busy\n");
            break;
        }

        uint32_t old_pin = s_ble_pin;
        if (pin_changed && ble_nvs_save_pin(new_pin) != 0) {
            desk_frame_nvs_write_end();
            ble_notifyf("MOINK_USB ERR nvs\n");
            return;
        }

        s_unpair_pending = true;
        if (xTaskCreate(ble_unpair_delay_task, "ble_unp", 3584, NULL, 5, NULL) != pdPASS) {
            s_unpair_pending = false;
            if (pin_changed) (void)ble_nvs_save_pin(old_pin);
            desk_frame_nvs_write_end();
            ble_notifyf("MOINK_USB ERR oom\n");
            return;
        }

        ble_notifyf("MOINK_USB OK ble_sec=%s bonded=%d pending=1\n",
                    (new_pin <= 999999u) ? "pin" : "just_works",
                    ble_frame_bonded_count());
        if (pin_changed) {
            s_ble_pin = new_pin;
            ble_apply_sm_cfg();
        }
        break;
    }

    case DESK_CMD_WALLPAPER:
        desk_cmd_handle_wallpaper(
            ble_notify_raw, NULL, a0, a1, a2,
            (len > 8) ? (buf + 8) : NULL,
            (len > 8) ? (size_t)(len - 8) : 0
        );
        break;

    case DESK_CMD_CLEAR:
        desk_cmd_handle_clear(ble_notify_raw, NULL, a0);
        break;

    case DESK_CMD_REBOOT:
        ble_rx_abort_if_active();
        if (s_reboot_pending) {
            ble_notifyf("MOINK_USB ERR busy\n");
            break;
        }
        s_reboot_target.conn_handle = s_conn_handle;
        s_reboot_target.conn_gen = s_conn_gen;
        s_reboot_pending = true;
        if (xTaskCreate(ble_reboot_task, "ble_rst", 3584, &s_reboot_target, 5, NULL) != pdPASS) {
            s_reboot_pending = false;
            ble_notifyf("MOINK_USB ERR oom\n");
        }
        break;

    default:
        ble_notifyf("MOINK_USB ERR unknown_cmd\n");
        break;
    }
}

static int handle_data_chunk(const uint8_t *buf, uint16_t len)
{
    if (s_rx_gen == 0) return BLE_ATT_ERR_UNLIKELY;
    if (len < 3) {
        ble_rx_abort_if_active();
        ble_notifyf("MOINK_USB ERR short_pkt\n");
        return BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
    }

    uint16_t seq = (uint16_t)((buf[0] << 8) | buf[1]);
    if (seq != s_rx_seq) {
        ble_rx_abort_if_active();
        ble_notifyf("MOINK_USB ERR seq got=%u want=%u\n",
                    (unsigned)seq, (unsigned)s_rx_seq);
        return BLE_ATT_ERR_UNLIKELY;
    }

    const uint8_t *chunk = buf + 2;
    uint32_t clen = (uint32_t)(len - 2);
    if (s_rx_off + clen > s_rx_len) {
        ble_rx_abort_if_active();
        ble_notifyf("MOINK_USB ERR overflow\n");
        return BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
    }

    s_rx_crc = desk_crc16_update(s_rx_crc, chunk, (size_t)clen);
    int app_rc = desk_frame_blob_append(s_rx_gen, chunk, (size_t)clen);
    if (app_rc != 0) {
        ble_rx_abort_if_active();
        ble_notifyf(app_rc == -2 ? "MOINK_USB ERR rx_timeout\n" : "MOINK_USB ERR buf\n");
        return BLE_ATT_ERR_UNLIKELY;
    }
    s_rx_off += clen;
    s_rx_seq++;

    if (s_rx_off == s_rx_len) {
        uint32_t gen = s_rx_gen;
        uint16_t ch = s_rx_conn_h;
        uint32_t cg = s_rx_conn_gen;
        bool save_wp = s_rx_save_wp;
        bool show_wp = s_rx_show_wp;
        s_rx_gen = 0;
        s_rx_save_wp = false;
        s_rx_show_wp = false;
        if (s_rx_crc != s_rx_expect_crc) {
            desk_frame_blob_abort(gen);
            ble_notifyf("MOINK_USB ERR crc got=%04X want=%04X\n",
                        (unsigned)s_rx_crc, (unsigned)s_rx_expect_crc);
            return 0;
        }
        if (save_wp) {
            s_save_target.conn_handle = ch;
            s_save_target.conn_gen = cg;
            if (desk_frame_blob_save_wallpaper_async(gen, s_rx_w, s_rx_h,
                                                     show_wp, s_rx_crc,
                                                     ble_on_wallpaper_saved, &s_save_target) != 0) {
                desk_frame_blob_abort(gen);
                ble_notifyf("MOINK_USB ERR flash\n");
            }
            return 0;
        }
        if (desk_frame_blob_commit_async(gen, s_rx_w, s_rx_h) != 0) {
            desk_frame_blob_abort(gen);
            ble_notifyf("MOINK_USB ERR commit\n");
            return 0;
        }
        ble_notifyf("MOINK_USB OK bytes=%lu crc=%04X\n",
                    (unsigned long)s_rx_len, (unsigned)s_rx_crc);
    }
    return 0;
}

static int gatt_access_cb(uint16_t conn_handle, uint16_t attr_handle,
                          struct ble_gatt_access_ctxt *ctxt, void *arg)
{
    (void)attr_handle;
    if (!ble_peer_authorized(conn_handle)) {
        return BLE_ATT_ERR_INSUFFICIENT_ENC;
    }

    int which = (int)(intptr_t)arg;

    if (which == 1 && ctxt->op == BLE_GATT_ACCESS_OP_READ_CHR) {
        char info[384];
        int n = desk_cmd_format_status(info, sizeof(info), ble_chunk_max());
        if (n < 0) n = 0;
        return os_mbuf_append(ctxt->om, info, (uint16_t)n) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
    }

    if (ctxt->op == BLE_GATT_ACCESS_OP_WRITE_CHR) {
        uint16_t olen = OS_MBUF_PKTLEN(ctxt->om);
        if (olen == 0 || olen > sizeof(s_pkt_buf)) {
            return BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
        }
        uint16_t copied = 0;
        if (ble_hs_mbuf_to_flat(ctxt->om, s_pkt_buf, sizeof(s_pkt_buf), &copied) != 0) {
            return BLE_ATT_ERR_UNLIKELY;
        }
        if (which == 2) {
            handle_ctrl_cmd(s_pkt_buf, copied);
            return 0;
        }
        if (which == 3) {
            return handle_data_chunk(s_pkt_buf, copied);
        }
    }

    return BLE_ATT_ERR_UNLIKELY;
}

static const struct ble_gatt_svc_def s_gatt_svcs[] = {
    {
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = &UUID_SVC.u,
        .characteristics = (struct ble_gatt_chr_def[]) {
            {
                .uuid = &UUID_CHR_INFO.u,
                .access_cb = gatt_access_cb,
                .arg = (void *)(intptr_t)1,
                .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_READ_ENC,
            },
            {
                .uuid = &UUID_CHR_CTRL.u,
                .access_cb = gatt_access_cb,
                .arg = (void *)(intptr_t)2,
                .flags = BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_ENC,
            },
            {
                .uuid = &UUID_CHR_DATA.u,
                .access_cb = gatt_access_cb,
                .arg = (void *)(intptr_t)3,
                .flags = BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_NO_RSP | BLE_GATT_CHR_F_WRITE_ENC,
            },
            {
                .uuid = &UUID_CHR_STATUS.u,
                .access_cb = gatt_access_cb,
                .arg = (void *)(intptr_t)4,
                .val_handle = &s_status_handle,
                .flags = BLE_GATT_CHR_F_NOTIFY,
            },
            { 0 },
        },
    },
    { 0 },
};

static int gap_event_cb(struct ble_gap_event *ev, void *arg)
{
    (void)arg;
    switch (ev->type) {
    case BLE_GAP_EVENT_CONNECT:
        if (ev->connect.status == 0) {
            if (desk_frame_is_quiescing()) {
                ESP_LOGW(TAG, "quiescing: rejecting incoming BLE connect (handle=%u)",
                         (unsigned)ev->connect.conn_handle);
                ble_gap_terminate(ev->connect.conn_handle, BLE_ERR_REM_USER_CONN_TERM);
                return 0;
            }
            s_conn_handle = ev->connect.conn_handle;
            s_conn_gen++;
            s_notify_en = false;
            s_mtu = 23;
            struct ble_gap_upd_params up = {
                .itvl_min = 6,   /* 7.5 ms */
                .itvl_max = 12,  /* 15 ms */
                .latency = 0,
                .supervision_timeout = 400,
            };
            ble_gap_update_params(s_conn_handle, &up);
            if (ble_gap_security_initiate(s_conn_handle) != 0) {
                ble_gap_terminate(s_conn_handle, BLE_ERR_REM_USER_CONN_TERM);
            }
        } else {
            s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
            ble_start_adv();
        }
        return 0;

    case BLE_GAP_EVENT_ENC_CHANGE:
        if (ev->enc_change.status != 0 || !ble_peer_authorized(ev->enc_change.conn_handle)) {
            ESP_LOGW(TAG, "enc_change rejected (status=%d), terminating", ev->enc_change.status);
            ble_gap_terminate(ev->enc_change.conn_handle, BLE_ERR_REM_USER_CONN_TERM);
        } else {
            ble_apply_sm_cfg();
        }
        return 0;

    case BLE_GAP_EVENT_PASSKEY_ACTION:
        if (ev->passkey.params.action == BLE_SM_IOACT_DISP) {
            struct ble_sm_io pkey = {0};
            pkey.action = BLE_SM_IOACT_DISP;
            pkey.passkey = (s_ble_pin <= 999999u) ? s_ble_pin : 0;
            ble_sm_inject_io(ev->passkey.conn_handle, &pkey);
        }
        return 0;

    case BLE_GAP_EVENT_REPEAT_PAIRING:
        return BLE_GAP_REPEAT_PAIRING_IGNORE;

    case BLE_GAP_EVENT_DISCONNECT:
        ble_rx_abort_if_active();
        s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
        s_conn_gen++;
        s_notify_en = false;
        s_mtu = 23;
        ble_start_adv();
        return 0;

    case BLE_GAP_EVENT_SUBSCRIBE:
        if (ev->subscribe.attr_handle == s_status_handle) {
            s_notify_en = (ev->subscribe.cur_notify != 0);
        }
        return 0;

    case BLE_GAP_EVENT_MTU:
        s_mtu = ev->mtu.value;
        return 0;

    case BLE_GAP_EVENT_ADV_COMPLETE:
        if (s_conn_handle == BLE_HS_CONN_HANDLE_NONE) {
            ble_start_adv();
        }
        return 0;

    default:
        return 0;
    }
}

static void ble_start_adv(void)
{
    if (desk_frame_is_quiescing()) {
        return;
    }
    struct ble_hs_adv_fields fields;
    memset(&fields, 0, sizeof(fields));
    fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
    fields.uuids128 = (ble_uuid128_t *)&UUID_SVC;
    fields.num_uuids128 = 1;
    fields.uuids128_is_complete = 1;
    if (ble_gap_adv_set_fields(&fields) != 0) {
        ESP_LOGE(TAG, "ble_gap_adv_set_fields failed");
        return;
    }

    struct ble_hs_adv_fields rsp;
    memset(&rsp, 0, sizeof(rsp));
    rsp.name = (uint8_t *)s_dev_name;
    rsp.name_len = (uint8_t)strlen(s_dev_name);
    rsp.name_is_complete = 1;
    ble_gap_adv_rsp_set_fields(&rsp);

    struct ble_gap_adv_params params;
    memset(&params, 0, sizeof(params));
    params.conn_mode = BLE_GAP_CONN_MODE_UND;
    params.disc_mode = BLE_GAP_DISC_MODE_GEN;
    params.itvl_min = 0x00A0;
    params.itvl_max = 0x0100;

    int rc = ble_gap_adv_start(s_own_addr_type, NULL, BLE_HS_FOREVER,
                               &params, gap_event_cb, NULL);
    if (rc != 0) {
        ESP_LOGE(TAG, "ble_gap_adv_start rc=%d", rc);
    }
}

static void ble_on_reset(int reason)
{
    ESP_LOGE(TAG, "NimBLE reset reason=%d", reason);
    ble_rx_abort_if_active();
    s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
    s_conn_gen++;
    s_notify_en = false;
}

static void ble_on_sync(void)
{
    if (ble_hs_util_ensure_addr(0) != 0) return;
    if (ble_hs_id_infer_auto(0, &s_own_addr_type) != 0) return;

    snprintf(s_dev_name, sizeof(s_dev_name), "MoInk-%s", desk_cmd_device_id());
    ble_svc_gap_device_name_set(s_dev_name);
    ble_start_adv();
}

static void nimble_host_task(void *param)
{
    (void)param;
    nimble_port_run();
    nimble_port_freertos_deinit();
}

bool ble_frame_connected(void)
{
    return s_conn_handle != BLE_HS_CONN_HANDLE_NONE;
}

void ble_frame_start(void)
{
    ble_nvs_load_pin();

    esp_err_t ret = nimble_port_init();
    if (ret != ESP_OK) {
        ESP_LOGE(TAG, "nimble_port_init failed: %s", esp_err_to_name(ret));
        return;
    }

    ble_hs_cfg.reset_cb = ble_on_reset;
    ble_hs_cfg.sync_cb  = ble_on_sync;
    ble_hs_cfg.store_status_cb = ble_store_status_lock_cb;
    ble_apply_sm_cfg();

    ble_svc_gap_init();
    ble_svc_gatt_init();
    ble_att_set_preferred_mtu(BLE_PREFERRED_MTU);

    if (ble_gatts_count_cfg(s_gatt_svcs) != 0 ||
        ble_gatts_add_svcs(s_gatt_svcs) != 0) {
        ESP_LOGE(TAG, "BLE GATT register failed");
        return;
    }

    ble_store_config_init();
    if (!s_reply_q) {
        s_reply_q = xQueueCreateStatic(
            BLE_REPLY_Q_LEN, sizeof(ble_async_reply_t), s_reply_q_storage, &s_reply_q_struct);
        if (!s_reply_q) {
            ESP_LOGE(TAG, "BLE static reply queue init failed");
            return;
        }
        ble_npl_event_init(&s_reply_ev, ble_async_reply_ev_cb, NULL);
    }
    s_nimble_ready = true;
    ble_apply_sm_cfg();
    ble_svc_gap_device_name_set(s_dev_name);
    nimble_port_freertos_init(nimble_host_task);
}
