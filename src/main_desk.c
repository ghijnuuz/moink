/*
 * 墨印 · MoInk Desk（桌面直连精简版：USB + BLE 5.0 双通道，无 Wi-Fi）
 *
 * 设计定位：
 *   - 去除 Wi-Fi / SoftAP / 网页 / 天气 / 看板，Flash 占用大幅缩小、RAM 余量充裕；
 *   - 与原版 MoInk R1.4.4 共用同一 partitions.csv、NVS 配置与 api=2 帧格式，
 *     可与原版互刷并保留屏型（A0/A1）、整合板引脚（preset=2）和 8 槽本地图库；
 *   - 默认常开不自动关机（适配插 Mac USB 或放 MagSafe 磁吸无线充底座长期在线收图）：
 *       · 双击按键：切换下一张本地图库（如有存图）
 *       · 长按按键 3 秒：手动关机（拉低 GPIO2 切断 LDO）
 *       · 长按按键 20 秒：恢复出厂并安全软重启
 *       · 低电兜底：脱离 USB 主机且电池连续 60 秒低于 3450 mV 时自动关机防过放
 */
#include "ble_frame.h"
#include "desk_frame.h"
#include "desk_power.h"
#include "epd_drv.h"
#include "settings.h"
#include "store.h"
#include "usb_frame.h"
#include "version.h"

#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "nvs_flash.h"

static const char *TAG = "moink_desk";

#define BTN_SAMPLE_MS     20
#define BTN_DEBOUNCE_N    3
#define BTN_DOUBLE_MS     400
#define HOLD_OFF_S        3    /* 长按 3 秒主动关机 */
#define HOLD_RESET_S      20   /* 长按 20 秒恢复出厂 */
#define LOW_BAT_MV        3450 /* 锂电防过放阈值 */
#define LOW_BAT_HITS      6    /* 连续 6 次 × 10 秒 = 60 秒确认 */

static QueueHandle_t s_ui_q = NULL;

static void frame_task(void *arg)
{
    (void)arg;
    for (;;) {
        desk_frame_wait();
        int r = desk_frame_display_now();
        if (r != 0) {
            ESP_LOGE(TAG, "frame display failed (rc=%d)", r);
        }
    }
}

static void display_slot_task(void *arg)
{
    (void)arg;
    int ev = 0;
    for (;;) {
        if (xQueueReceive(s_ui_q, &ev, portMAX_DELAY) != pdTRUE) continue;
        int count = 0, cur = 0;
        store_meta_get(&count, &cur);
        if (count <= 0) continue;
        int next = (cur + 1) % count;
        if (desk_frame_display_slot(next) == 0) {
            store_meta_set(count, next);
        }
    }
}

static void button_task(void *arg)
{
    (void)arg;
    const gpio_num_t btn = (gpio_num_t)settings_pins()->v[PIN_IDX_WAKE];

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
                t_down = now;
                off_armed = false;
                second = (st == ST_WAIT_SECOND);
                st = ST_DOWN;
            } else if (st == ST_DOWN) {
                if (off_armed) {
                    /* 按住 3~20 秒之间松手：执行主动关机 */
                    desk_power_off();
                } else if (second) {
                    second = false;
                    st = ST_IDLE;
                    int ev = 1;
                    if (s_ui_q) xQueueSend(s_ui_q, &ev, 0);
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
                ble_frame_factory_reset();
                settings_factory_reset();
                vTaskDelay(pdMS_TO_TICKS(300));
                desk_power_restart();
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
        /* 每 2 秒巡检并回收超时失联的 BLE 半帧，避免帧缓冲被长期占用 */
        desk_frame_reap_stale_rx();

        if (++ticks < 5) continue;   /* 每 10 秒采一次电池电压 */
        ticks = 0;

        if (usb_frame_host_connected() || desk_power_usb_powered()) {
            hits = 0;
            continue;
        }
        if (desk_power_is_busy()) {
            /* 刷屏/清残影期间跳过采样但不清零已累计计数，避免高频推图永远凑不够次数 */
            continue;
        }
        int mv = desk_power_battery_mv();
        if (mv > 0 && mv < LOW_BAT_MV) {
            if (++hits >= LOW_BAT_HITS) {
                ESP_LOGE(TAG, "low battery %d mV (<%d mV), powering off to protect cell",
                         mv, LOW_BAT_MV);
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

    /* 4) 按键与图库（离线双击切图 + 3s 关机 + 20s 恢复出厂） */
    s_ui_q = xQueueCreate(4, sizeof(int));
    xTaskCreate(button_task, "button", 3072, NULL, 6, NULL);
    store_init();

    /* 5) 墨水屏驱动 + RAM 帧缓冲底座（零 Flash 磨损） */
    if (epd_init() != 0) {
        ESP_LOGE(TAG, "EPD init failed");
    }
    epd_set_panel((epd_panel_t)settings_get()->panel);
    epd_set_vrot(settings_get()->vrot != 0);
    desk_frame_init();

    xTaskCreate(frame_task, "frame", 4096, NULL, 5, NULL);
    xTaskCreate(display_slot_task, "slot_disp", 4096, NULL, 4, NULL);
    xTaskCreate(low_bat_guard_task, "bat_guard", 2560, NULL, 2, NULL);

    /* 6) 启动 USB + BLE 5.0 双通道 */
    usb_frame_start();
    ble_frame_start();

    /* 若经 OTA 槽启动，确认镜像有效取消回滚 */
    esp_ota_mark_app_valid_cancel_rollback();

    ESP_LOGI(TAG, "MoInk Desk %s ready (USB + BLE, heap %u)",
             MOINK_VERSION, (unsigned)esp_get_free_heap_size());
}
