/*
 * MoInk Desk 版固件主入口（USB Serial/JTAG + BLE 5.0 桌面双模，无 Wi-Fi / 无 SoftAP）
 *
 * 与原版 MoInk 共用底层硬件驱动与设置/图库分区（epd_drv / settings / store / partitions.csv）：
 *   - 上电定态 GPIO2 防老排线倒灌；整合板/新排线/默认档立即自锁（对齐 CONTRACT §7）；
 *   - 实时推图走 106 KB 片上 RAM 帧缓冲（零 Flash 磨损），离线壁纸复用原版 8 槽 store 分区；
 *   - 支持空闲超时自动切壁纸与定时轮换（默认关闭自动切图、开启后默认 30 分钟轮换）；
 *   - USB Serial/JTAG 与 BLE 5.0（LE SC 加密 + 单机绑定锁，支持模式 A 免码 / 模式 B 6 位 PIN）并行在线；
 *   - 按键：双击切换本地图库壁纸；长按 3 秒安全关机；长按 20 秒恢复出厂设置；
 *   - 脱离 USB 供电时保留 3.45 V 低电自动关机保护。
 */

#include "ble_frame.h"
#include "board_variant.h"
#include "desk_frame.h"
#include "desk_power.h"
#include "desk_wallpaper.h"
#include "epd_drv.h"
#include "settings.h"
#include "status_led.h"
#include "store.h"
#include "usb_frame.h"
#include "version.h"

#include "driver/gpio.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs.h"
#include "nvs_flash.h"

static const char *TAG = "moink_desk";

#define BTN_SAMPLE_MS   20
#define BTN_DEBOUNCE_N  2       /* 40 ms 消抖 */
#define BTN_DOUBLE_MS   450     /* 双击窗口 */
#define HOLD_OFF_S      3       /* 长按 3 秒松手关机 */
#define HOLD_RESET_S    20      /* 长按 20 秒恢复出厂 */
#define LOW_BAT_MV      3450
#define LOW_BAT_HITS    3       /* 连续 3 次采样 < 3.45 V 自动关机 */

static void frame_task(void *arg)
{
    (void)arg;
    for (;;) {
        desk_frame_wait();
        int r = desk_frame_process_pending();
        if (r != 0) {
            ESP_LOGE(TAG, "frame task failed (rc=%d)", r);
        }
    }
}

/* 不修改原版 settings.c，在 Desk 层确认 "moink" 命名空间已擦除提交，
   并沿用 R1.5.2 (#24) 保留硬件描述项 panel / vrot，避免 A1 屏复位被打回 A0。 */
static int desk_factory_reset_moink_nvs(void)
{
    const uint8_t keep_panel = settings_get()->panel;
    const uint8_t keep_vrot  = settings_get()->vrot;
    settings_factory_reset();

    nvs_handle_t h;
    esp_err_t e = nvs_open("moink", NVS_READWRITE, &h);
    if (e == ESP_OK) {
        e = nvs_erase_all(h);
        if (e == ESP_OK) e = nvs_set_u8(h, "panel", keep_panel);
        if (e == ESP_OK) e = nvs_set_u8(h, "vrot", keep_vrot);
        if (e == ESP_OK) e = nvs_commit(h);
        nvs_close(h);
    } else if (e == ESP_ERR_NVS_NOT_FOUND) {
        e = ESP_OK;
    }
    if (e != ESP_OK) {
        ESP_LOGE(TAG, "factory reset: moink NVS erase/commit failed (%d)", (int)e);
        return -1;
    }
    return 0;
}

static void button_task(void *arg)
{
    (void)arg;
    const gpio_num_t btn = (gpio_num_t)settings_pins()->v[PIN_IDX_WAKE];
    if ((int)btn < 0) {
        vTaskDelete(NULL);
        return;
    }

    gpio_config_t io = {
        .pin_bit_mask = 1ULL << btn,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&io);

    enum { ST_IDLE = 0, ST_DOWN, ST_WAIT_SECOND };
    int st = ST_IDLE;
    int raw_prev = gpio_get_level(btn);
    int stable = raw_prev;
    int agree = 0;
    bool second = false;
    bool off_armed = false;
    TickType_t t_down = 0, t_release = 0;

    /* 启动瞬间若按键本来就按住（开机那一按），先忽略直到松手，避免误触发关机 */
    bool boot_held = (stable == 0);

    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(BTN_SAMPLE_MS));
        status_led_key_tick();
        status_led_tick();
        TickType_t now = xTaskGetTickCount();
        int raw = gpio_get_level(btn);

        if (raw != raw_prev) {
            raw_prev = raw;
            agree = 0;
        } else if (++agree >= BTN_DEBOUNCE_N && stable != raw) {
            stable = raw;
            agree = 0;
            if (boot_held) {
                if (stable != 0) boot_held = false;
                continue;
            }
            if (stable == 0) {
                status_led_key_flash();
                t_down = now;
                off_armed = false;
                second = (st == ST_WAIT_SECOND);
                st = ST_DOWN;
            } else if (st == ST_DOWN) {
                if (off_armed) {
                    /* 按住 3~20 秒之间松手：等待在途 Flash/NVS 落盘后关机；超时放弃防损数据 */
                    off_armed = false;
                    st = ST_IDLE;
                    if (desk_frame_begin_quiesce(5000, false)) {
                        desk_power_off();
                    } else {
                        ESP_LOGW(TAG, "manual power off aborted: busy or quiesce timeout");
                    }
                } else if (second) {
                    second = false;
                    st = ST_IDLE;
                    desk_wallpaper_show_next_async();
                } else {
                    st = ST_WAIT_SECOND;
                    t_release = now;
                }
            }
        }

        if (st == ST_DOWN) {
            TickType_t held = now - t_down;
            if (!off_armed && held >= pdMS_TO_TICKS(HOLD_OFF_S * 1000)) {
                off_armed = true;
                ESP_LOGW(TAG, "btn held %ds: release to power off, or keep to %ds for factory reset",
                         HOLD_OFF_S, HOLD_RESET_S);
            }
            if (held >= pdMS_TO_TICKS(HOLD_RESET_S * 1000)) {
                ESP_LOGW(TAG, "long press %ds: factory reset + restart", HOLD_RESET_S);
                off_armed = false;
                st = ST_IDLE;
                boot_held = true;

                /* 停机静止后按 store -> desk_wp -> moink -> BLE(最后) 顺序擦除；
                   任一前置失败即中止并保留原有 BLE 绑定允许重试。 */
                if (!desk_frame_begin_quiesce(5000, true)) {
                    ESP_LOGE(TAG, "factory reset aborted: quiesce busy or timed out");
                } else {
                    desk_power_busy_begin();
                    bool ok = true;
                    if (desk_frame_factory_reset_store() != 0) {
                        ESP_LOGE(TAG, "factory reset aborted: store erase failed");
                        ok = false;
                    } else if (desk_wallpaper_factory_reset() != 0) {
                        ESP_LOGE(TAG, "factory reset aborted: desk_wp reset failed");
                        ok = false;
                    } else if (desk_factory_reset_moink_nvs() != 0) {
                        ESP_LOGE(TAG, "factory reset aborted: moink settings erase failed");
                        ok = false;
                    } else if (ble_frame_factory_reset() != 0) {
                        ESP_LOGE(TAG, "factory reset aborted: BLE pin/bond reset failed");
                        ok = false;
                    }
                    desk_power_busy_end();

                    if (!ok) {
                        desk_frame_end_quiesce();
                    } else {
                        vTaskDelay(pdMS_TO_TICKS(300));
                        desk_power_restart();
                    }
                }
            }
        } else if (st == ST_WAIT_SECOND) {
            if ((now - t_release) >= pdMS_TO_TICKS(BTN_DOUBLE_MS)) {
                st = ST_IDLE;
            }
        }
    }
}

static void low_bat_guard_task(void *arg)
{
    (void)arg;
    int hits = 0;
    int ticks = 0;
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(2000));
        /* 每 2 秒巡检：回收超时 BLE 半帧 + 检查空闲切壁纸与定时轮换 */
        desk_frame_reap_stale_rx();
        desk_wallpaper_tick();

        if (++ticks < 5) continue;   /* 每 10 秒采一次电池电压 */
        ticks = 0;

        if (usb_frame_host_connected() || desk_power_usb_powered()) {
            hits = 0;
            continue;
        }
        if (desk_power_is_busy()) {
            /* 刷屏/清残影/复位期间跳过采样但不清零已累计计数，避免高频推图永远凑不够次数 */
            continue;
        }
        int mv = desk_power_battery_mv();
        if (mv > 0 && mv < LOW_BAT_MV) {
            if (++hits >= LOW_BAT_HITS) {
                ESP_LOGE(TAG, "low battery %d mV (<%d mV), quiescing flash & powering off",
                         mv, LOW_BAT_MV);
                desk_frame_lowbat_quiesce(5000);
                desk_power_off();
            }
        } else {
            hits = 0;
        }
    }
}

void app_main(void)
{
    /* 1) 上电立刻定态 GPIO2：冷启动先拉低防老排线倒灌；软重启/深睡唤醒保留 hold */
    desk_power_boot_gpio_init();

    /* 2) NVS + 设置（与原版 MoInk 共享同一 NVS 命名空间） */
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ESP_ERROR_CHECK(nvs_flash_init());
    }
    settings_init();

    /* 3) 按硬件档位自锁：整合板/默认/新排线立刻拉高 GPIO2；老排线走按键判据 + ADC 防倒灌 */
    desk_power_lock_boot();
    desk_power_init();

    /* 4) 墨水屏驱动 + RAM 帧缓冲底座（零 Flash 磨损） */
    if (epd_init() != 0) {
        ESP_LOGE(TAG, "EPD init failed");
    }
    epd_set_panel((epd_panel_t)settings_get()->panel);
    epd_set_vrot(settings_get()->vrot != 0);
    desk_frame_init();

    /* 5) 图库 + 空闲壁纸引擎 + 按键与巡检任务（在 epd/frame 就绪后再启动） */
    store_init();
    desk_wallpaper_init();
    xTaskCreate(button_task, "button", 4096, NULL, 6, NULL);
    xTaskCreate(frame_task, "frame", 5120, NULL, 5, NULL);
    xTaskCreate(low_bat_guard_task, "bat_guard", 3584, NULL, 2, NULL);

    /* 6) 启动 USB + BLE 5.0 双通道 */
    usb_frame_start();
    ble_frame_start();

    ESP_LOGE(TAG, "[hw] %s", MOINK_HW_MARKER);   /* 将硬件变体标记压入镜像，便于同变体 OTA 校验 */
    ESP_LOGI(TAG, "MoInk Desk %s ready (hw=%s, panel=%s, vrot=%u, ble_pin=%s, bonded=%d)",
             MOINK_VERSION,
             MOINK_HW_ID,
             epd_panel_name((epd_panel_t)settings_get()->panel),
             (unsigned)settings_get()->vrot,
             ble_frame_pin_enabled() ? "ON" : "OFF",
             ble_frame_bonded_count());
}
