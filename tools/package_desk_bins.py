#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
package_desk_bins.py —— 独立的 MoInk Desk (env:moink_desk) 固件打包脚本。

与原版 tools/package_bins.py 完全隔离：
  - 仅从 .pio/build/moink_desk 读取产物，不会误打原版 moink 固件，也不会改动 flash_kit/；
  - 打包前校验 firmware.bin 中包含 Desk 固件标记，防止张冠李戴；
  - 产出 moink_desk_app.bin（保留 NVS 刷机/OTA）与 moink_desk_merged.bin（0x0 整包）。

用法（在仓库根目录，使用受管 .venv）：
    .venv/bin/python tools/package_desk_bins.py --build
    .venv/bin/python tools/package_desk_bins.py
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DESK_BUILD_DIR = ROOT / ".pio" / "build" / "moink_desk"
DESK_MARKERS = (b"MoInk Desk", b"moink_desk", b"-desk")


def verify_desk_firmware(app_bin: Path) -> None:
    """Verify `app_bin` is an ESP32 image built from env:moink_desk (not stock moink)."""
    data = app_bin.read_bytes()
    if len(data) < 32 or data[0] != 0xE9:
        raise RuntimeError(f"{app_bin} 不是合法的 ESP32 镜像（首字节非 0xE9）")
    if not any(m in data for m in DESK_MARKERS):
        raise RuntimeError(
            f"{app_bin} 未检测到 MoInk Desk 固件标记，拒绝打包（防止误把原版固件打成 Desk 包）"
        )


def _check_looks_merged(merged_bin: Path, app_bin: Path) -> None:
    flash_script = ROOT / "flash_kit" / "flash_on_pc.py"
    if not flash_script.is_file():
        return
    spec = importlib.util.spec_from_file_location("flash_on_pc", flash_script)
    if spec is None or spec.loader is None:
        return
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if not mod.looks_merged(str(merged_bin)):
        raise RuntimeError(f"打包校验失败：{merged_bin} 未通过 looks_merged 检查")
    if mod.looks_merged(str(app_bin)):
        raise RuntimeError(f"打包校验失败：{app_bin} 不应被识别为整包")


def package_desk_bins(
    build_dir: Path = DESK_BUILD_DIR,
    out_dir: Path = ROOT,
    run_build: bool = False,
) -> tuple[Path, Path]:
    if run_build:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        subprocess.run(
            [sys.executable, "-m", "platformio", "run", "-e", "moink_desk"],
            cwd=str(ROOT),
            env=env,
            check=True,
        )

    boot = build_dir / "bootloader.bin"
    part = build_dir / "partitions.bin"
    app = build_dir / "firmware.bin"
    for p in (boot, part, app):
        if not p.is_file():
            raise FileNotFoundError(
                f"缺少编译产物: {p}（可加 --build 先编译 env:moink_desk）"
            )

    verify_desk_firmware(app)

    out_dir.mkdir(parents=True, exist_ok=True)
    app_out = out_dir / "moink_desk_app.bin"
    merged_out = out_dir / "moink_desk_merged.bin"

    shutil.copyfile(app, app_out)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "esptool",
            "--chip",
            "esp32c3",
            "merge-bin",
            "-o",
            str(merged_out),
            "--flash-mode",
            "dio",
            "--flash-freq",
            "40m",
            "--flash-size",
            "4MB",
            "0x0",
            str(boot),
            "0x8000",
            str(part),
            "0x10000",
            str(app),
        ],
        check=True,
    )
    _check_looks_merged(merged_out, app_out)
    return app_out, merged_out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="打包 MoInk Desk (env:moink_desk) 刷机镜像")
    ap.add_argument("--build", action="store_true", help="打包前先编译 env:moink_desk")
    ap.add_argument("--build-dir", default=str(DESK_BUILD_DIR), help="编译产物目录")
    ap.add_argument("--out-dir", default=str(ROOT), help="输出目录（默认仓库根目录）")
    args = ap.parse_args(argv)

    try:
        app_out, merged_out = package_desk_bins(
            build_dir=Path(args.build_dir),
            out_dir=Path(args.out_dir),
            run_build=args.build,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"desk app    -> {app_out} ({app_out.stat().st_size} B)")
    print(f"desk merged -> {merged_out} ({merged_out.stat().st_size} B)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
