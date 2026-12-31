#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
package_desk_bins.py —— 独立的 MoInk Desk (env:moink_desk / env:moink_desk_<hw>) 固件打包脚本。

与原版 tools/package_bins.py 保持写入隔离、只读复用硬件变体表（HW_VARIANTS）：
  - 硬件变体列表直接从同目录 tools/package_bins.py 读取，不改动原版脚本，避免上游合并冲突；
  - 仅从 .pio/build/moink_desk* 读取产物，不会误打原版 moink 固件，也不会改动 flash_kit/；
  - 打包前校验 firmware.bin 中包含 Desk 固件标记及对应硬件变体标记，防止张冠李戴；
  - 默认（老整合板 board_old）产出 moink_desk_app.bin 与 moink_desk_merged.bin；
    指定 --hw <hw> 时编译 env:moink_desk_<hw> 并产出 moink_desk_<hw>_app.bin / _merged.bin。

用法（在仓库根目录，使用受管 .venv）：
    .venv/bin/python tools/package_desk_bins.py --build
    .venv/bin/python tools/package_desk_bins.py --hw board_new --build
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
DEFAULT_HW = "board_old"

_FALLBACK_STOCK_HW_VARIANTS: tuple[tuple[str, str, str], ...] = (
    ("moink_fly", "fly", "飞线版"),
    ("moink_fpc_old", "fpc_old", "FPC 老排线"),
    ("moink_fpc_new", "fpc_new", "FPC 新排线"),
    ("moink_fpc_dec", "fpc_dec", "FPC 12月改版"),
    ("moink_board_old", "board_old", "老整合板"),
    ("moink_board_new", "board_new", "新整合板"),
)


def _load_desk_hw_variants() -> tuple[tuple[str, str, str], ...]:
    """Read HW_VARIANTS from stock tools/package_bins.py without modifying it."""
    stock_path = Path(__file__).resolve().with_name("package_bins.py")
    raw = None
    if stock_path.is_file():
        spec = importlib.util.spec_from_file_location("_moink_stock_package_bins", stock_path)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            raw = getattr(mod, "HW_VARIANTS", None)

    variants = raw if (isinstance(raw, (list, tuple)) and raw) else _FALLBACK_STOCK_HW_VARIANTS
    parsed: list[tuple[str, str, str]] = []
    for item in variants:
        if isinstance(item, (list, tuple)) and len(item) >= 3:
            hw = str(item[1])
            label = str(item[2])
            parsed.append((f"moink_desk_{hw}", hw, label))
    if not parsed:
        return tuple((f"moink_desk_{hw}", hw, label) for _, hw, label in _FALLBACK_STOCK_HW_VARIANTS)
    return tuple(parsed)


HW_VARIANTS = _load_desk_hw_variants()
HW_CHOICES = tuple(hw for _, hw, _ in HW_VARIANTS)
HW_LABELS = {hw: label for _, hw, label in HW_VARIANTS}


def verify_desk_firmware(app_bin: Path, expected_hw: str | None = None) -> None:
    """Verify `app_bin` is an ESP32 image built from env:moink_desk* (not stock moink)."""
    data = app_bin.read_bytes()
    if len(data) < 32 or data[0] != 0xE9:
        raise RuntimeError(f"{app_bin} 不是合法的 ESP32 镜像（首字节非 0xE9）")
    if not any(m in data for m in DESK_MARKERS):
        raise RuntimeError(
            f"{app_bin} 未检测到 MoInk Desk 固件标记，拒绝打包（防止误把原版固件打成 Desk 包）"
        )
    if expected_hw:
        hw_marker = f"MOINK_HW_VARIANT:{expected_hw}".encode("ascii")
        if hw_marker not in data:
            raise RuntimeError(
                f"{app_bin} 未检测到硬件变体标记 {hw_marker.decode()}，拒绝打包"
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
    build_dir: Path | None = None,
    out_dir: Path = ROOT,
    run_build: bool = False,
    hw: str | None = None,
) -> tuple[Path, Path]:
    if hw is not None and hw not in HW_CHOICES:
        raise ValueError(f"未知硬件变体 {hw!r}，可选：{', '.join(HW_CHOICES)}")

    pio_env = f"moink_desk_{hw}" if hw else "moink_desk"
    expected_hw = hw or DEFAULT_HW
    eff_build_dir = build_dir if build_dir is not None else (ROOT / ".pio" / "build" / pio_env)

    if run_build:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        subprocess.run(
            [sys.executable, "-m", "platformio", "run", "-e", pio_env],
            cwd=str(ROOT),
            env=env,
            check=True,
        )

    boot = eff_build_dir / "bootloader.bin"
    part = eff_build_dir / "partitions.bin"
    app = eff_build_dir / "firmware.bin"
    for p in (boot, part, app):
        if not p.is_file():
            raise FileNotFoundError(
                f"缺少编译产物: {p}（可加 --build 先编译 env:{pio_env}）"
            )

    verify_desk_firmware(app, expected_hw=expected_hw)

    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"moink_desk_{hw}" if hw else "moink_desk"
    app_out = out_dir / f"{prefix}_app.bin"
    merged_out = out_dir / f"{prefix}_merged.bin"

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
    hw_help_items = "、".join(f"{hw}({HW_LABELS[hw]})" for hw in HW_CHOICES)
    ap = argparse.ArgumentParser(description="打包 MoInk Desk (env:moink_desk*) 刷机镜像")
    ap.add_argument("--build", action="store_true", help="打包前先编译对应 env")
    ap.add_argument(
        "--hw",
        choices=HW_CHOICES,
        default=None,
        help=f"硬件变体（省略则用默认 env:moink_desk，对应 {DEFAULT_HW}；可选：{hw_help_items}）",
    )
    ap.add_argument("--build-dir", default=None, help="自定义编译产物目录")
    ap.add_argument("--out-dir", default=str(ROOT), help="输出目录（默认仓库根目录）")
    args = ap.parse_args(argv)

    try:
        app_out, merged_out = package_desk_bins(
            build_dir=Path(args.build_dir) if args.build_dir else None,
            out_dir=Path(args.out_dir),
            run_build=args.build,
            hw=args.hw,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"desk app    -> {app_out} ({app_out.stat().st_size} B)")
    print(f"desk merged -> {merged_out} ({merged_out.stat().st_size} B)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
