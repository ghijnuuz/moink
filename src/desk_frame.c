#include "desk_frame.h"
#include "desk_power.h"
#include "desk_wallpaper.h"
#include "epd_drv.h"
#include "store.h"

#include "esp_log.h"
#include "esp_partition.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "nvs.h"

#include <string.h>

static const char *TAG = "desk_frame";

#define DESK_FB_CAP         (DESK_FRAME_HDR_LEN + (EPD_A1_W / 4u) * EPD_A1_H) /* 106,000 B */
#define DESK_BLE_RX_IDLE_US (10LL * 1000000LL) /* BLE 半帧空闲 10 s 自动回收 */

typedef enum {
    DF_IDLE = 0,
    DF_RECEIVING,
    DF_SAVING,
    DF_STORE_OP,
    DF_PENDING,
    DF_DISPLAYING,
    DF_CLEARING,
} df_state_t;

typedef enum {
    DF_JOB_NONE = 0,
    DF_JOB_DISPLAY_LIVE,
    DF_JOB_DISPLAY_SAVED_WP,
    DF_JOB_SAVE_WP,
    DF_JOB_DISPLAY_SLOT,
    DF_JOB_CLEAR_EPD,
} df_job_t;

static uint8_t s_fb[DESK_FB_CAP] __attribute__((aligned(4)));

static SemaphoreHandle_t s_state_mtx = NULL;
static SemaphoreHandle_t s_frame_ready = NULL;

static volatile df_state_t s_state = DF_IDLE;
static volatile bool s_quiescing = false;
static volatile int s_nvs_writers = 0;
static volatile int s_last_disp_err = 0;

static df_job_t s_job = DF_JOB_NONE;
static bool s_save_show = false;
static uint16_t s_save_crc = 0;
static size_t s_save_payload_len = 0;
static desk_save_done_fn s_save_cb = NULL;
static void *s_save_ctx = NULL;

static int s_slot_req = -1;
static bool s_slot_from_auto = false;
static bool s_slot_expected_active = false;
static int s_clear_cycles = 2;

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

uint64_t desk_frame_hash64(const uint8_t *d, size_t n)
{
    uint64_t h = 0xcbf29ce484222325ULL;
    for (size_t i = 0; i < n; i++) {
        h ^= (uint64_t)d[i];
        h *= 0x100000001b3ULL;
    }
    return (h == 0ULL) ? 1ULL : h;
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

static void reset_rx_locked(void)
{
    s_state = DF_IDLE;
    s_rx_owner = DESK_OWNER_NONE;
    s_wr = 0;
    s_expect_total = 0;
}

static bool reap_stale_rx_locked(void)
{
    if (s_state == DF_RECEIVING && s_rx_owner == DESK_OWNER_BLE) {
        int64_t age = esp_timer_get_time() - s_rx_last_us;
        if (age > DESK_BLE_RX_IDLE_US) {
            ESP_LOGW(TAG, "reaping stale BLE RX session (gen=%lu, got=%u/%u B, idle=%lld ms)",
                     (unsigned long)s_rx_gen, (unsigned)s_wr, (unsigned)s_expect_total,
                     (long long)(age / 1000LL));
            reset_rx_locked();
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
    s_quiescing = false;
    s_nvs_writers = 0;
    s_last_disp_err = 0;
    s_job = DF_JOB_NONE;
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
    return (st == DF_SAVING || st == DF_STORE_OP ||
            st == DF_PENDING || st == DF_DISPLAYING || st == DF_CLEARING);
}

bool desk_frame_is_idle(void)
{
    return !s_quiescing && (s_state == DF_IDLE);
}

bool desk_frame_is_quiescing(void)
{
    return s_quiescing;
}

int desk_frame_last_error(void)
{
    return s_last_disp_err;
}

bool desk_frame_nvs_write_begin(void)
{
    if (!s_state_mtx) return false;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(500)) != pdTRUE) return false;
    if (s_quiescing) {
        xSemaphoreGive(s_state_mtx);
        return false;
    }
    s_nvs_writers++;
    desk_power_busy_begin();
    xSemaphoreGive(s_state_mtx);
    return true;
}

void desk_frame_nvs_write_end(void)
{
    if (!s_state_mtx) return;
    if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
        if (s_nvs_writers > 0) s_nvs_writers--;
        desk_power_busy_end();
        xSemaphoreGive(s_state_mtx);
    }
}

static bool wait_quiesce_done(uint32_t wait_ms, bool wait_all)
{
    int64_t deadline = esp_timer_get_time() + (int64_t)wait_ms * 1000LL;
    for (;;) {
        df_state_t st = s_state;
        int nvs_w = s_nvs_writers;
        if (s_state_mtx && xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(50)) == pdTRUE) {
            st = s_state;
            nvs_w = s_nvs_writers;
            xSemaphoreGive(s_state_mtx);
        }
        bool done = wait_all
                        ? (st == DF_IDLE && nvs_w == 0)
                        : (st != DF_SAVING && st != DF_STORE_OP && nvs_w == 0);
        if (done) return true;
        if (esp_timer_get_time() >= deadline) {
            ESP_LOGW(TAG, "quiesce timeout (%ums, state=%d, nvs_w=%d)",
                     (unsigned)wait_ms, (int)st, nvs_w);
            return false;
        }
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}

bool desk_frame_begin_quiesce(uint32_t wait_ms, bool wait_all)
{
    if (!s_state_mtx) return false;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(500)) != pdTRUE) return false;
    if (s_quiescing) {
        xSemaphoreGive(s_state_mtx);
        return false;
    }
    s_quiescing = true;
    if (s_state == DF_RECEIVING) reset_rx_locked();
    xSemaphoreGive(s_state_mtx);

    if (!wait_quiesce_done(wait_ms, wait_all)) {
        desk_frame_end_quiesce();
        return false;
    }
    return true;
}

void desk_frame_end_quiesce(void)
{
    if (!s_state_mtx) return;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(500)) == pdTRUE) {
        s_quiescing = false;
        xSemaphoreGive(s_state_mtx);
    }
}

void desk_frame_lowbat_quiesce(uint32_t wait_ms)
{
    if (s_state_mtx && xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(500)) == pdTRUE) {
        s_quiescing = true;
        if (s_state == DF_RECEIVING) reset_rx_locked();
        xSemaphoreGive(s_state_mtx);
    } else {
        s_quiescing = true;
    }
    (void)wait_quiesce_done(wait_ms, false);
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
            if (!s_quiescing && s_state == DF_IDLE) {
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
            bool q = s_quiescing;
            xSemaphoreGive(s_state_mtx);
            if (q) return 0;
        }
        if (esp_timer_get_time() >= deadline) return 0;
        vTaskDelay(pdMS_TO_TICKS(10));
    }
}

int desk_frame_blob_append(uint32_t gen, const void *d, size_t n)
{
    if (!s_state_mtx || gen == 0 || (!d && n > 0)) return -1;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return -1;

    if (s_quiescing || s_state != DF_RECEIVING || gen != s_rx_gen) {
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
    if (s_state == DF_RECEIVING && gen == s_rx_gen) reset_rx_locked();
    xSemaphoreGive(s_state_mtx);
}

void desk_frame_abort_owner(int owner)
{
    if (!s_state_mtx || owner == DESK_OWNER_NONE) return;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return;
    if (s_state == DF_RECEIVING && s_rx_owner == owner) reset_rx_locked();
    xSemaphoreGive(s_state_mtx);
}

int desk_frame_blob_commit_async(uint32_t gen, uint16_t w, uint16_t h)
{
    if (!s_state_mtx || gen == 0) return -1;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return -1;

    if (s_quiescing || s_state != DF_RECEIVING ||
        gen != s_rx_gen || s_wr != s_expect_total) {
        xSemaphoreGive(s_state_mtx);
        return -1;
    }
    s_fw = w;
    s_fh = h;
    s_last_disp_err = 0;
    s_rx_owner = DESK_OWNER_NONE;
    s_job = DF_JOB_DISPLAY_LIVE;
    s_state = DF_PENDING;
    xSemaphoreGive(s_state_mtx);

    /* 立刻清空上一帧 live_tag，杜绝异步刷屏期间 PING 报出旧帧摘要导致客户端误判 unchanged */
    desk_wallpaper_on_display_started();
    xSemaphoreGive(s_frame_ready);
    return 0;
}

int desk_frame_blob_save_wallpaper_async(uint32_t gen, uint16_t w, uint16_t h,
                                         bool show_now, uint16_t crc,
                                         desk_save_done_fn done_cb, void *cb_ctx)
{
    if (!s_state_mtx || gen == 0) return -1;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return -1;
    if (s_quiescing || s_state != DF_RECEIVING || gen != s_rx_gen ||
        s_wr != s_expect_total || s_expect_total <= DESK_FRAME_HDR_LEN) {
        xSemaphoreGive(s_state_mtx);
        return -1;
    }
    s_fw = w;
    s_fh = h;
    s_save_show = show_now;
    s_save_crc = crc;
    s_save_payload_len = s_expect_total - DESK_FRAME_HDR_LEN;
    s_save_cb = done_cb;
    s_save_ctx = cb_ctx;
    s_rx_owner = DESK_OWNER_NONE;
    s_job = DF_JOB_SAVE_WP;
    s_state = DF_SAVING;
    xSemaphoreGive(s_state_mtx);

    xSemaphoreGive(s_frame_ready);
    return 0;
}

/* 将 s_fb 中的当前帧写入 store 分区并同步壁纸逻辑槽位（USB 同步 / BLE 异步共用）。 */
static int save_fb_to_store(size_t payload_len, int *out_cnt)
{
    desk_power_busy_begin();
    int slot = store_save_frame(
        s_fb, DESK_FRAME_HDR_LEN,
        s_fb + DESK_FRAME_HDR_LEN, (uint32_t)payload_len,
        NULL, 0
    );
    int cnt = 0;
    if (slot >= 0) {
        desk_wallpaper_on_slot_inserted(slot);
        store_meta_get(&cnt, NULL);
    }
    desk_power_busy_end();
    if (out_cnt) *out_cnt = cnt;
    return slot;
}

int desk_frame_blob_save_wallpaper(uint32_t gen, uint16_t w, uint16_t h,
                                   bool show_now, int *out_slot, int *out_cnt,
                                   bool *out_shown)
{
    if (out_shown) *out_shown = false;
    if (!s_state_mtx || gen == 0) return -1;

    size_t total = 0;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return -1;
    if (s_quiescing || s_state != DF_RECEIVING || gen != s_rx_gen ||
        s_wr != s_expect_total || s_expect_total <= DESK_FRAME_HDR_LEN) {
        xSemaphoreGive(s_state_mtx);
        return -1;
    }
    total = s_expect_total;
    s_rx_owner = DESK_OWNER_NONE;
    s_state = DF_SAVING;
    xSemaphoreGive(s_state_mtx);

    int cnt = 0;
    int slot = save_fb_to_store(total - DESK_FRAME_HDR_LEN, &cnt);
    if (slot < 0) {
        if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
            s_state = DF_IDLE;
            xSemaphoreGive(s_state_mtx);
        }
        return slot;
    }

    if (out_slot) *out_slot = slot;
    if (out_cnt)  *out_cnt  = cnt;

    bool do_show = false;
    if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
        if (show_now && !s_quiescing) {
            s_fw = w;
            s_fh = h;
            s_slot_req = slot;
            s_last_disp_err = 0;
            s_job = DF_JOB_DISPLAY_SAVED_WP;
            s_state = DF_PENDING;
            do_show = true;
        } else {
            s_state = DF_IDLE;
        }
        xSemaphoreGive(s_state_mtx);
    }
    if (out_shown) *out_shown = do_show;
    if (do_show) {
        desk_wallpaper_on_display_started();
        xSemaphoreGive(s_frame_ready);
    }
    return 0;
}

int desk_frame_clear_async(int cycles)
{
    if (!s_state_mtx) return -2;
    if (cycles < 1) cycles = 1;
    if (cycles > 4) cycles = 4;

    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return -1;
    reap_stale_rx_locked();
    if (s_quiescing || s_state != DF_IDLE) {
        xSemaphoreGive(s_state_mtx);
        return -1;
    }
    s_clear_cycles = cycles;
    s_last_disp_err = 0;
    s_job = DF_JOB_CLEAR_EPD;
    s_state = DF_CLEARING;
    xSemaphoreGive(s_state_mtx);

    xSemaphoreGive(s_frame_ready);
    return 0;
}

int desk_frame_display_slot_async(uint8_t slot, bool from_auto, bool expected_active, int *out_slot)
{
    if (!s_state_mtx) return -3;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return -3;
    reap_stale_rx_locked();
    if (s_quiescing || s_state != DF_IDLE) {
        xSemaphoreGive(s_state_mtx);
        return -3;
    }

    int count = 0, cur = 0;
    store_meta_get(&count, &cur);
    if (count <= 0) {
        xSemaphoreGive(s_state_mtx);
        return -1;
    }

    int target = 0;
    if (slot == 0xFFu) {
        int shown = desk_wallpaper_current_shown_slot();
        int base = (shown >= 0 && shown < count) ? shown : cur;
        target = (base + 1) % count;
    } else {
        target = (int)slot;
    }
    if (target < 0 || target >= count) {
        xSemaphoreGive(s_state_mtx);
        return -2;
    }

    s_slot_req = target;
    s_slot_from_auto = from_auto;
    s_slot_expected_active = expected_active;
    s_last_disp_err = 0;
    s_job = DF_JOB_DISPLAY_SLOT;
    s_state = DF_PENDING;
    xSemaphoreGive(s_state_mtx);

    if (out_slot) *out_slot = target;
    xSemaphoreGive(s_frame_ready);
    return 0;
}

int desk_frame_store_delete_sync(int slot, int *out_cnt, int *out_cur)
{
    if (!s_state_mtx) return STORE_DEL_EBUSY;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return STORE_DEL_EBUSY;
    reap_stale_rx_locked();
    if (s_quiescing || s_state != DF_IDLE) {
        xSemaphoreGive(s_state_mtx);
        return STORE_DEL_EBUSY;
    }
    s_state = DF_STORE_OP;
    xSemaphoreGive(s_state_mtx);

    desk_power_busy_begin();
    int rc = store_delete_slot(slot);
    if (rc == STORE_DEL_OK) {
        desk_wallpaper_on_slot_deleted(slot);
    }
    int cnt = 0, cur = 0;
    store_meta_get(&cnt, &cur);
    desk_power_busy_end();

    if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
        s_state = DF_IDLE;
        xSemaphoreGive(s_state_mtx);
    }
    if (out_cnt) *out_cnt = cnt;
    if (out_cur) *out_cur = cur;
    return rc;
}

int desk_frame_store_clear_sync(void)
{
    if (!s_state_mtx) return -1;
    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return -1;
    reap_stale_rx_locked();
    if (s_quiescing || s_state != DF_IDLE) {
        xSemaphoreGive(s_state_mtx);
        return -1;
    }
    s_state = DF_STORE_OP;
    xSemaphoreGive(s_state_mtx);

    desk_power_busy_begin();
    store_clear();
    int cnt = -1;
    store_meta_get(&cnt, NULL);
    int rc = (cnt == 0) ? 0 : -2;
    if (rc == 0) {
        desk_wallpaper_on_store_cleared();
    }
    desk_power_busy_end();

    if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
        s_state = DF_IDLE;
        xSemaphoreGive(s_state_mtx);
    }
    return rc;
}

int desk_frame_factory_reset_store(void)
{
    store_clear();

    nvs_handle_t h;
    esp_err_t e = nvs_open("store", NVS_READWRITE, &h);
    if (e == ESP_OK) {
        e = nvs_erase_all(h);
        if (e == ESP_OK) e = nvs_commit(h);
        nvs_close(h);
    } else if (e == ESP_ERR_NVS_NOT_FOUND) {
        e = ESP_OK;
    }

    int cnt = -1;
    store_meta_get(&cnt, NULL);
    if (e != ESP_OK || cnt != 0) {
        ESP_LOGE(TAG, "factory reset: store erase failed (err=%d cnt=%d)", (int)e, cnt);
        return -1;
    }
    desk_wallpaper_on_store_cleared();
    return 0;
}

/* 刷屏成功后的 store_meta_set 走同一 nvs_write 准入检查：停机期间跳过非必要游标写盘。 */
static void commit_displayed_slot_meta(int target)
{
    if (!desk_frame_nvs_write_begin()) {
        ESP_LOGW(TAG, "quiescing: skipping post-display store_meta_set (slot=%d)", target);
        return;
    }
    int cnt = 0;
    store_meta_get(&cnt, NULL);
    store_meta_set(cnt, target);
    desk_wallpaper_on_shown(target);
    desk_frame_nvs_write_end();
}

static int run_display_slot(int target)
{
    int r = -1;
    const esp_partition_t *sp = store_part();
    int phys = store_slot_phys(target);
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
    return r;
}

int desk_frame_process_pending(void)
{
    if (!s_state_mtx) return -1;
    df_job_t job = DF_JOB_NONE;
    uint16_t w = 0, h = 0, save_crc = 0;
    bool show_now = false;
    size_t save_plen = 0;
    desk_save_done_fn save_cb = NULL;
    void *save_ctx = NULL;
    int slot_req = -1;
    bool from_auto = false;
    bool expected_active = false;
    int clear_cycles = 2;

    if (xSemaphoreTake(s_state_mtx, pdMS_TO_TICKS(1000)) != pdTRUE) {
        return -2;
    }
    job = s_job;
    s_job = DF_JOB_NONE;
    if ((job == DF_JOB_DISPLAY_LIVE || job == DF_JOB_DISPLAY_SAVED_WP) && s_state == DF_PENDING) {
        s_state = DF_DISPLAYING;
        w = s_fw;
        h = s_fh;
        slot_req = s_slot_req;
    } else if (job == DF_JOB_SAVE_WP && s_state == DF_SAVING) {
        w = s_fw;
        h = s_fh;
        show_now = s_save_show;
        save_crc = s_save_crc;
        save_plen = s_save_payload_len;
        save_cb = s_save_cb;
        save_ctx = s_save_ctx;
        s_save_cb = NULL;
        s_save_ctx = NULL;
    } else if (job == DF_JOB_DISPLAY_SLOT && s_state == DF_PENDING) {
        s_state = DF_DISPLAYING;
        slot_req = s_slot_req;
        from_auto = s_slot_from_auto;
        expected_active = s_slot_expected_active;
    } else if (job == DF_JOB_CLEAR_EPD && s_state == DF_CLEARING) {
        clear_cycles = s_clear_cycles;
    } else {
        xSemaphoreGive(s_state_mtx);
        return 0;
    }
    xSemaphoreGive(s_state_mtx);

    /* ---- 1) 清残影 ---- */
    if (job == DF_JOB_CLEAR_EPD) {
        desk_wallpaper_on_display_started();
        desk_power_busy_begin();
        int r = epd_clear_cycles(clear_cycles);
        if (r != 0) {
            ESP_LOGE(TAG, "epd_clear_cycles(%d) failed: rc=%d", clear_cycles, r);
        }
        desk_power_busy_end();
        desk_wallpaper_on_cleared();
        if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
            s_last_disp_err = r;
            s_state = DF_IDLE;
            xSemaphoreGive(s_state_mtx);
        }
        return r;
    }

    /* ---- 3) 从 store 槽刷出壁纸（按键 / wp show / 空闲自动切换） ---- */
    if (job == DF_JOB_DISPLAY_SLOT) {
        if (s_quiescing || (from_auto && !desk_wallpaper_auto_still_due(expected_active))) {
            if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
                s_state = DF_IDLE;
                xSemaphoreGive(s_state_mtx);
            }
            return 0;
        }
        desk_wallpaper_on_display_started();
        int r = run_display_slot(slot_req);
        if (r == 0) {
            commit_displayed_slot_meta(slot_req);
            ESP_LOGI(TAG, "displayed wallpaper slot %d", slot_req);
        } else {
            if (from_auto) {
                desk_wallpaper_on_auto_display_failed(expected_active);
            }
            ESP_LOGW(TAG, "display wallpaper slot %d failed (rc=%d)", slot_req, r);
        }
        if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
            s_last_disp_err = r;
            s_state = DF_IDLE;
            xSemaphoreGive(s_state_mtx);
        }
        return r;
    }

    /* ---- 3) BLE 异步存壁纸 ---- */
    int saved_slot = -1;
    if (job == DF_JOB_SAVE_WP) {
        int cnt = 0;
        int slot = save_fb_to_store(save_plen, &cnt);

        if (slot < 0) {
            if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
                s_state = DF_IDLE;
                xSemaphoreGive(s_state_mtx);
            }
            if (save_cb) {
                save_cb(save_ctx, slot, -1, 0, (uint32_t)save_plen, save_crc, false);
            }
            return slot;
        }

        bool do_show = false;
        if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
            if (show_now && !s_quiescing) {
                s_last_disp_err = 0;
                s_state = DF_DISPLAYING;
                do_show = true;
            } else {
                s_state = DF_IDLE;
            }
            xSemaphoreGive(s_state_mtx);
        }
        if (!do_show) {
            if (save_cb) {
                save_cb(save_ctx, 0, slot, cnt, (uint32_t)save_plen, save_crc, false);
            }
            return 0;
        }
        saved_slot = slot;
        desk_wallpaper_on_display_started();
        if (save_cb) {
            save_cb(save_ctx, 0, slot, cnt, (uint32_t)save_plen, save_crc, true);
        }
    } else if (job == DF_JOB_DISPLAY_SAVED_WP) {
        saved_slot = slot_req;
    }

    /* ---- 5) 实时推图或刚存壁纸的物理刷屏 ---- */
    uint64_t live_tag = 0;
    if (job == DF_JOB_DISPLAY_LIVE) {
        size_t total_len = DESK_FRAME_HDR_LEN + (size_t)(w / 4u) * (size_t)h;
        if (total_len <= sizeof(s_fb)) {
            live_tag = desk_frame_hash64(s_fb, total_len);
        }
    }

    desk_power_busy_begin();
    int r = epd_display_2bpp_wh(s_fb + DESK_FRAME_HDR_LEN, w, h);
    if (r == 0) {
        epd_panel_deep_sleep();
    } else {
        ESP_LOGE(TAG, "epd_display_2bpp_wh failed: rc=%d", r);
    }
    desk_power_busy_end();

    if (r == 0) {
        if (job == DF_JOB_DISPLAY_LIVE) {
            desk_wallpaper_on_live_displayed(live_tag);
        } else if (saved_slot >= 0) {
            commit_displayed_slot_meta(saved_slot);
        }
    }

    if (xSemaphoreTake(s_state_mtx, portMAX_DELAY) == pdTRUE) {
        s_last_disp_err = r;
        s_state = DF_IDLE;
        xSemaphoreGive(s_state_mtx);
    }
    return r;
}
