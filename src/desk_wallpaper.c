#include "desk_wallpaper.h"
#include "desk_frame.h"
#include "store.h"

#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "nvs.h"

static const char *TAG = "desk_wp";

#define WP_NVS_NS       "desk_wp"
#define WP_NVS_KEY_IDLE "idle_s"
#define WP_NVS_KEY_ROT  "rot_s"

/* 双锁分离：
 *   s_cfg_mtx 串行化 NVS 配置写盘；
 *   s_mtx     仅保护内存态微秒级读写，绝不跨 NVS I/O 持有。 */
static SemaphoreHandle_t s_cfg_mtx = NULL;
static SemaphoreHandle_t s_mtx     = NULL;

static uint32_t s_idle_s       = DESK_WP_DEFAULT_IDLE_S;
static uint32_t s_rot_s        = DESK_WP_DEFAULT_ROT_S;
static bool     s_wp_active    = false;
static int      s_shown_slot   = -1;    /* 实际成功刷上屏的壁纸逻辑槽号（独立于 store cur） */
static bool     s_live_shown   = false; /* 开机后是否最近一次成功刷新了实时看板 */
static uint64_t s_live_tag     = 0;     /* 最近一次成功刷新实时看板的 64 位 FNV-1a 摘要 */
static int64_t  s_last_push_us = 0;
static int64_t  s_last_wp_us   = 0;

static bool valid_sec(uint32_t v)
{
    return (v == 0u) || (v >= DESK_WP_MIN_SEC && v <= DESK_WP_MAX_SEC);
}

static void wp_nvs_load(void)
{
    s_idle_s = DESK_WP_DEFAULT_IDLE_S;
    s_rot_s  = DESK_WP_DEFAULT_ROT_S;

    nvs_handle_t h;
    if (nvs_open(WP_NVS_NS, NVS_READONLY, &h) != ESP_OK) return;
    uint32_t v = 0;
    if (nvs_get_u32(h, WP_NVS_KEY_IDLE, &v) == ESP_OK && valid_sec(v)) {
        s_idle_s = v;
    }
    if (nvs_get_u32(h, WP_NVS_KEY_ROT, &v) == ESP_OK && valid_sec(v)) {
        s_rot_s = v;
    }
    nvs_close(h);
}

static int wp_nvs_save(uint32_t idle_s, uint32_t rot_s)
{
    nvs_handle_t h;
    if (nvs_open(WP_NVS_NS, NVS_READWRITE, &h) != ESP_OK) return -1;
    esp_err_t e = nvs_set_u32(h, WP_NVS_KEY_IDLE, idle_s);
    if (e == ESP_OK) e = nvs_set_u32(h, WP_NVS_KEY_ROT, rot_s);
    if (e == ESP_OK) e = nvs_commit(h);
    nvs_close(h);
    return (e == ESP_OK) ? 0 : -1;
}

void desk_wallpaper_init(void)
{
    if (!s_cfg_mtx) s_cfg_mtx = xSemaphoreCreateMutex();
    if (!s_mtx)     s_mtx     = xSemaphoreCreateMutex();

    wp_nvs_load();
    int64_t now = esp_timer_get_time();
    s_wp_active = false;
    s_shown_slot = -1;
    s_live_shown = false;
    s_live_tag = 0;
    s_last_push_us = now;
    s_last_wp_us = now;

    int cnt = 0, cur = 0;
    store_meta_get(&cnt, &cur);
    ESP_LOGI(TAG, "wallpaper ready: idle=%lus rot=%lus slots=%d cur=%d",
             (unsigned long)s_idle_s, (unsigned long)s_rot_s, cnt, cur);
}

void desk_wallpaper_get_status(desk_wp_status_t *out)
{
    if (!out) return;
    int cnt = 0, store_cur = 0;
    store_meta_get(&cnt, &store_cur);
    out->count = cnt;
    out->cur = store_cur;
    out->active = false;
    out->live_shown = false;
    out->live_tag = 0;
    out->idle_s = DESK_WP_DEFAULT_IDLE_S;
    out->rot_s = DESK_WP_DEFAULT_ROT_S;

    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        bool act = s_wp_active && (s_shown_slot >= 0) && (s_shown_slot < cnt);
        out->active = act;
        out->cur = act ? s_shown_slot : store_cur;
        out->live_shown = s_live_shown;
        out->live_tag = s_live_shown ? s_live_tag : 0ULL;
        out->idle_s = s_idle_s;
        out->rot_s  = s_rot_s;
        xSemaphoreGive(s_mtx);
    }
}

int desk_wallpaper_current_shown_slot(void)
{
    int cnt = 0;
    store_meta_get(&cnt, NULL);
    int slot = -1;
    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        if (s_wp_active && s_shown_slot >= 0 && s_shown_slot < cnt) {
            slot = s_shown_slot;
        }
        xSemaphoreGive(s_mtx);
    }
    return slot;
}

int desk_wallpaper_set_config(uint32_t idle_s, uint32_t rot_s)
{
    if (!s_cfg_mtx || !s_mtx) return -2;
    if (!desk_frame_nvs_write_begin()) return -3;

    if (xSemaphoreTake(s_cfg_mtx, pdMS_TO_TICKS(2000)) != pdTRUE) {
        desk_frame_nvs_write_end();
        return -3;
    }

    uint32_t cur_idle = DESK_WP_DEFAULT_IDLE_S;
    uint32_t cur_rot  = DESK_WP_DEFAULT_ROT_S;
    if (xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        cur_idle = s_idle_s;
        cur_rot  = s_rot_s;
        xSemaphoreGive(s_mtx);
    }

    uint32_t next_idle = (idle_s == DESK_WP_KEEP_U32) ? cur_idle : idle_s;
    uint32_t next_rot  = (rot_s  == DESK_WP_KEEP_U32) ? cur_rot  : rot_s;

    if (!valid_sec(next_idle) || !valid_sec(next_rot)) {
        xSemaphoreGive(s_cfg_mtx);
        desk_frame_nvs_write_end();
        return -1;
    }

    if (wp_nvs_save(next_idle, next_rot) != 0) {
        xSemaphoreGive(s_cfg_mtx);
        desk_frame_nvs_write_end();
        return -2;
    }

    int64_t now = esp_timer_get_time();
    if (xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        bool idle_turned_on = (s_idle_s == 0u && next_idle > 0u);
        s_idle_s = next_idle;
        s_rot_s  = next_rot;
        if (idle_turned_on) {
            s_last_push_us = now;
        }
        xSemaphoreGive(s_mtx);
    }

    xSemaphoreGive(s_cfg_mtx);
    desk_frame_nvs_write_end();

    ESP_LOGI(TAG, "wallpaper config updated: idle=%lus rot=%lus",
             (unsigned long)next_idle, (unsigned long)next_rot);
    return 0;
}

void desk_wallpaper_on_display_started(void)
{
    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        s_live_shown = false;
        s_live_tag = 0;
        xSemaphoreGive(s_mtx);
    }
}

void desk_wallpaper_on_live_displayed(uint64_t live_tag)
{
    int64_t now = esp_timer_get_time();
    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        s_wp_active = false;
        s_shown_slot = -1;
        s_live_shown = true;
        s_live_tag = live_tag;
        s_last_push_us = now;
        xSemaphoreGive(s_mtx);
    }
}

void desk_wallpaper_on_shown(int slot)
{
    int64_t now = esp_timer_get_time();
    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        s_wp_active = (slot >= 0);
        s_shown_slot = slot;
        s_live_shown = false;
        s_live_tag = 0;
        s_last_wp_us = now;
        xSemaphoreGive(s_mtx);
    }
}

void desk_wallpaper_on_cleared(void)
{
    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        s_wp_active = false;
        s_shown_slot = -1;
        s_live_shown = false;
        s_live_tag = 0;
        xSemaphoreGive(s_mtx);
    }
}

void desk_wallpaper_on_keepalive(void)
{
    int64_t now = esp_timer_get_time();
    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        if (!s_wp_active) {
            s_last_push_us = now;
        }
        xSemaphoreGive(s_mtx);
    }
}

void desk_wallpaper_on_auto_display_failed(bool was_active)
{
    int64_t now = esp_timer_get_time();
    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        if (!was_active) {
            s_last_push_us = now - (int64_t)s_idle_s * 1000000LL + 60LL * 1000000LL;
        } else {
            s_last_wp_us = now - (int64_t)s_rot_s * 1000000LL + 60LL * 1000000LL;
        }
        xSemaphoreGive(s_mtx);
    }
}

void desk_wallpaper_on_slot_inserted(int inserted_slot)
{
    if (inserted_slot < 0) return;
    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        if (s_wp_active && s_shown_slot >= inserted_slot) {
            s_shown_slot++;
        }
        xSemaphoreGive(s_mtx);
    }
}

void desk_wallpaper_on_slot_deleted(int deleted_slot)
{
    if (deleted_slot < 0) return;
    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        if (s_wp_active && s_shown_slot >= 0) {
            if (deleted_slot == s_shown_slot) {
                s_wp_active = false;
                s_shown_slot = -1;
            } else if (deleted_slot < s_shown_slot) {
                s_shown_slot--;
            }
        }
        xSemaphoreGive(s_mtx);
    }
}

void desk_wallpaper_on_store_cleared(void)
{
    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        s_wp_active = false;
        s_shown_slot = -1;
        xSemaphoreGive(s_mtx);
    }
}

bool desk_wallpaper_auto_still_due(bool expected_active)
{
    if (!s_mtx || xSemaphoreTake(s_mtx, portMAX_DELAY) != pdTRUE) {
        return false;
    }
    int64_t now = esp_timer_get_time();
    bool ok = false;
    if (s_idle_s > 0u && s_wp_active == expected_active) {
        if (!expected_active) {
            ok = (now - s_last_push_us) >= (int64_t)s_idle_s * 1000000LL;
        } else if (s_rot_s > 0u) {
            ok = (now - s_last_wp_us) >= (int64_t)s_rot_s * 1000000LL;
        }
    }
    xSemaphoreGive(s_mtx);
    return ok;
}

int desk_wallpaper_show_slot_async(uint8_t slot, int *out_slot)
{
    return desk_frame_display_slot_async(slot, false, false, out_slot);
}

void desk_wallpaper_show_next_async(void)
{
    (void)desk_frame_display_slot_async(0xFFu, false, false, NULL);
}

void desk_wallpaper_tick(void)
{
    if (!desk_frame_is_idle()) return;

    int count = 0, store_cur = 0;
    store_meta_get(&count, &store_cur);
    if (count <= 0) return;

    uint32_t idle_s = 0, rot_s = 0;
    bool active = false;
    int shown_slot = -1;
    int64_t last_push = 0, last_wp = 0;

    if (s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        idle_s = s_idle_s;
        rot_s = s_rot_s;
        active = s_wp_active && (s_shown_slot >= 0) && (s_shown_slot < count);
        shown_slot = s_shown_slot;
        last_push = s_last_push_us;
        last_wp = s_last_wp_us;
        xSemaphoreGive(s_mtx);
    } else {
        return;
    }

    if (idle_s == 0u) return;

    int64_t now = esp_timer_get_time();
    int target = -1;

    if (!active) {
        if ((now - last_push) >= (int64_t)idle_s * 1000000LL) {
            target = (store_cur >= 0 && store_cur < count) ? store_cur : 0;
        }
    } else if (rot_s > 0u && count >= 2) {
        if ((now - last_wp) >= (int64_t)rot_s * 1000000LL) {
            target = (shown_slot + 1) % count;
        }
    }

    if (target >= 0) {
        int actual = -1;
        if (desk_frame_display_slot_async((uint8_t)target, true, active, &actual) == 0) {
            ESP_LOGI(TAG, "%s -> queued wallpaper slot %d",
                     active ? "wallpaper rotate" : "idle timeout", actual);
        }
    }
}

int desk_wallpaper_factory_reset(void)
{
    if (s_cfg_mtx) xSemaphoreTake(s_cfg_mtx, portMAX_DELAY);

    nvs_handle_t h;
    esp_err_t e = nvs_open(WP_NVS_NS, NVS_READWRITE, &h);
    if (e == ESP_OK) {
        e = nvs_erase_all(h);
        if (e == ESP_OK) e = nvs_commit(h);
        nvs_close(h);
    } else if (e == ESP_ERR_NVS_NOT_FOUND) {
        e = ESP_OK;
    }

    if (e == ESP_OK && s_mtx && xSemaphoreTake(s_mtx, portMAX_DELAY) == pdTRUE) {
        s_idle_s = DESK_WP_DEFAULT_IDLE_S;
        s_rot_s  = DESK_WP_DEFAULT_ROT_S;
        s_wp_active = false;
        s_shown_slot = -1;
        s_live_shown = false;
        s_live_tag = 0;
        xSemaphoreGive(s_mtx);
    }

    if (s_cfg_mtx) xSemaphoreGive(s_cfg_mtx);
    return (e == ESP_OK) ? 0 : -1;
}
