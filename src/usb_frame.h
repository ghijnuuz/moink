#ifndef MOINK_USB_FRAME_H
#define MOINK_USB_FRAME_H

#include <stdbool.h>

/*
 * MoInk Desk 版 USB-Serial/JTAG 二进制收帧与控制通路（ESP32-C3 原生 GPIO18/19）。
 *
 * Desk 版默认常开不自动关机，无需 USB 保活信号；本模块只负责：
 *   - 收发 MOUS 协议命令（Ping / 推帧 / 配置 / 清残影 / 安全软重启）；
 *   - 向低电保护循环暴露 usb_frame_host_connected()（插着电脑 USB 时不触发低电关机）。
 */

void usb_frame_start(void);
bool usb_frame_host_connected(void);

#endif /* MOINK_USB_FRAME_H */
