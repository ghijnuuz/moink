# MoInk Mac USB + BLE 多页轮播、壁纸与设备工具 (`moink`)

面向 **MoInk 3.98 寸四色墨水屏（768×552 / 552×768，黑/白/黄/红）+ ESP32-C3 整合板（含 V1.0 整合板）** 的 macOS 原生推送工具，配套精简桌面固件 **`env:moink_desk`**（USB + BLE 5.0 双通道，无 Wi-Fi，106 KB 片上 RAM 帧缓冲零 Flash 磨损）。

---

## 0. 安装与命令总览

```bash
# 在仓库根目录可编辑安装（Python 3.11+）
uv pip install --python .venv/bin/python --no-deps -e ./moink_cli
mkdir -p ~/.local/bin
ln -sfn "$(pwd)/.venv/bin/moink" ~/.local/bin/moink

# 一键自检
moink doctor --offline
```

CLI 收敛为 **6 组一级命令**，所有页面命令默认读取 `~/.config/moink/config.toml`（可用 `-c / --config` 覆盖）：

| 命令组 | 职责 | 常用示例 |
|---|---|---|
| **`moink push`** | 推内容上屏 | `moink push` / `moink push ai --pin 30m` / `moink push next` / `moink push image photo.jpg` |
| **`moink page`** | 轮播配置、预览与调试 | `moink page init` / `moink page ls` / `moink page preview` / `moink page inspect ai` / `moink page unpin` |
| **`moink service`** | macOS `launchd` 后台服务 | `moink service start` / `moink service stop` / `moink service status` / `moink service logs` |
| **`moink wp`** | 设备端 8 槽空闲壁纸 | `moink wp add` / `moink wp ls` / `moink wp on 10m` / `moink wp off` / `moink wp show` / `moink wp rm` |
| **`moink device`** | 硬件设备与连接管理 | `moink device status` / `moink device scan` / `moink device setup` / `moink device clear` / `moink device reboot` |
| **`moink doctor`** | 全局环境/配置/硬件/服务自检 | `moink doctor` / `moink doctor --offline` / `moink doctor --json` |

默认传输通道 `--via auto`：**USB 优先，无 USB 时自动回退 BLE 5.0**；配合固件 64 位帧摘要 `tag` 实现零重复闪刷，并自带 `flock` 单实例锁防并发冲突。

---

## 1. 快速上手（办公室竖屏轮播）

```bash
# 1. 生成默认配置 ~/.config/moink/config.toml 与公司 AI Plan 扩展脚本示例
moink page init --city 上海

# 2. 离线预览全部轮播页（真实拉取当前天气 + agy / codex 实时额度，不连硬件即可验收）
moink page preview --out-dir preview_out

# 3. 调试某页采集到的原始 JSON 数据
moink page inspect calendar
moink page inspect ai

# 4. 立即推送一次到设备
moink push --wait
moink push next --wait
moink push ai --pin 30m --wait    # 临时固定 AI 额度页 30 分钟
moink page unpin                  # 取消固定恢复自动轮播

# 5. 启动 macOS 后台定时轮播服务（默认 5m 唤醒，按配置 10m 切页，自动带 keepalive）
moink service start
moink service status
moink service logs -f
moink service stop
```

### 内置页面与数据源

- **`calendar_weather`（大字竖屏日历天气，最小字 20 px）**
  - 纯本地离线农历计算（1900–2100）
  - 法定节假日倒计时：`holiday-cn` CDN（`timor.tech` 兜底）按年缓存至 `~/.cache/moink/`
  - 实时天气与三日预报：`uapis.cn` 免 Key 直连（`Open-Meteo` 兜底）+ 本地规则出行提示
- **`ai_quota`（大字竖屏 AI 账户额度）**
  - **Antigravity (`source = "agy"`)**：直接调用官方 `agy usage --json`
  - **Codex (`source = "codex"`)**：直接调用官方 `codex app-server --stdio`（`account/rateLimits/read`），自动识别 `planType`
  - **公司内部 AI Plan（预留扩展）**：编辑 `~/.config/moink/scripts/company_ai_plan.py` 输出标准 JSON，并在 `config.toml` 将其 `enabled` 设为 `true` 即可生效
  - **消耗速度着色**（`速度 = 已用% ÷ 时间进度%`）：`< 0.8x` 黑色、`0.8x–1.2x` 黄色、`> 1.2x` 红色，进度条叠加 `▼` 时间进度刻度线

---

## 2. 硬件初始化与刷机（V1.0 整合板必读）

> **V1.0 整合板电源特性**：彻底断电后插 USB 或放无线充上，需**按一下机身按键开机**（`moink_desk` 上电立刻拉高 `GPIO2` 自锁常开；长按按键 3 秒主动关机）。USB 线刷期间请**按住按键不放**直到写完。

```bash
# 编译打包 moink_desk 固件（默认老整合板 board_old；其它硬件加 --hw <fly|fpc_old|fpc_new|fpc_dec|board_old|board_new>）
.venv/bin/python tools/package_desk_bins.py --build

# 线刷整包（方式 1 = 首次清 NVS；方式 2 = 保留已有设置与壁纸）
.venv/bin/python tools/flash_moink.py --bin moink_desk_merged.bin

# 扫描设备 & 查询状态
moink device scan
moink device status

# 配置屏型为 A1（R1.5.0+ 引脚已由固件变体编译期固定，无需再设 --preset）
moink device setup --panel A1

# 画面上下颠倒时翻转（立即生效）
moink device setup --vrot 1

# 蓝牙安全模式（默认模式 A 免码加密锁定单机；可切模式 B 6 位 PIN）
moink device setup --ble-pin 482916
moink device setup --ble-pin off
moink device setup --ble-unpair

# 清残影 / 软重启
moink device clear --cycles 2 --wait
moink device reboot
```

---

## 3. 空闲自动壁纸（`moink wp`）与单张图片推送

Mac 休眠、拔线或停止推送超过设定时长后，设备可自动切换到本地 8 槽壁纸库，Mac 恢复推图时自动切回轮播页：

```bash
# 推送单张本地图片（实时显示，不存入壁纸库）
moink push image ~/Pictures/poster.jpg --dither atkinson --wait

# 上传单张或批量上传壁纸到设备 8 槽存储
moink wp add ~/Pictures/wp1.jpg ~/Pictures/wp2.png --dither atkinson --fit cover
moink wp add ~/Pictures/wp3.jpg --show

# 查看壁纸列表与当前策略
moink wp ls
moink wp ls --json

# 开启 / 关闭空闲自动切壁纸（开启后默认 30m 轮换）
moink wp on 10m
moink wp on 10m --rotate 1h
moink wp off

# 手动切槽 / 删除 / 清空
moink wp show 0        # 省略槽号切下一张
moink wp rm 0
moink wp clear
```

---

## 4. USB / BLE 共享协议摘要（`MOUS`）

固件通过 [src/desk_cmd.c](../src/desk_cmd.c) 统一维护 USB 与 BLE 的命令语义：

- **USB（`src/usb_frame.c`）**：8 字节命令头 `MOUS + cmd + a0 + a1 + a2`（`F` 实时刷屏/存壁纸、`B` BLE 安全、`W` 壁纸策略与槽位、`P` 状态/保活续期、`C` 硬件配置、`K` 清残影、`R` 软重启）。
- **BLE 5.0 GATT（`src/ble_frame.c`）**：Service UUID `6d6f696e-6b00-4000-8000-000000000001`（LE Secure Connections AES-128 加密 + 单机绑定锁定），含 `INFO (...0002)`、`CTRL (...0003)`、`DATA (...0004)`、`STATUS (...0005)` 四个特征值。
