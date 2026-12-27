# MoInk Mac USB + BLE 绘图、壁纸与定时推图工具 (`moink`)

面向 **MoInk 3.98 寸四色墨水屏（768×552，黑/白/黄/红）+ ESP32-C3 整合板（含 V1.0 整合板）** 的 macOS 原生推图套件，配套仓库内的精简桌面固件 **`env:moink_desk`**（USB + BLE 5.0 双通道，无 Wi-Fi）。

### 两套固件环境对比

| 环境 | 定位 | 通信方式 | 刷机包 |
|---|---|---|---|
| **`env:moink_desk`**（桌面推图推荐） | 精简桌面直连版：去掉 Wi-Fi/网页/看板，**106 KB 片上 RAM 帧缓冲（零 Flash 擦写磨损）**，常开不自动关机（长按 3 秒主动关机，低电 <3.45 V 自动保护），支持空闲自动壁纸、双击按键图库与老排线防倒灌保护 | **USB + BLE 5.0 双通道** | `moink_desk_merged.bin`（运行 `tools/package_desk_bins.py --build` 生成） |
| **`env:moink`**（原版原样保留，PlatformIO 默认环境） | 原版 MoInk R1.4.4：手机热点网页传图 / 8 槽图库 / 看板 / 天气 / Wi-Fi OTA | Wi-Fi SoftAP / STA | `flash_kit/moink_R1.4.4_merged.bin` |

两套固件共用同一份 4 MB `partitions.csv`、NVS 设置（屏型 A0/A1、整合板引脚 `preset=2`、翻转 `vrot`）和 8 槽 `store` 图库，可用 `flash_moink.py --mode 2` 无损互刷。

---

## 0. 安装短命令 `moink`（推荐）

仓库根目录提供了 `pyproject.toml`，可编辑安装后在任意目录直接使用短命令 `moink`（仍完全兼容 `.venv/bin/python -m moink_push ...`）：

```bash
# 在仓库根目录执行一次即可
uv pip install --python .venv/bin/python --no-deps -e .
# 若未使用 uv，也可用：.venv/bin/pip install --no-deps -e .

# 软链到 ~/.local/bin（确保 ~/.local/bin 在 PATH 中）
mkdir -p ~/.local/bin
ln -sfn "$(pwd)/.venv/bin/moink" ~/.local/bin/moink

# 一键自检环境与硬件状态
moink doctor
```

### 默认传输模式：`--via auto`

- **USB 优先，无 USB 时自动回退 BLE**：
  1. 先毫秒级检查本地是否有 ESP32-C3 USB 串口（`VID 0x303A`）并握手 `MOUS`，插线时直走 USB（<1 秒传帧）；
  2. 未插 USB 时自动扫描并连接 `MoInk-XXXX` BLE 5.0 服务（~3 秒传帧，配合 MagSafe 磁吸无线充底座实现零线材桌面显示）；
- **固件摘要去重与单实例锁**：固件在状态包中回报 64 位帧摘要（`tag`）与实时态标记（`live`），同一台板子插拔 USB 切换 BLE、甚至多台 Mac 推送均以设备当前屏幕为唯一真源不重复闪刷（无需本地去重缓存）；`push` 自带 `flock` 单实例锁防止后台任务并发冲突。
- 可用 `--via usb` / `--via ble`（或环境变量 `MOINK_VIA`）、`--port`、`--ble-name`、`--ble-addr` 显式指定通道。

---

## 1. 本地预览与离线自检（硬件未到即可运行）

```bash
# 离线检查本机环境与后台任务状态
moink doctor --offline

# 生成竖屏 552×768 预览图（纯四色 + 墨水屏质感模拟）
moink preview --out-dir preview_out --save-bin

# 生成横屏 768×552 预览图
moink preview --landscape --out-dir preview_out

# 运行自定义应用卡片示例
.venv/bin/python -m moink_push.custom_example --preview preview_out/custom.png
```

---

## 2. 硬件到货后的刷机与首次初始化（V1.0 整合板必读）

> **V1.0 整合板电源特性**：原理图中 3.3 V LDO（`RT9080-33GJ5`）的 `EN` 脚仅受按键 `SW1` 和 `GPIO2 (LOCK)` 控制、未接 `VBUS_5V`。彻底断电后插 USB 或放无线充上，需**按一下机身按键开机**（`moink_desk` 上电立刻拉高 `GPIO2` 自锁常开，无需保活信号；想手动关闭可**长按按键 3 秒**松手关机）。USB 线刷期间请**按住按键不放**直到写完。

### 步骤 A：编译打包并刷入 `moink_desk` 固件（USB + BLE 双通道）

> `moink_desk_*.bin` 已被 `.gitignore` 忽略；如需重新生成，请使用独立脚本 `tools/package_desk_bins.py`（**不要**用原版 `tools/package_bins.py`，后者仅打包原版 `env:moink`）。

1. 编译打包：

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

### 步骤 B：一键自检与配置整合板引脚 + A1 屏（USB 或 BLE 均可）

按一下按键开机后执行：

```bash
# 一键自检 USB/BLE、固件、引脚预设、屏幕供电与后台任务
moink doctor

# 查看可读状态摘要（脚本解析可加 --json）
moink status
moink status --json

# 写入整合板引脚 (preset=2) + A1 屏并安全软重启
moink setup --preset board --panel A1 --reboot
```

### 步骤 C：蓝牙安全模式（默认模式 A，支持切模式 B）

`moink_desk` 强制开启 **BLE 5.0 LE Secure Connections（ECDH P-256 + AES-128-CCM）加密 + 应用层单机绑定锁定**：

> 技术说明：由于 ESP-IDF 6.1.1 / GCC 15 在 `CONFIG_BT_NIMBLE_MAX_BONDS=1` 时会触发 `ble_store_nvs.c` 数组越界编译告警，`sdkconfig.moink_desk` 底层槽位设为 `2`，但在 `src/ble_frame.c` 中通过 `sm_bonding = (bonded == 0) ? 1 : 0` + `ble_peer_authorized()` + 禁止 `REPEAT_PAIRING` 严格锁死为仅允许 1 台主机绑定。

- **默认模式 A（Just Works 免输码 + 绑定锁定）**：首次连接自动加密绑定，绑满 1 台 Mac 后拒绝陌生设备连入或抢绑；之后每次静默 AES-128 加密重连。
- **切换到模式 B（6 位数字 PIN + MITM 防中间人）**：

```bash
# 切到模式 B：设置自定义 6 位配对码（会自动清除旧绑定，下次连接时 macOS 弹窗输一次即可）
moink setup --ble-pin 482916

# 切回默认模式 A（免码加密配对）
moink setup --ble-pin off

# 换绑新 Mac（仅清除设备端绑定，不改变当前 A/B 模式）
moink setup --ble-unpair
```

> 切换模式或清除绑定后，如果当前 Mac 曾经配对过，请先在 **macOS 系统设置 → 蓝牙** 里对 `MoInk-XXXX` 点击「忽略此设备」，再重新连接配对。长按机身按键 20 秒恢复出厂也会一并清除 BLE 绑定与 PIN。

若画面上下颠倒，执行一次即可（立即生效，无需重启）：

```bash
moink setup --vrot 1
```

---

## 3. 日常推图、空闲壁纸与定时后台运行

```bash
# 立即推一帧（默认 auto：插线走 USB，放无线充走 BLE）
moink push --wait

# 强制走蓝牙或 USB
moink push --via ble --wait
moink push --via usb --wait

# 推送任意本地图片（支持 PNG/JPG/WebP，默认 Atkinson 四色抖动）
moink image /path/to/photo.jpg --dither atkinson --wait

# 前台每 2 分钟自动刷新（无变化自动跳过）
moink watch --interval 120

# 安装 macOS launchd 后台定时任务（默认 auto，每 2 分钟静默刷新）
moink install-agent --interval 120

# 卸载后台定时任务
moink uninstall-agent

# 清残影（2 轮）
moink clear --cycles 2 --wait
```

### 空闲自动壁纸（子命令 `wp` / `wallpaper`）

当 Mac 休眠、拔线或停止推送超过设定时长后，设备可自动切换到本地预存壁纸（复用原版 8 槽 `store` 分区，与双击按键图库互通；默认关闭自动切图，开启后默认每 30 分钟自动轮换；满 8 张报错提示先删；Mac 恢复推图自动切回看板）：

```bash
# 1. 上传单张或批量上传多张壁纸（复用单次连接；--show 仅对最后一张立即预览）
moink wp add ~/Pictures/wp1.jpg ~/Pictures/wp2.png --dither atkinson --fit cover
moink wp add ~/Pictures/wp3.jpg --show

# 2. 查看壁纸列表（结合本地索引显示原文件名与当前槽位）
moink wp ls
moink wp ls --json

# 3. 快捷开启 / 关闭空闲切壁纸（开启后默认沿用 30 分钟轮换）
moink wp on 10m                         # 10 分钟无推送自动切壁纸
moink wp on 10m --rotate 1h             # 10 分钟切壁纸，每小时轮换（--rotate off 固定单张）
moink wp off                            # 关回默认关闭状态（保留已存壁纸）

# 4. 完整策略配置 / 手动切换 / 删除 / 清空
moink wp config --idle 10m --rotate 30m
moink wp status
moink wp show 0                         # 省略槽号则切下一张
moink wp rm 0
moink wp clear
```

> 若推送无时钟的静态自定义看板并开启了 `--skip-unchanged`，可给 `watch` / `install-agent` 加上 `--keepalive`，跳过刷屏时发一次 8 字节 `PING (a0=1)` 续期（固件返回约 76 B 短报文，含 `live` 与 64 位帧摘要 `tag`，BLE 侧按 `MTU-3` 分片重组，兼容最低 23 B BLE MTU），若已切壁纸、重启或上次刷屏异常则自动补推回看板。

> **macOS 蓝牙权限提示**：如果后台 `launchd` 任务需要使用 BLE，首次安装前先在前台运行一次 `moink scan`，在系统弹窗中允许终端 / Python 访问蓝牙。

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
moink install-agent --interval 120 --custom-cmd "/path/to/my_info.sh"
```

### 方式 2：Python Hook

参考 [custom_example.py](custom_example.py)，或直接用 Pillow 渲染 `552×768` 四色 `PIL.Image` 后调用 `moink_push.daemon.push_image_once(img)`。

---

## 5. USB / BLE 共享协议摘要（`MOUS`）

固件通过 [src/desk_cmd.c](../src/desk_cmd.c) 统一维护 USB 与 BLE 的命令语义：

- **USB（`src/usb_frame.c`）**：8 字节命令头 `MOUS + cmd + a0 + a1 + a2`（`F` `a0=0` 实时 RAM 刷屏、`a0=1` 存入壁纸库且 `a1=1` 顺便显示；`B` 管理 BLE 安全与解绑；`W` 管理空闲壁纸策略与槽位；`P` `a0=0` 全量状态、`a0=1` 保活续期短包）。
- **BLE 5.0 GATT（`src/ble_frame.c`）**：Service UUID `6d6f696e-6b00-4000-8000-000000000001`（全部特征值强制 LE Secure Connections AES-128 加密与已绑定主机认证）
  - `INFO (...0002, Read+Enc)`：返回 `MOINK_USB PONG id=XXXX ver=... ble_sec=just_works|pin bonded=0|1 wp_cnt=... wp_act=... wp_idle=... wp_rot=... live=0|1 tag=...` 全量状态行（GATT Read 不受 Notify MTU 限制）
  - `CTRL (...0003, Write+Enc)`：同 USB `MOUS` 命令（`P` / `F`+16B头 / `A` / `C` / `B` / `W` / `K` / `R`）；`P (a0=1)` 保活回发短报文，耗时擦写 Flash 的壁纸保存交由 `frame_task` 异步执行并按连接代次校验回包，不阻塞 NimBLE 主任务（删槽/清库为 O(1) 纯 NVS 提交）
  - `DATA (...0004, Write+WriteNoRsp+Enc)`：`2B 大端 seq + 分片载荷`（每 16 包 + 末包走 Write With Response 窗口同步，逐包验序、末包验 CRC16）
  - `STATUS (...0005, Notify)`：`MOINK_USB READY/OK/ERR/PONG ...` 回复行（仅在链路加密且已绑定后发送；超长行按 `MTU-3` 分片发送并以 `\n` 结尾重组，兼容 23..256 B 所有 BLE MTU）
