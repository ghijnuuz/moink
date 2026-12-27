#include "desk_frame.h"
#include "desk_power.h"
#include "epd_drv.h"
#include "store.h"

#include "esp_log.h"
#include "esp_partition.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#include <string.h>

static const char *TAG = "desk_frame";

#define DESK_FB_CAP         (DESK_FRAME_HDR_LEN + (EPD_A1_W / 4u) * EPD_A1_H) /* 106,000 B */
#define DESK_BLE_RX_IDLE_US (10LL * 1000000LL) /* BLE 半帧空闲 10 s 自动回收 */

typedef enum {
    DF_IDLE = 0,
    DF_RECEIVING,
    DF_PENDING,
    DF_DISPLAYING,
    DF_CLEARING,
} df_state_t;

/* 静态 DRAM 帧缓冲：彻底零 Flash 擦写，且消除堆碎片与擦写期间禁用 Cache 对 BLE 的干扰 */
static uint8_t s_fb[DESK_FB_CAP] __attribute__((aligned(4)));

/* 仅用于微秒级状态切换与拷贝保护，绝不跨 I/O 或跨任务持有 */
static SemaphoreHandle_t s_state_mtx = NULL;
static SemaphoreHandle_t s_frame_ready = NULL;

static volatile df_state_t s_state = DF_IDLE;
static volatile int s_last_disp_err = 0;
static int s_rx_owner = DESK_OWNER_NONE;
static uint32_t s_rx_gen = 0;
static size_t s_wr = 0;
static size_t s_expect_total = 0;
static int64_t s_rx_last_us = 0;
static uint16_t s_fw = EPD_A1_W;
static uint16_t s_fh = EPD_A1_H;

uint16_t desk_crc16_update(uint16_t crc, const uint8_t *d, size_t n)
{
    for (size_t i = 0; i < n; i++) {
        crc ^= (uint16_t)d[i] << 8;
        for (int b = 0; b < 8; b++) {
            crc = (crc & 0x8000) ? (uint16_t)((crc << 1) ^ 0x1021)
                                 : (uint16_t)(crc << 1);
        }
    }
    return crc;
}

int desk_frame_parse_hdr(const uint8_t hdr[DESK_FRAME_HDR_LEN],
                         uint16_t *w, uint16_t *h, uint32_t *len, uint16_t *crc)
{
    if (hdr[0] != DESK_FRAME_MAGIC0 || hdr[1] != DESK_FRAME_MAGIC1) return -1;
    if (hdr[2] != DESK_FRAME_FMT_VERSION) return -2;

    uint16_t width  = (uint16_t)((hdr[4] << 8) | hdr[5]);
    uint16_t height = (uint16_t)((hdr[6] << 8) | hdr[7]);
    uint32_t plen   = ((uint32_t)hdr[8] << 24) | ((uint32_t)hdr[9] << 16) |
                      ((uint32_t)hdr[10] << 8) | hdr[11];
    uint16_t crc_h  = (uint16_t)((hdr[12] << 8) | hdr[13]);

    if ((width & 3u) || plen != (uint32_t)(width / 4u) * (uint32_t)height) return -3;
    if (!epd_frame_geom_ok(width, height, plen)) return -4;
    if (DESK_FRAME_HDR_LEN + plen > DESK_FB_CAP) return -5;

    if (w)   *w   = width;
    if (h)   *h   = height;
    if (len) *len = plen;
    if (crc) *crc = crc_h;
    return 0;
}

static bool reap_stale_rx_locked(void)
{
    if (s_state == DF_RECEIVING && s_rx_owner == DESK_OWNER_BLE) {
        int64_t age = esp_timer_get_time() - s_rx_last_us;
        if (age > DESK_BLE_RX_IDLE_US) {
            ESP_LOGW(TAG, "reaping stale BLE RX session (gen=%lu, got=%u/%u B, idle=%lld ms)",
                     (unsigned long)s_rx_gen, (unsigned)s_wr, (unsigned)s_expect_total,
                     (long long)(age / 1000LL));
            s_state = DF_IDLE;
            s_rx_owner = DESK_OWNER_NONE;
            s_wr = 0;
            s_expect_total = 0;
            return true;
        }
    }
    return false;
}

void desk_frame_init(void)
{
    if (!s_state_mtx)   s_state_mtx   = xSemaphoreCreateMutex();
    if (!s_frame_ready) s_frame_ready = xSemaphoreCreateBinary();
    s_state = DF_IDLE;
    s_last_disp_err = 0;
    s_fw = epd_profile()->w;
    s_fh = epd_profile()->h;
    ESP_LOGI(TAG, "RAM framebuffer ready (%u bytes, zero flash wear)", (unsigned)sizeof(s_fb));
}

void desk_frame_wait(void)
{
    xSemaphoreTake(s_frame_ready, portMAX_DELAY);
}

bool desk_frame_busy(void)
{
    df_state_t st = s_state;
    return (st == DF_PENDING || st == DF_DISPLAYING || st == DF_CLEARING);
}

int desk_frame_last_error(void)
{
    return s_last_disp_err;
}

bool desk_frame_reap_stale_rx(void)
{
    if (!s_state_mtx) return false;
    bool reaped = false;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(50)) == pdTRUE) {
        reaped = reap_stale_rx_locked();
        xSemaphoreGive(s_state_mtx);
    }
    return reaped;
}

uint32_t desk_frame_blob_begin(int owner, size_t total, uint32_t wait_ms)
{
    if (!s_state_mtx || owner == DESK_OWNER_NONE) return 0;
    if (total == 0 || total > sizeof(s_fb)) return 0;

    int64_t deadline = esp_timer_get_time() + (int64_t)wait_ms * 1000LL;
    for (;;) {
        if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(50)) == pdTRUE) {
            reap_stale_rx_locked();
            if (s_state == DF_IDLE) {
                if (++s_rx_gen == 0) s_rx_gen = 1;
                uint32_t gen = s_rx_gen;
                s_state = DF_RECEIVING;
                s_rx_owner = owner;
                s_wr = 0;
                s_expect_total = total;
                s_rx_last_us = esp_timer_get_time();
                xSemaphoreGive(s_state_mtx);
                return gen;
            }
            xSemaphoreGive(s_state_mtx);
        }
        if (esp_timer_get_time() >= deadline) return 0;
        vTaskDelay(pdMS_TO_TICKS(10));
    }
}

int desk_frame_blob_append(uint32_t gen, const void *d, size_t n)
{
    if (!s_state_mtx || gen == 0 || (!d && n > 0)) return -1;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return -1;

    if (s_state != DF_RECEIVING || gen != s_rx_gen) {
        xSemaphoreGive(s_state_mtx);
        return -2;
    }
    if (n > s_expect_total - s_wr) {
        xSemaphoreGive(s_state_mtx);
        return -1;
    }
    if (n > 0) {
        memcpy(s_fb + s_wr, d, n);
        s_wr += n;
    }
    s_rx_last_us = esp_timer_get_time();
    xSemaphoreGive(s_state_mtx);
    return 0;
}

void desk_frame_blob_abort(uint32_t gen)
{
    if (!s_state_mtx || gen == 0) return;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return;
    if (s_state == DF_RECEIVING && gen == s_rx_gen) {
        s_state = DF_IDLE;
        s_rx_owner = DESK_OWNER_NONE;
        s_wr = 0;
        s_expect_total = 0;
    }
    xSemaphoreGive(s_state_mtx);
}

void desk_frame_abort_owner(int owner)
{
    if (!s_state_mtx || owner == DESK_OWNER_NONE) return;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return;
    if (s_state == DF_RECEIVING && s_rx_owner == owner) {
        s_state = DF_IDLE;
        s_rx_owner = DESK_OWNER_NONE;
        s_wr = 0;
        s_expect_total = 0;
    }
    xSemaphoreGive(s_state_mtx);
}

int desk_frame_blob_commit_async(uint32_t gen, uint16_t w, uint16_t h)
{
    if (!s_state_mtx || gen == 0) return -1;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return -1;

    if (s_state != DF_RECEIVING || gen != s_rx_gen || s_wr != s_expect_total) {
        xSemaphoreGive(s_state_mtx);
        return -1;
    }
    /* ★ 原子切入 DF_PENDING 后再释放状态锁：另一通道绝不可能在 frame_task 醒来前覆写 s_fb */
    s_fw = w;
    s_fh = h;
    s_last_disp_err = 0;
    s_rx_owner = DESK_OWNER_NONE;
    s_state = DF_PENDING;
    xSemaphoreGive(s_state_mtx);

    xSemaphoreGive(s_frame_ready);
    return 0;
}

int desk_frame_display_now(void)
{
    if (!s_state_mtx) return -1;
    uint16_t w = 0, h = 0;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(1000)) != pdTRUE) {
        return -2;
    }
    if (s_state != DF_PENDING) {
        xSemaphoreGive(s_state_mtx);
        return 0;
    }
    s_state = DF_DISPLAYING;
    w = s_fw;
    h = s_fh;
    xSemaphoreGive(s_state_mtx);

    desk_power_busy_begin();
    int r = epd_display_2bpp_wh(s_fb + DESK_FRAME_HDR_LEN, w, h);
    if (r == 0) {
        epd_panel_deep_sleep();
    } else {
        ESP_LOGE(TAG, "epd_display_2bpp_wh failed: rc=%d", r);
    }
    desk_power_busy_end();

    if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
        s_last_disp_err = r;
        s_state = DF_IDLE;
        xSemaphoreGive(s_state_mtx);
    }
    return r;
}

static void desk_clear_task(void *arg)
{
    int cycles = (int)(intptr_t)arg;
    desk_power_busy_begin();
    int r = epd_clear_cycles(cycles);
    if (r != 0) {
        ESP_LOGE(TAG, "epd_clear_cycles(%d) failed: rc=%d", cycles, r);
    }
    desk_power_busy_end();

    if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
        s_last_disp_err = r;
        s_state = DF_IDLE;
        xSemaphoreGive(s_state_mtx);
    }
    vTaskDelete(NULL);
}

int desk_frame_clear_async(int cycles)
{
    if (!s_state_mtx) return -2;
    if (cycles < 1) cycles = 1;
    if (cycles > 4) cycles = 4;

    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return -1;
    reap_stale_rx_locked();
    if (s_state != DF_IDLE) {
        xSemaphoreGive(s_state_mtx);
        return -1;
    }
    s_state = DF_CLEARING;
    s_last_disp_err = 0;
    xSemaphoreGive(s_state_mtx);

    if (xTaskCreate(desk_clear_task, "desk_clr", 4096, (void *)(intptr_t)cycles, 4, NULL) != pdPASS) {
        if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
            s_state = DF_IDLE;
            xSemaphoreGive(s_state_mtx);
        }
        return -2;
    }
    return 0;
}

int desk_frame_display_slot(int slot)
{
    if (!s_state_mtx) return -1;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(500)) != pdTRUE) return -1;
    reap_stale_rx_locked();
    if (s_state != DF_IDLE) {
        xSemaphoreGive(s_state_mtx);
        return -1;
    }
    s_state = DF_DISPLAYING;
    xSemaphoreGive(s_state_mtx);

    int r = -1;
    const esp_partition_t *sp = store_part();
    int phys = store_slot_phys(slot);
    if (sp && phys >= 0) {
        uint32_t off = (uint32_t)phys * STORE_SLOT_SZ;
        uint8_t hdr[DESK_FRAME_HDR_LEN];
        uint16_t w = 0, h = 0;
        uint32_t len = 0;
        if (esp_partition_read(sp, off, hdr, sizeof(hdr)) == ESP_OK &&
            desk_frame_parse_hdr(hdr, &w, &h, &len, NULL) == 0) {
            const void *p = NULL;
            esp_partition_mmap_handle_t hh;
            if (esp_partition_mmap(sp, off, STORE_SLOT_SZ, ESP_PARTITION_MMAP_DATA,
                                   &p, &hh) == ESP_OK) {
                desk_power_busy_begin();
                r = epd_display_2bpp_wh((const uint8_t *)p + DESK_FRAME_HDR_LEN, w, h);
                esp_partition_munmap(hh);
                if (r == 0) epd_panel_deep_sleep();
                desk_power_busy_end();
            }
        }
    }

    if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
        s_last_disp_err = r;
        s_state = DF_IDLE;
        xSemaphoreGive(s_state_mtx);
    }
    return r;
}
