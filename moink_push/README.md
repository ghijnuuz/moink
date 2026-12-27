# MoInk Mac USB + BLE 绘图与定时推图工具 (`moink_push`)

面向 **MoInk 3.98 寸四色墨水屏（768×552，黑/白/黄/红）+ ESP32-C3 整合板（含 V1.0 整合板）** 的 macOS 原生推图套件，配套仓库内的精简桌面固件 **`env:moink_desk`**（USB + BLE 5.0 双通道，无 Wi-Fi）。

### 两套固件环境对比

| 环境 | 定位 | 通信方式 | 刷机包 |
|---|---|---|---|
| **`env:moink_desk`**（桌面推图推荐） | 精简桌面直连版：去掉 Wi-Fi/网页/看板，**106 KB 片上 RAM 帧缓冲（零 Flash 擦写磨损）**，常开不自动关机（长按 3 秒主动关机，低电 <3.45 V 自动保护），保留按键双击图库与老排线防倒灌保护 | **USB + BLE 5.0 双通道** | `moink_desk_merged.bin`（运行 `tools/package_desk_bins.py --build` 生成） |
| **`env:moink`**（原版原样保留，PlatformIO 默认环境） | 原版 MoInk R1.4.4：手机热点网页传图 / 8 槽图库 / 看板 / 天气 / Wi-Fi OTA | Wi-Fi SoftAP / STA | `flash_kit/moink_R1.4.4_merged.bin` |

两套固件共用同一份 4 MB `partitions.csv`、NVS 设置（屏型 A0/A1、整合板引脚 `preset=2`、翻转 `vrot`）和 8 槽 `store` 图库，可用 `flash_moink.py --mode 2` 无损互刷。

### 默认传输模式：`--via auto`

- **USB 优先，无 USB 时自动回退 BLE**：
  1. 先毫秒级检查本地是否有 ESP32-C3 USB 串口（`VID 0x303A`），插线时直走 USB（<1 秒传帧，零蓝牙开销）；
  2. 未插 USB 时自动扫描并连接 `MoInk-XXXX` BLE 5.0 服务（~3 秒传帧，配合 MagSafe 磁吸无线充底座实现零线材桌面显示）；
- 可用 `--via usb` / `--via ble`（或环境变量 `MOINK_VIA`）、`--port`、`--ble-name`、`--ble-addr` 显式指定通道。

---

## 1. 本地预览（硬件未到即可运行，在仓库根目录执行）

```bash
# 生成竖屏 552×768 预览图（纯四色 + 墨水屏质感模拟）
.venv/bin/python -m moink_push preview --out-dir preview_out --save-bin

# 生成横屏 768×552 预览图
.venv/bin/python -m moink_push preview --landscape --out-dir preview_out

# 运行自定义应用卡片示例
.venv/bin/python -m moink_push.custom_example --preview preview_out/custom.png
```

---

## 2. 硬件到货后的刷机与首次初始化（V1.0 整合板必读）

> **V1.0 整合板电源特性**：原理图中 3.3 V LDO（`RT9080-33GJ5`）的 `EN` 脚仅受按键 `SW1` 和 `GPIO2 (LOCK)` 控制、未接 `VBUS_5V`。彻底断电后插 USB 或放无线充上，需**按一下机身按键开机**（`moink_desk` 上电立刻拉高 `GPIO2` 自锁常开，无需保活信号；想手动关闭可**长按按键 3 秒**松手关机）。USB 线刷期间请**按住按键不放**直到写完。

### 步骤 A：编译打包并刷入 `moink_desk` 固件（USB + BLE 双通道）

> `moink_desk_*.bin` 已被 `.gitignore` 忽略；如需重新生成，请使用独立脚本 `tools/package_desk_bins.py`（**不要**用原版 `tools/package_bins.py`，后者仅打包原版 `env:moink`）。

1. 如本地尚无 `moink_desk_merged.bin`，先一键编译打包：

```bash
.venv/bin/python tools/package_desk_bins.py --build
```

2. 用 Type-C 数据线连接 Mac 与硬件，**按住机身按键不放**，在仓库根目录执行：

```bash
# 确认识别到 ESP32-C3 (VID 0x303A)
.venv/bin/python tools/flash_moink.py --list

# 刷入 moink_desk 整包（方式 1 = 首次清 NVS；方式 2 = 保留已有设置/图库）
.venv/bin/python tools/flash_moink.py --bin moink_desk_merged.bin
```

> 如需切回原版 MoInk 网页版，只需用同一命令刷回 `flash_kit/moink_R1.4.4_merged.bin`（选方式 2 可保留设置与图库）。

### 步骤 B：一键配置整合板引脚 + A1 屏（USB 或 BLE 均可）

按一下按键开机后执行：

```bash
# 同时扫描 USB 串口与附近 BLE 设备
.venv/bin/python -m moink_push scan

# 查询状态（默认 auto：USB 优先，无 USB 走 BLE）
.venv/bin/python -m moink_push status

# 写入整合板引脚 (preset=2) + A1 屏并安全软重启
.venv/bin/python -m moink_push setup --preset board --panel A1 --reboot
```

### 步骤 C：蓝牙安全模式（默认模式 A，支持切模式 B）

`moink_desk` 强制开启 **BLE 5.0 LE Secure Connections（ECDH P-256 + AES-128-CCM）加密 + 应用层单机绑定锁定**：

> 技术说明：由于 ESP-IDF 6.1.1 / GCC 15 在 `CONFIG_BT_NIMBLE_MAX_BONDS=1` 时会触发 `ble_store_nvs.c` 数组越界编译告警，`sdkconfig.moink_desk` 底层槽位设为 `2`，但在 `src/ble_frame.c` 中通过 `sm_bonding = (bonded == 0) ? 1 : 0` + `ble_peer_authorized()` + 禁止 `REPEAT_PAIRING` 严格锁死为仅允许 1 台主机绑定。

- **默认模式 A（Just Works 免输码 + 绑定锁定）**：首次连接自动加密绑定，绑满 1 台 Mac 后拒绝陌生设备连入或抢绑；之后每次静默 AES-128 加密重连。
- **切换到模式 B（6 位数字 PIN + MITM 防中间人）**：

```bash
# 切到模式 B：设置自定义 6 位配对码（会自动清除旧绑定，下次连接时 macOS 弹窗输一次即可）
.venv/bin/python -m moink_push setup --ble-pin 482916

# 切回默认模式 A（免码加密配对）
.venv/bin/python -m moink_push setup --ble-pin off

# 换绑新 Mac（仅清除设备端绑定，不改变当前 A/B 模式）
.venv/bin/python -m moink_push setup --ble-unpair
```

> 切换模式或清除绑定后，如果当前 Mac 曾经配对过，请先在 **macOS 系统设置 → 蓝牙** 里对 `MoInk-XXXX` 点击「忽略此设备」，再重新连接配对。长按机身按键 20 秒恢复出厂也会一并清除 BLE 绑定与 PIN。

若画面上下颠倒，执行一次即可（立即生效，无需重启）：

```bash
.venv/bin/python -m moink_push setup --vrot 1
```

---

## 3. 日常推图与定时后台运行

```bash
# 立即推一帧（默认 auto：插线走 USB，放无线充走 BLE）
.venv/bin/python -m moink_push push --wait

# 强制走蓝牙或 USB
.venv/bin/python -m moink_push push --via ble --wait
.venv/bin/python -m moink_push push --via usb --wait

# 推送任意本地图片（支持 PNG/JPG/WebP，默认 Atkinson 四色抖动）
.venv/bin/python -m moink_push image /path/to/photo.jpg --dither atkinson --wait

# 前台每 2 分钟自动刷新（无变化自动跳过）
.venv/bin/python -m moink_push watch --interval 120

# 安装 macOS launchd 后台定时任务（默认 auto，每 2 分钟静默刷新）
.venv/bin/python -m moink_push install-agent --interval 120

# 卸载后台定时任务
.venv/bin/python -m moink_push uninstall-agent

# 清残影（2 轮）
.venv/bin/python -m moink_push clear --cycles 2 --wait
```

> **macOS 蓝牙权限提示**：如果后台 `launchd` 任务需要使用 BLE，首次安装前先在前台运行一次 `.venv/bin/python -m moink_push scan`，在系统弹窗中允许终端 / Python 访问蓝牙。

---

## 4. 接入自定义 Mac 应用 / 脚本信息

### 方式 1：`--custom-json` 或 `--custom-cmd`（零改代码）

让任意脚本输出以下 JSON 即可自动替换底部区域为四色卡片与提醒行：

```json
{
  "subtitle": "工作台 · 专注中",
  "widgets": [
    {"title": "飞书未读", "value": "3 条", "sub": "产品群 · 刚刚", "accent": "red"},
    {"title": "下一日程", "value": "14:30 周会", "sub": "25 分钟后", "accent": "yellow"},
    {"title": "CI 状态", "value": "PASS", "sub": "main", "accent": "black"},
    {"title": "番茄钟", "value": "18:40", "sub": "编码中", "accent": "black"}
  ],
  "notes": [
    "待办：下午 5 点前发版本说明"
  ]
}
```

```bash
.venv/bin/python -m moink_push install-agent --interval 120 --custom-cmd "/path/to/my_info.sh"
```

### 方式 2：Python Hook

参考 [custom_example.py](custom_example.py)，或直接用 Pillow 渲染 `552×768` 四色 `PIL.Image` 后调用 `moink_push.daemon.push_image_once(img)`。

---

## 5. USB / BLE 共享协议摘要（`MOUS`）

- **USB（`src/usb_frame.c`）**：8 字节命令头 `MOUS + cmd + a0 + a1 + a2`（`F` 后紧跟 16B MoInk 帧头，收 `MOINK_USB READY` 后流式发 105,984 B 载荷；`B` 用于配置 BLE 安全模式与解绑）。
- **BLE 5.0 GATT（`src/ble_frame.c`）**：Service UUID `6d6f696e-6b00-4000-8000-000000000001`（全部特征值强制 LE Secure Connections AES-128 加密与已绑定主机认证）
  - `INFO (...0002, Read+Enc)`：返回 `MOINK_USB PONG ... ble_sec=just_works|pin bonded=0|1` 状态行
  - `CTRL (...0003, Write+Enc)`：同 USB `MOUS` 命令（`P` / `F`+16B头 / `A` / `C` / `B` / `K` / `R`）
  - `DATA (...0004, Write+WriteNoRsp+Enc)`：`2B 大端 seq + 分片载荷`（每 16 包 + 末包走 Write With Response 窗口同步，逐包验序、末包验 CRC16）
  - `STATUS (...0005, Notify)`：`MOINK_USB READY/OK/ERR/PONG ...` 回复行（仅在链路加密且已绑定后发送）
