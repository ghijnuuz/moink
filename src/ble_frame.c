#include "ble_frame.h"
#include "desk_frame.h"
#include "desk_power.h"
#include "epd_drv.h"
#include "settings.h"
#include "usb_frame.h"
#include "version.h"

#include "esp_log.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs.h"

#include "host/ble_att.h"
#include "host/ble_hs.h"
#include "host/ble_sm.h"
#include "host/ble_store.h"
#include "host/ble_uuid.h"
#include "host/util/util.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

static const char *TAG = "ble_frame";

/* NimBLE NVS 持久化绑定存储初始化（由 bt 组件提供） */
void ble_store_config_init(void);

#define BLE_NVS_NS       "desk_ble"
#define BLE_NVS_KEY_PIN  "pin"

/* UUIDs in NimBLE little-endian order:
 *   Service: 6d6f696e-6b00-4000-8000-000000000001
 *   INFO:    6d6f696e-6b00-4000-8000-000000000002
 *   CTRL:    6d6f696e-6b00-4000-8000-000000000003
 *   DATA:    6d6f696e-6b00-4000-8000-000000000004
 *   STATUS:  6d6f696e-6b00-4000-8000-000000000005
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

#define BLE_CMD_PING     'P'
#define BLE_CMD_FRAME    'F'
#define BLE_CMD_ABORT    'A'
#define BLE_CMD_CONFIG   'C'
#define BLE_CMD_CLEAR    'K'
#define BLE_CMD_REBOOT   'R'
#define BLE_CMD_BLESEC   'B'
#define BLE_ARG_KEEP     0xFF

#define BLE_PREFERRED_MTU 256
#define BLE_PKT_MAX       516

static uint8_t  s_own_addr_type = BLE_OWN_ADDR_PUBLIC;
static char     s_dev_name[20]  = "MoInk-DESK";
static uint16_t s_conn_handle   = BLE_HS_CONN_HANDLE_NONE;
static uint16_t s_status_handle = 0;
static bool     s_notify_en     = false;
static uint16_t s_mtu           = 23;
static uint32_t s_ble_pin       = BLE_PIN_NONE;   /* BLE_PIN_NONE=模式A，0..999999=模式B */

/* 正在进行的 BLE 流式收帧状态（仅 NimBLE host 任务读写；跨任务取消走 desk_frame_abort_owner） */
static uint32_t s_rx_gen        = 0;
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
    /* ★ 单机绑定锁定：未绑定(0台)时允许新绑定；已绑定(>=1台)后关闭 sm_bonding，
       已绑定主机仍凭 NVS 中 LTK/IRK 正常加密重连，陌生设备即使发起新配对也无法落盘绑定，
       并会在 ENC_CHANGE 中因 bonded==0 被立即踢断。 */
    int bonded = s_nimble_ready ? ble_frame_bonded_count() : 0;
    ble_hs_cfg.sm_bonding = (bonded == 0) ? 1 : 0;
    ble_hs_cfg.sm_sc = 1;
    /* 交换 ENC + ID（IRK），确保 macOS 随机地址(RPA)重连时能正确识别已绑定主机 */
    ble_hs_cfg.sm_our_key_dist   = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;
    ble_hs_cfg.sm_their_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;

    if (s_ble_pin <= 999999u) {
        /* 模式 B：6 位固定配对码 + MITM 校验 + LE SC Only (Security Mode 1 Level 4) */
        ble_hs_cfg.sm_io_cap = BLE_SM_IO_CAP_DISP_ONLY;
        ble_hs_cfg.sm_mitm = 1;
        ble_hs_cfg.sm_sc_only = 1;
    } else {
        /* 模式 A（默认）：Just Works 免码配对 + LE Secure Connections (ECDH P-256 + AES-128)
         * 注：sm_sc_only=0 仅放开 authenticated 要求，CONFIG_BT_NIMBLE_SM_LEGACY=n 仍禁用旧版配对 */
        ble_hs_cfg.sm_io_cap = BLE_SM_IO_CAP_NO_IO;
        ble_hs_cfg.sm_mitm = 0;
        ble_hs_cfg.sm_sc_only = 0;
    }
}

/* ★ 绑定锁核心：当 MAX_BONDS(1) 已满时，绝不淘汰已有绑定（与默认 status_rr 相反），
   直接返回 BLE_HS_ENOMEM 拒绝陌生设备覆盖当前已绑定的 Mac。 */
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
    /* ★ 跨任务安全（可被 USB 任务或延迟解绑任务调用）：
       不直接碰 NimBLE 任务私有的 s_rx_gen，先通过状态机安全释放 BLE 占用的帧缓冲，
       再终止连接；BLE_GAP_EVENT_DISCONNECT 回调会在 NimBLE 自身任务里清理 s_rx_gen。 */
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
    /* 切换安全等级后清除旧绑定，强制使用新 6 位 PIN 重新 MITM 配对 */
    ble_frame_unpair();
    return 0;
}

int ble_frame_clear_pin(void)
{
    if (ble_nvs_save_pin(BLE_PIN_NONE) != 0) return -1;
    s_ble_pin = BLE_PIN_NONE;
    ble_apply_sm_cfg();
    ble_frame_unpair();
    return 0;
}

void ble_frame_factory_reset(void)
{
    ble_nvs_save_pin(BLE_PIN_NONE);
    s_ble_pin = BLE_PIN_NONE;
    ble_apply_sm_cfg();
    ble_store_clear();
}

/* ---------------- 协议处理 ---------------- */

static int format_status_line(char *out, size_t cap)
{
    const moink_settings_t *st = settings_get();
    uint16_t chunk_max = (s_mtu > 5) ? (uint16_t)(s_mtu - 5) : 18;
    if (chunk_max > BLE_PKT_MAX - 2) chunk_max = BLE_PKT_MAX - 2;
    return snprintf(
        out, cap,
        "MOINK_USB PONG ver=%s-desk api=%d panel=%s preset=%u vrot=%u disp=%d disp_err=%d "
        "bat_mv=%d heap=%u usb=%d ble=1 ble_sec=%s bonded=%d mtu=%u",
        MOINK_VERSION,
        MOINK_API_VERSION,
        epd_panel_name((epd_panel_t)st->panel),
        (unsigned)st->gpio_preset,
        (unsigned)st->vrot,
        desk_frame_busy() ? 1 : 0,
        desk_frame_last_error(),
        desk_power_battery_mv(),
        (unsigned)esp_get_free_heap_size(),
        usb_frame_host_connected() ? 1 : 0,
        ble_frame_pin_enabled() ? "pin" : "just_works",
        ble_frame_bonded_count(),
        (unsigned)chunk_max
    );
}

static void ble_notifyf(const char *fmt, ...)
{
    if (s_conn_handle == BLE_HS_CONN_HANDLE_NONE || !s_notify_en) return;
    if (!ble_peer_authorized(s_conn_handle)) return;

    char line[224];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(line, sizeof(line), fmt, ap);
    va_end(ap);
    if (n <= 0) return;
    if ((size_t)n >= sizeof(line)) n = (int)(sizeof(line) - 1);

    struct os_mbuf *om = ble_hs_mbuf_from_flat(line, (uint16_t)n);
    if (!om) return;
    int rc = ble_gatts_notify_custom(s_conn_handle, s_status_handle, om);
    if (rc != 0) {
        ESP_LOGW(TAG, "notify rc=%d", rc);
    }
}

static void ble_reboot_task(void *arg)
{
    (void)arg;
    vTaskDelay(pdMS_TO_TICKS(350));
    desk_power_restart();
    vTaskDelete(NULL);
}

static void ble_unpair_delay_task(void *arg)
{
    (void)arg;
    vTaskDelay(pdMS_TO_TICKS(250));
    ble_frame_unpair();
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
    case BLE_CMD_PING: {
        char info[224];
        format_status_line(info, sizeof(info));
        ble_notifyf("%s\n", info);
        break;
    }
    case BLE_CMD_ABORT:
        ble_rx_abort_if_active();
        ble_notifyf("MOINK_USB OK aborted\n");
        break;

    case BLE_CMD_FRAME: {
        if (len < 8 + DESK_FRAME_HDR_LEN) {
            ble_notifyf("MOINK_USB ERR bad_header\n");
            return;
        }
        ble_rx_abort_if_active();

        const uint8_t *hdr = buf + 8;
        uint16_t w = 0, h = 0, crc_h = 0;
        uint32_t plen = 0;
        if (desk_frame_parse_hdr(hdr, &w, &h, &plen, &crc_h) != 0) {
            ble_notifyf("MOINK_USB ERR bad_header\n");
            return;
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
        s_rx_w          = w;
        s_rx_h          = h;
        s_rx_len        = plen;
        s_rx_off        = 0;
        s_rx_expect_crc = crc_h;
        s_rx_crc        = 0xFFFF;
        s_rx_seq        = 0;

        uint16_t chunk_max = (s_mtu > 5) ? (uint16_t)(s_mtu - 5) : 18;
        if (chunk_max > BLE_PKT_MAX - 2) chunk_max = BLE_PKT_MAX - 2;
        ble_notifyf("MOINK_USB READY mtu=%u\n", (unsigned)chunk_max);
        break;
    }

    case BLE_CMD_CONFIG: {
        const moink_settings_t *st = settings_get();
        bool reboot_needed = false;

        if (a0 == 0xFE) {
            settings_set_setup_done(1);
        } else if (a0 != BLE_ARG_KEEP) {
            uint8_t panel = a0 & 0x7F;
            if (panel >= EPD_PANEL_COUNT) {
                ble_notifyf("MOINK_USB ERR bad_panel\n");
                return;
            }
            settings_set_panel(panel);
            epd_set_panel((epd_panel_t)panel);
            if (a0 & 0x80) settings_set_setup_done(1);
        }
        if (a1 != BLE_ARG_KEEP) {
            uint8_t vrot = a1 ? 1 : 0;
            settings_set_vrot(vrot);
            epd_set_vrot(vrot != 0);
        }
        if (a2 != BLE_ARG_KEEP) {
            if (a2 >= GPIO_PRESET_NPRESET) {
                ble_notifyf("MOINK_USB ERR bad_preset\n");
                return;
            }
            if (a2 != st->gpio_preset) reboot_needed = true;
            settings_set_gpio(a2, NULL);
            if (a2 == GPIO_PRESET_LINE) desk_power_usb_monitor_start();
        }
        st = settings_get();
        ble_notifyf("MOINK_USB OK panel=%s vrot=%u preset=%u reboot_needed=%d\n",
                    epd_panel_name((epd_panel_t)st->panel),
                    (unsigned)st->vrot,
                    (unsigned)st->gpio_preset,
                    reboot_needed ? 1 : 0);
        break;
    }

    case BLE_CMD_BLESEC: {
        /* 仅已认证连接可执行：0=切模式A(免码), 1=切模式B(6位PIN+4B大端), 2=清除绑定 */
        if (a0 == 0) {
            if (ble_nvs_save_pin(BLE_PIN_NONE) != 0) {
                ble_notifyf("MOINK_USB ERR nvs\n");
                return;
            }
            s_ble_pin = BLE_PIN_NONE;
            ble_apply_sm_cfg();
            ble_notifyf("MOINK_USB OK ble_sec=just_works bonded=0\n");
            xTaskCreate(ble_unpair_delay_task, "ble_unp", 2048, NULL, 5, NULL);
        } else if (a0 == 1) {
            if (len < 12) {
                ble_notifyf("MOINK_USB ERR bad_pin\n");
                return;
            }
            uint32_t pin = ((uint32_t)buf[8] << 24) | ((uint32_t)buf[9] << 16) |
                           ((uint32_t)buf[10] << 8) | buf[11];
            if (pin > 999999u) {
                ble_notifyf("MOINK_USB ERR bad_pin\n");
                return;
            }
            if (ble_nvs_save_pin(pin) != 0) {
                ble_notifyf("MOINK_USB ERR nvs\n");
                return;
            }
            /* 先在当前（可能为模式 A 的）已认证链路上发回 OK，再切换 s_ble_pin 严格门槛 */
            ble_notifyf("MOINK_USB OK ble_sec=pin bonded=0\n");
            s_ble_pin = pin;
            ble_apply_sm_cfg();
            xTaskCreate(ble_unpair_delay_task, "ble_unp", 2048, NULL, 5, NULL);
        } else if (a0 == 2) {
            ble_notifyf("MOINK_USB OK ble_sec=%s bonded=0\n",
                        ble_frame_pin_enabled() ? "pin" : "just_works");
            xTaskCreate(ble_unpair_delay_task, "ble_unp", 2048, NULL, 5, NULL);
        } else {
            ble_notifyf("MOINK_USB ERR bad_subcmd\n");
        }
        break;
    }

    case BLE_CMD_CLEAR: {
        int cycles = (a0 >= 1 && a0 <= 4) ? (int)a0 : 2;
        int r = desk_frame_clear_async(cycles);
        if (r == -1)      ble_notifyf("MOINK_USB ERR busy\n");
        else if (r != 0)  ble_notifyf("MOINK_USB ERR oom\n");
        else              ble_notifyf("MOINK_USB OK clearing cycles=%d\n", cycles);
        break;
    }

    case BLE_CMD_REBOOT:
        ble_rx_abort_if_active();
        ble_notifyf("MOINK_USB OK rebooting\n");
        xTaskCreate(ble_reboot_task, "ble_rst", 2048, NULL, 5, NULL);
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
        s_rx_gen = 0;
        if (s_rx_crc != s_rx_expect_crc) {
            desk_frame_blob_abort(gen);
            ble_notifyf("MOINK_USB ERR crc got=%04X want=%04X\n",
                        (unsigned)s_rx_crc, (unsigned)s_rx_expect_crc);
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
    /* ★ 强制检查链路已完成 AES-128 加密 + 单机绑定（模式 B 额外要求 MITM 认证） */
    if (!ble_peer_authorized(conn_handle)) {
        return BLE_ATT_ERR_INSUFFICIENT_ENC;
    }

    int which = (int)(intptr_t)arg;

    if (which == 1 && ctxt->op == BLE_GATT_ACCESS_OP_READ_CHR) {
        char info[224];
        int n = format_status_line(info, sizeof(info));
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
            s_conn_handle = ev->connect.conn_handle;
            s_notify_en = false;
            s_mtu = 23;
            struct ble_gap_upd_params up = {
                .itvl_min = 6,   /* 7.5 ms */
                .itvl_max = 12,  /* 15 ms */
                .latency = 0,
                .supervision_timeout = 400,
            };
            ble_gap_update_params(s_conn_handle, &up);
            /* 主动发起安全加密/配对（已绑定主机直接恢复 AES-128；未绑定按模式 A/B 配对） */
            ble_gap_security_initiate(s_conn_handle);
        } else {
            s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
            ble_start_adv();
        }
        return 0;

    case BLE_GAP_EVENT_ENC_CHANGE:
        if (ev->enc_change.status != 0 || !ble_peer_authorized(ev->enc_change.conn_handle)) {
            /* 加密失败、未绑定成功（例如已锁死 1 台主机）或模式 B 缺 MITM 认证：立即断开 */
            ESP_LOGW(TAG, "enc_change rejected (status=%d), terminating", ev->enc_change.status);
            ble_gap_terminate(ev->enc_change.conn_handle, BLE_ERR_REM_USER_CONN_TERM);
        } else {
            /* 首次绑定成功后立即刷新 sm_bonding=0 锁死绑定表 */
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
        /* 禁止静默重配（防降级覆盖）；换机或重配请先执行 --ble-unpair 或 20s 恢复出厂 */
        return BLE_GAP_REPEAT_PAIRING_IGNORE;

    case BLE_GAP_EVENT_DISCONNECT:
        ble_rx_abort_if_active();
        s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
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
}

static void ble_on_sync(void)
{
    if (ble_hs_util_ensure_addr(0) != 0) return;
    if (ble_hs_id_infer_auto(0, &s_own_addr_type) != 0) return;

    uint8_t addr[6] = {0};
    if (ble_hs_id_copy_addr(s_own_addr_type, addr, NULL) == 0) {
        snprintf(s_dev_name, sizeof(s_dev_name), "MoInk-%02X%02X",
                 (unsigned)addr[1], (unsigned)addr[0]);
        ble_svc_gap_device_name_set(s_dev_name);
    }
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
    s_nimble_ready = true;
    ble_apply_sm_cfg();
    ble_svc_gap_device_name_set(s_dev_name);
    nimble_port_freertos_init(nimble_host_task);
}
