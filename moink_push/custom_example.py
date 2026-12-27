#!/usr/bin/env python3
"""示例：接入自定义 Mac 应用 / 脚本信息并渲染或推送到 MoInk 四色墨水屏。

运行本地预览（无需硬件，在仓库根目录执行）：
    .venv/bin/python -m moink_push.custom_example --preview preview_custom_eink.png

运行实际推送（接上 USB 后）：
    .venv/bin/python -m moink_push.custom_example --push
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 兼容直接执行 `python moink_push/custom_example.py`
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from moink_push.collector import CustomWidget, MacSnapshot, collect_mac_snapshot
from moink_push.daemon import push_image_once
from moink_push.renderer import make_eink_preview, render_mac_dashboard


def my_app_info_hook(snap: MacSnapshot) -> None:
    """在这里接入任意你想展示的 Mac 应用信息、API、脚本输出等。"""
    snap.subtitle = "工作台 · 专注模式"
    snap.widgets = [
        CustomWidget(title="飞书未读", value="3 条消息", sub="产品讨论群 · 刚刚", accent="red"),
        CustomWidget(title="下一日程", value="14:30 周会", sub="25 分钟后 · 会议室B", accent="yellow"),
        CustomWidget(title="构建状态", value="CI PASS", sub="main @ 02e8781", accent="black"),
        CustomWidget(title="番茄钟", value="18:40", sub="深度编码中", accent="black"),
    ]
    snap.notes = [
        "TODO: 到货后刷入支持 USB 推图的 MoInk 固件",
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--preview", default=None, help="保存墨水屏模拟预览 PNG 路径")
    ap.add_argument("--push", action="store_true", help="推送到设备（默认 auto: USB 优先，回退 BLE）")
    ap.add_argument("--via", default=None, choices=["auto", "usb", "ble"])
    ap.add_argument("--port", default=None)
    ap.add_argument("--ble-addr", default=None)
    args = ap.parse_args()

    snap = collect_mac_snapshot(hooks=[my_app_info_hook])
    img = render_mac_dashboard(snap, landscape=False)

    if args.preview or not args.push:
        out = Path(args.preview or "preview_custom_eink.png")
        make_eink_preview(img).save(out)
        print(f"预览已生成 -> {out}")

    if args.push:
        res = push_image_once(
            img, via=args.via, port=args.port, ble_addr=args.ble_addr, force=True
        )
        print("推送结果:", res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
