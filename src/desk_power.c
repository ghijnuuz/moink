#include "desk_power.h"
#include "board_variant.h"
#include "epd_drv.h"
#include "settings.h"
#include "status_led.h"
#include "usb_frame.h"

#include "driver/gpio.h"
#include "esp_adc/adc_oneshot.h"
#include "esp_attr.h"
#include "esp_log.h"
#include "esp_rom_sys.h"
#include "esp_sleep.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/portmacro.h"
#include "freertos/task.h"

#include <stdio.h>

static const char *TAG = "desk_pwr";

/* 与原版一致的分压比（×2.0，兼容 100k:100k 与 1M:1M） */
#define BAT_DIV_NUM       200
#define BAT_DIV_DEN       100
#define BAT_ADC_MAX       4095
#define BAT_FULLSCALE_MV  3100
#define BAT_MV_MIN        2400
#define BAT_MV_MAX        4600
#define BAT_SAMPLES       12
#define BAT_SPREAD_MAX    500

static adc_oneshot_unit_handle_t s_adc = NULL;
static adc_channel_t s_adc_ch = ADC_CHANNEL_0;
static uint8_t s_wake_pin = MOINK_PIN_WAKE;
static volatile int s_busy = 0;
static portMUX_TYPE s_busy_mux = portMUX_INITIALIZER_UNLOCKED;

#if MOINK_HAS_SELF_LOCK

/* 供电来源判定与倒灌保护（与 src/power.c / CONTRACT.md §7.2-§7.3 对齐） */
#define LOCK_MAGIC         0x4D4F494EUL   /* "MOIN" */

RTC_DATA_ATTR static uint32_t s_lock_magic;
RTC_DATA_ATTR static uint8_t  s_lock_want; /* 1 = 电池自锁，0 = USB 不自锁 */
static bool s_usb_pwr = false;

static void power_key_latch(const char *why, int pin)
{
    s_lock_want = 1;
    s_usb_pwr = false;
    gpio_hold_dis((gpio_num_t)MOINK_PIN_SELF_LOCK);
    gpio_set_direction((gpio_num_t)MOINK_PIN_SELF_LOCK, GPIO_MODE_OUTPUT);
    gpio_set_level((gpio_num_t)MOINK_PIN_SELF_LOCK, 1);
    if (pin >= 0) {
        ESP_LOGE(TAG, "[pwr] self-lock ON (%s, G%d low)", why, pin);
    } else {
        ESP_LOGI(TAG, "[pwr] self-lock ON (%s)", why);
    }
}

#if MOINK_FPC_OLD
#define USB_MV_THRESHOLD   4500
#define USB_POLL_US        200000
#define USB_HITS_NEED      3
#define KEY_WATCH_US       20000
#define KEY_WATCH_USB_US   10000000LL
#define KEY_WATCH_SETUP_US 30000000LL

static uint8_t s_usb_hits = 0;
static esp_timer_handle_t s_usb_timer = NULL;

static uint8_t s_key_cand[4];
static int s_key_nc = 0;
static esp_timer_handle_t s_key_timer = NULL;
static int64_t s_key_deadline = 0;

static void power_lock_release(void)
{
    if (s_lock_want == 0) return;
    gpio_hold_dis((gpio_num_t)MOINK_PIN_SELF_LOCK);
    gpio_set_direction((gpio_num_t)MOINK_PIN_SELF_LOCK, GPIO_MODE_OUTPUT);
    gpio_set_level((gpio_num_t)MOINK_PIN_SELF_LOCK, 0);
    s_lock_want = 0;
    s_usb_pwr = true;
}

static void key_watch_cb(void *arg)
{
    (void)arg;
    if (s_key_timer == NULL) return;
    if (s_lock_want) {
        esp_timer_stop(s_key_timer);
        return;
    }
    for (int i = 0; i < s_key_nc; i++) {
        if (gpio_get_level((gpio_num_t)s_key_cand[i]) == 0) {
            power_key_latch("late key", s_key_cand[i]);
            esp_timer_stop(s_key_timer);
            return;
        }
    }
    if (esp_timer_get_time() > s_key_deadline) {
        ESP_LOGE(TAG, "[pwr] key watch expired -> stay usb-powered");
        esp_timer_stop(s_key_timer);
    }
}

static int desk_power_vsys_mv(void)
{
    if (s_adc == NULL) return -1;
    int raw = 0;
    if (adc_oneshot_read(s_adc, s_adc_ch, &raw) != ESP_OK) return -1;
    return raw * BAT_FULLSCALE_MV / BAT_ADC_MAX * BAT_DIV_NUM / BAT_DIV_DEN;
}

static void usb_poll_cb(void *arg)
{
    (void)arg;
    if (s_lock_want == 0) {
        s_usb_hits = 0;
        return;
    }
    int mv = desk_power_vsys_mv();
    if (mv < 0) return;
    if (mv > USB_MV_THRESHOLD) {
        if (++s_usb_hits >= USB_HITS_NEED) {
            s_usb_hits = 0;
            power_lock_release();
            ESP_LOGE(TAG, "[pwr] old-line USB %d mV detected -> release self-lock", mv);
        }
    } else {
        s_usb_hits = 0;
    }
}
#endif /* MOINK_FPC_OLD */

void desk_power_boot_gpio_init(void)
{
    /* 若从 desk_power_restart() 深睡或软复位醒来，保留当前 hold 电平，待 lock_boot 接管 */
    if (s_lock_magic == LOCK_MAGIC) return;

    gpio_config_t c = {
        .pin_bit_mask = 1ULL << MOINK_PIN_SELF_LOCK,
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&c);
    gpio_set_level((gpio_num_t)MOINK_PIN_SELF_LOCK, 0);
}

bool desk_power_lock_boot(void)
{
    esp_reset_reason_t rr = esp_reset_reason();
    bool fresh = (s_lock_magic != LOCK_MAGIC);
    s_lock_magic = LOCK_MAGIC;

    if (!fresh && rr == ESP_RST_DEEPSLEEP) {
        s_usb_pwr = (s_lock_want == 0);
        /* 顺序关键：先设方向写电平，再解除 hold，避免掉零毛刺 */
        gpio_set_direction((gpio_num_t)MOINK_PIN_SELF_LOCK, GPIO_MODE_OUTPUT);
        gpio_set_level((gpio_num_t)MOINK_PIN_SELF_LOCK, s_lock_want ? 1 : 0);
        gpio_hold_dis((gpio_num_t)MOINK_PIN_SELF_LOCK);
        gpio_deep_sleep_hold_dis();
        return s_lock_want != 0;
    }
    if (!fresh) {
        s_usb_pwr = (s_lock_want == 0);
        gpio_set_direction((gpio_num_t)MOINK_PIN_SELF_LOCK, GPIO_MODE_OUTPUT);
        gpio_set_level((gpio_num_t)MOINK_PIN_SELF_LOCK, s_lock_want ? 1 : 0);
        gpio_hold_dis((gpio_num_t)MOINK_PIN_SELF_LOCK);
        return s_lock_want != 0;
    }

#if !MOINK_FPC_OLD
    /* 非老排线的有自锁硬件（老整合板 / FPC 新排线 / FPC 12月改版）无倒灌路径，直接自锁 */
    power_key_latch("hw immune", -1);
    return true;
#else
    static const uint8_t EXTRA_KEY[] = { 5, 1 };
    int nc = 0;
    s_key_cand[nc++] = settings_pins()->v[PIN_IDX_WAKE];
    for (size_t i = 0; i < sizeof(EXTRA_KEY); i++) {
        if (EXTRA_KEY[i] == MOINK_PIN_SELF_LOCK) continue;
        bool dup = false;
        for (int k = 0; k < nc; k++) {
            if (s_key_cand[k] == EXTRA_KEY[i]) dup = true;
        }
        if (!dup && nc < (int)sizeof(s_key_cand)) {
            s_key_cand[nc++] = EXTRA_KEY[i];
        }
    }
    s_key_nc = nc;

    for (int i = 0; i < nc; i++) {
        gpio_config_t btn = {
            .pin_bit_mask = 1ULL << s_key_cand[i],
            .mode = GPIO_MODE_INPUT,
            .pull_up_en = GPIO_PULLUP_ENABLE,
            .pull_down_en = GPIO_PULLDOWN_DISABLE,
            .intr_type = GPIO_INTR_DISABLE,
        };
        gpio_config(&btn);
    }
    esp_rom_delay_us(2000);

    bool pressed = false;
    for (int t = 0; t < 100 && !pressed; t++) {
        for (int i = 0; i < nc; i++) {
            if (gpio_get_level((gpio_num_t)s_key_cand[i]) == 0) {
                pressed = true;
                break;
            }
        }
        if (!pressed) esp_rom_delay_us(1000);
    }

    s_lock_want = pressed ? 1 : 0;
    s_usb_pwr = !pressed;
    gpio_set_level((gpio_num_t)MOINK_PIN_SELF_LOCK, pressed ? 1 : 0);
    ESP_LOGE(TAG, "[pwr] old-line cold boot: pressed=%d lock=%u", (int)pressed, (unsigned)s_lock_want);

    if (!pressed) {
        const esp_timer_create_args_t ta = {
            .callback = &key_watch_cb,
            .arg = NULL,
            .dispatch_method = ESP_TIMER_TASK,
            .name = "key_watch",
        };
        if (s_key_timer == NULL && esp_timer_create(&ta, &s_key_timer) != ESP_OK) {
            s_key_timer = NULL;
        }
        if (s_key_timer != NULL) {
            s_key_deadline = esp_timer_get_time() +
                             (settings_get()->setup_done ? KEY_WATCH_USB_US : KEY_WATCH_SETUP_US);
            esp_timer_stop(s_key_timer);
            esp_timer_start_periodic(s_key_timer, KEY_WATCH_US);
        }
    }
    return pressed;
#endif /* MOINK_FPC_OLD */
}

void desk_power_usb_monitor_start(void)
{
#if MOINK_FPC_OLD
    if (s_usb_timer != NULL) return;

    const esp_timer_create_args_t a = {
        .callback = usb_poll_cb,
        .name = "desk_usb_poll",
    };
    if (esp_timer_create(&a, &s_usb_timer) != ESP_OK) {
        s_usb_timer = NULL;
        return;
    }
    esp_timer_start_periodic(s_usb_timer, USB_POLL_US);
    ESP_LOGW(TAG, "[pwr] old-line 200ms USB reverse-current monitor enabled");
#endif
}

bool desk_power_usb_powered(void)
{
    return s_usb_pwr;
}

#else /* !MOINK_HAS_SELF_LOCK —— 飞线版 / 新整合板 */

void desk_power_boot_gpio_init(void)
{
#if MOINK_HAS_SYSTEM_LED
    status_led_init();
#endif
}

bool desk_power_lock_boot(void)
{
    return false;
}

void desk_power_usb_monitor_start(void) {}

bool desk_power_usb_powered(void)
{
    return false;
}

#endif /* MOINK_HAS_SELF_LOCK */

void desk_power_init(void)
{
    const pin_cfg_t *p = settings_pins();
    s_wake_pin = p->v[PIN_IDX_WAKE];
    s_adc_ch = (adc_channel_t)p->v[PIN_IDX_ADC];

    gpio_config_t btn = {
        .pin_bit_mask = 1ULL << s_wake_pin,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&btn));

    if (s_adc == NULL) {
        adc_oneshot_unit_init_cfg_t u = {
            .unit_id = ADC_UNIT_1,
            .ulp_mode = ADC_ULP_MODE_DISABLE,
        };
        ESP_ERROR_CHECK(adc_oneshot_new_unit(&u, &s_adc));
        adc_oneshot_chan_cfg_t c = {
            .atten = ADC_ATTEN_DB_12,
            .bitwidth = ADC_BITWIDTH_12,
        };
        ESP_ERROR_CHECK(adc_oneshot_config_channel(s_adc, s_adc_ch, &c));
    }

    status_led_init();
    desk_power_usb_monitor_start();
#if MOINK_HAS_SELF_LOCK
    ESP_LOGI(TAG, "desk power ready (hw=%s lock=GPIO%d state=%u wake=GPIO%u adc=GPIO%u)",
             MOINK_HW_ID, MOINK_PIN_SELF_LOCK, (unsigned)s_lock_want,
             (unsigned)s_wake_pin, (unsigned)p->v[PIN_IDX_ADC]);
#else
    ESP_LOGI(TAG, "desk power ready (hw=%s no-lock wake=GPIO%u adc=GPIO%u)",
             MOINK_HW_ID, (unsigned)s_wake_pin, (unsigned)p->v[PIN_IDX_ADC]);
#endif
}

int desk_power_battery_mv(void)
{
    if (s_adc == NULL) return -1;
    int v[BAT_SAMPLES];
    int n = 0;
    for (int i = 0; i < BAT_SAMPLES; i++) {
        int raw = 0;
        if (adc_oneshot_read(s_adc, s_adc_ch, &raw) != ESP_OK) continue;
        v[n++] = raw * BAT_FULLSCALE_MV / BAT_ADC_MAX * BAT_DIV_NUM / BAT_DIV_DEN;
    }
    if (n < 3) return -1;

    for (int i = 1; i < n; i++) {
        int t = v[i], j = i - 1;
        while (j >= 0 && v[j] > t) { v[j + 1] = v[j]; j--; }
        v[j + 1] = t;
    }
    int med = v[n / 2];
    int spread = v[n - 1] - v[0];
    if (med < BAT_MV_MIN || med > BAT_MV_MAX) return -1;
    if (spread > BAT_SPREAD_MAX) return -1;
    return med;
}

void desk_power_busy_begin(void)
{
    portENTER_CRITICAL(&s_busy_mux);
    s_busy++;
    portEXIT_CRITICAL(&s_busy_mux);
}

void desk_power_busy_end(void)
{
    portENTER_CRITICAL(&s_busy_mux);
    if (s_busy > 0) s_busy--;
    portEXIT_CRITICAL(&s_busy_mux);
}

bool desk_power_is_busy(void)
{
    portENTER_CRITICAL(&s_busy_mux);
    bool b = (s_busy > 0);
    portEXIT_CRITICAL(&s_busy_mux);
    return b;
}

void desk_power_restart(void)
{
#if MOINK_HAS_SELF_LOCK
#if MOINK_FPC_OLD
    /* 老排线连着 USB 主机时，重启前释放自锁避免深睡 100ms 倒灌 */
    if (usb_frame_host_connected()) {
        s_lock_want = 0;
        s_usb_pwr = true;
    }
#endif
    ESP_LOGW(TAG, "desk soft restart via deep sleep (hw=%s GPIO%d held=%u)",
             MOINK_HW_ID, MOINK_PIN_SELF_LOCK, (unsigned)s_lock_want);
    esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_ALL);

    gpio_hold_dis((gpio_num_t)MOINK_PIN_SELF_LOCK);
    gpio_set_direction((gpio_num_t)MOINK_PIN_SELF_LOCK, GPIO_MODE_OUTPUT);
    gpio_set_level((gpio_num_t)MOINK_PIN_SELF_LOCK, s_lock_want ? 1 : 0);
    gpio_hold_en((gpio_num_t)MOINK_PIN_SELF_LOCK);
    gpio_deep_sleep_hold_en();

    esp_sleep_enable_timer_wakeup(100ULL * 1000);
    vTaskDelay(pdMS_TO_TICKS(60));
    esp_deep_sleep_start();
#else
    ESP_LOGW(TAG, "desk restart via esp_restart (hw=%s, no self-lock)", MOINK_HW_ID);
    status_led_off();
    vTaskDelay(pdMS_TO_TICKS(60));
    esp_restart();
#endif
}

void desk_power_off(void)
{
    epd_panel_deep_sleep();
#if MOINK_HAS_SELF_LOCK
    ESP_LOGW(TAG, "desk power off: release GPIO%d (hw=%s)", MOINK_PIN_SELF_LOCK, MOINK_HW_ID);

    gpio_hold_dis((gpio_num_t)MOINK_PIN_SELF_LOCK);
    gpio_set_direction((gpio_num_t)MOINK_PIN_SELF_LOCK, GPIO_MODE_OUTPUT);
    gpio_set_level((gpio_num_t)MOINK_PIN_SELF_LOCK, 0);
    s_lock_want = 0;
    s_usb_pwr = true;

    /* 有自锁电路的硬件约 100 ms 内即断电；插 USB 时退回深睡（按键唤醒，自锁脚锁低）。 */
    vTaskDelay(pdMS_TO_TICKS(1000));
    gpio_pullup_en((gpio_num_t)s_wake_pin);
    gpio_pulldown_dis((gpio_num_t)s_wake_pin);
    gpio_set_direction((gpio_num_t)s_wake_pin, GPIO_MODE_INPUT);
    esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_ALL);
    esp_sleep_enable_gpio_wakeup_on_hp_periph_powerdown(
        1ULL << s_wake_pin, ESP_GPIO_WAKEUP_GPIO_LOW);
    gpio_hold_en((gpio_num_t)MOINK_PIN_SELF_LOCK);
    gpio_deep_sleep_hold_en();
    vTaskDelay(pdMS_TO_TICKS(100));
    esp_deep_sleep_start();
#else
    ESP_LOGW(TAG, "desk power off on no-lock hw=%s -> deep sleep (wake=GPIO%u)",
             MOINK_HW_ID, (unsigned)s_wake_pin);
    status_led_off();
    gpio_pullup_en((gpio_num_t)s_wake_pin);
    gpio_pulldown_dis((gpio_num_t)s_wake_pin);
    gpio_set_direction((gpio_num_t)s_wake_pin, GPIO_MODE_INPUT);
    esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_ALL);
    esp_sleep_enable_gpio_wakeup_on_hp_periph_powerdown(
        1ULL << s_wake_pin, ESP_GPIO_WAKEUP_GPIO_LOW);
    vTaskDelay(pdMS_TO_TICKS(100));
    esp_deep_sleep_start();
#endif
}
