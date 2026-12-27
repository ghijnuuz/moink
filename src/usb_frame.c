#include "usb_frame.h"
#include "ble_frame.h"
#include "desk_cmd.h"
#include "desk_frame.h"
#include "desk_power.h"
#include "desk_wallpaper.h"
#include "store.h"

#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

static const char *TAG = "usb_frame";

#define USB_RX_RING_SZ    4096
#define USB_TX_RING_SZ    1024
#define USB_TASK_STACK    4096
#define USB_HDR_WAIT_MS   3000
#define USB_DATA_IDLE_MS  12000

static bool    s_started = false;
static uint8_t s_rx_buf[1024];

static void usb_reply_raw(void *ctx, const char *s)
{
    (void)ctx;
    if (!s || !s[0]) return;
    usb_serial_jtag_write_bytes(s, strlen(s), pdMS_TO_TICKS(500));
}

static void usb_replyf(const char *fmt, ...)
{
    char buf[384];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    if (n <= 0) return;
    if ((size_t)n >= sizeof(buf)) n = (int)sizeof(buf) - 1;
    usb_serial_jtag_write_bytes(buf, (size_t)n, pdMS_TO_TICKS(500));
}

static int usb_read_exact(uint8_t *dst, size_t need, uint32_t timeout_ms)
{
    size_t got = 0;
    int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000LL;
    while (got < need) {
        int64_t rem_us = deadline - esp_timer_get_time();
        if (rem_us <= 0) return -1;
        uint32_t wait_ms = (uint32_t)(rem_us / 1000LL);
        if (wait_ms > 200) wait_ms = 200;
        if (wait_ms == 0) wait_ms = 1;
        int n = usb_serial_jtag_read_bytes(dst + got, need - got, pdMS_TO_TICKS(wait_ms));
        if (n > 0) got += (size_t)n;
    }
    return 0;
}

static void handle_blesec(uint8_t subcmd)
{
    if (subcmd == 0) {
        if (!desk_frame_nvs_write_begin()) {
            usb_replyf("MOINK_USB ERR busy\n");
            return;
        }
        int rc = ble_frame_clear_pin();
        desk_frame_nvs_write_end();
        if (rc != 0) {
            usb_replyf("MOINK_USB ERR nvs\n");
            return;
        }
        usb_replyf("MOINK_USB OK ble_sec=just_works bonded=%d\n", ble_frame_bonded_count());
    } else if (subcmd == 1) {
        uint8_t pbuf[4];
        if (usb_read_exact(pbuf, sizeof(pbuf), USB_HDR_WAIT_MS) != 0) {
            usb_replyf("MOINK_USB ERR bad_pin\n");
            return;
        }
        uint32_t pin = ((uint32_t)pbuf[0] << 24) | ((uint32_t)pbuf[1] << 16) |
                       ((uint32_t)pbuf[2] << 8) | pbuf[3];
        if (pin > 999999u) {
            usb_replyf("MOINK_USB ERR bad_pin\n");
            return;
        }
        if (!desk_frame_nvs_write_begin()) {
            usb_replyf("MOINK_USB ERR busy\n");
            return;
        }
        int rc = ble_frame_set_pin(pin);
        desk_frame_nvs_write_end();
        if (rc != 0) {
            usb_replyf("MOINK_USB ERR nvs\n");
            return;
        }
        usb_replyf("MOINK_USB OK ble_sec=pin bonded=%d\n", ble_frame_bonded_count());
    } else if (subcmd == 2) {
        if (!desk_frame_nvs_write_begin()) {
            usb_replyf("MOINK_USB ERR busy\n");
            return;
        }
        int rc = ble_frame_unpair();
        desk_frame_nvs_write_end();
        if (rc != 0) {
            usb_replyf("MOINK_USB ERR nvs\n");
            return;
        }
        usb_replyf("MOINK_USB OK ble_sec=%s bonded=%d\n",
                   ble_frame_pin_enabled() ? "pin" : "just_works",
                   ble_frame_bonded_count());
    } else {
        usb_replyf("MOINK_USB ERR bad_subcmd\n");
    }
}

static void handle_wallpaper(uint8_t subcmd, uint8_t a1, uint8_t a2)
{
    uint8_t args[8];
    if (subcmd == 0) {
        if (usb_read_exact(args, sizeof(args), USB_HDR_WAIT_MS) != 0) {
            usb_replyf("MOINK_USB ERR bad_arg\n");
            return;
        }
        desk_cmd_handle_wallpaper(usb_reply_raw, NULL, subcmd, a1, a2, args, sizeof(args));
    } else {
        desk_cmd_handle_wallpaper(usb_reply_raw, NULL, subcmd, a1, a2, NULL, 0);
    }
}

static void handle_reboot(void)
{
    /* 重启前等待在途 Flash/NVS 提交完成；超时或忙则拒绝重启 */
    if (!desk_frame_begin_quiesce(5000, false)) {
        usb_replyf("MOINK_USB ERR busy\n");
        return;
    }
    usb_replyf("MOINK_USB OK rebooting\n");
    vTaskDelay(pdMS_TO_TICKS(150));
    desk_power_restart();
}

static void handle_frame(uint8_t a0, uint8_t a1)
{
    bool save_wp = (a0 == 1);
    bool show_wp = (a1 != 0);

    uint8_t hdr[DESK_FRAME_HDR_LEN];
    if (usb_read_exact(hdr, DESK_FRAME_HDR_LEN, USB_HDR_WAIT_MS) != 0) {
        usb_replyf("MOINK_USB ERR hdr_timeout\n");
        return;
    }

    uint16_t width = 0, height = 0, crc_hdr = 0;
    uint32_t len = 0;
    if (desk_frame_parse_hdr(hdr, &width, &height, &len, &crc_hdr) != 0) {
        usb_replyf("MOINK_USB ERR bad_header\n");
        return;
    }

    if (save_wp) {
        int cnt = 0;
        store_meta_get(&cnt, NULL);
        if (store_slots() <= 0 || cnt >= store_slots()) {
            usb_replyf("MOINK_USB ERR store_full\n");
            return;
        }
    }

    uint32_t gen = desk_frame_blob_begin(DESK_OWNER_USB, (size_t)(DESK_FRAME_HDR_LEN + len), 250);
    if (gen == 0) {
        usb_replyf("MOINK_USB ERR busy\n");
        return;
    }

    if (desk_frame_blob_append(gen, hdr, DESK_FRAME_HDR_LEN) != 0) {
        desk_frame_blob_abort(gen);
        usb_replyf("MOINK_USB ERR buf\n");
        return;
    }

    usb_replyf("MOINK_USB READY\n");

    uint32_t off = 0;
    uint16_t crc = 0xFFFF;
    int64_t last_rx = esp_timer_get_time();

    while (off < len) {
        uint32_t want = (uint32_t)sizeof(s_rx_buf);
        if (want > len - off) want = len - off;

        int n = usb_serial_jtag_read_bytes(s_rx_buf, (size_t)want, pdMS_TO_TICKS(200));
        if (n > 0) {
            last_rx = esp_timer_get_time();
            crc = desk_crc16_update(crc, s_rx_buf, (size_t)n);
            if (desk_frame_blob_append(gen, s_rx_buf, (size_t)n) != 0) {
                desk_frame_blob_abort(gen);
                usb_replyf("MOINK_USB ERR buf\n");
                return;
            }
            off += (uint32_t)n;
            continue;
        }

        if ((esp_timer_get_time() - last_rx) > (int64_t)USB_DATA_IDLE_MS * 1000LL) {
            desk_frame_blob_abort(gen);
            usb_replyf("MOINK_USB ERR timeout got=%lu\n", (unsigned long)off);
            return;
        }
    }

    if (crc != crc_hdr) {
        desk_frame_blob_abort(gen);
        usb_replyf("MOINK_USB ERR crc got=%04X want=%04X\n",
                   (unsigned)crc, (unsigned)crc_hdr);
        return;
    }

    if (save_wp) {
        int slot = -1, cnt = 0;
        bool shown = false;
        int rc = desk_frame_blob_save_wallpaper(gen, width, height, show_wp,
                                                &slot, &cnt, &shown);
        if (rc == STORE_ERR_FULL) {
            usb_replyf("MOINK_USB ERR store_full\n");
            return;
        }
        if (rc != 0) {
            usb_replyf("MOINK_USB ERR flash\n");
            return;
        }
        usb_replyf("MOINK_USB OK slot=%d wp_cnt=%d show=%d bytes=%lu crc=%04X\n",
                   slot, cnt, shown ? 1 : 0, (unsigned long)len, (unsigned)crc);
        return;
    }

    if (desk_frame_blob_commit_async(gen, width, height) != 0) {
        desk_frame_blob_abort(gen);
        usb_replyf("MOINK_USB ERR commit\n");
        return;
    }

    usb_replyf("MOINK_USB OK bytes=%lu crc=%04X\n",
               (unsigned long)len, (unsigned)crc);
}

static void usb_rx_task(void *arg)
{
    (void)arg;
    static const uint8_t MAGIC[4] = { 'M', 'O', 'U', 'S' };
    int mpos = 0;

    for (;;) {
        uint8_t b = 0;
        int n = usb_serial_jtag_read_bytes(&b, 1, pdMS_TO_TICKS(500));
        if (n <= 0) continue;

        if (b == MAGIC[mpos]) {
            mpos++;
            if (mpos == 4) {
                mpos = 0;
                uint8_t tail[4];
                if (usb_read_exact(tail, sizeof(tail), USB_HDR_WAIT_MS) != 0) {
                    continue;
                }
                switch (tail[0]) {
                case DESK_CMD_PING:
                    desk_cmd_handle_ping(usb_reply_raw, NULL, tail[1], -1);
                    break;
                case DESK_CMD_FRAME:
                    handle_frame(tail[1], tail[2]);
                    break;
                case DESK_CMD_CONFIG:
                    desk_cmd_handle_config(usb_reply_raw, NULL, tail[1], tail[2], tail[3]);
                    break;
                case DESK_CMD_CLEAR:
                    desk_cmd_handle_clear(usb_reply_raw, NULL, tail[1]);
                    break;
                case DESK_CMD_REBOOT:
                    handle_reboot();
                    break;
                case DESK_CMD_BLESEC:
                    handle_blesec(tail[1]);
                    break;
                case DESK_CMD_WALLPAPER:
                    handle_wallpaper(tail[1], tail[2], tail[3]);
                    break;
                default:
                    usb_replyf("MOINK_USB ERR unknown_cmd\n");
                    break;
                }
            }
        } else {
            mpos = (b == MAGIC[0]) ? 1 : 0;
        }
    }
}

bool usb_frame_host_connected(void)
{
    return s_started && usb_serial_jtag_is_connected();
}

void usb_frame_start(void)
{
    if (s_started) return;

    usb_serial_jtag_driver_config_t cfg = {
        .rx_buffer_size = USB_RX_RING_SZ,
        .tx_buffer_size = USB_TX_RING_SZ,
    };
    esp_err_t err = usb_serial_jtag_driver_install(&cfg);
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "usb_serial_jtag_driver_install failed: %s", esp_err_to_name(err));
        return;
    }
    usb_serial_jtag_vfs_use_driver();

    s_started = true;
    if (xTaskCreate(usb_rx_task, "usb_rx", USB_TASK_STACK, NULL, 5, NULL) != pdPASS) {
        ESP_LOGE(TAG, "usb_rx task create failed");
        s_started = false;
    }
}
