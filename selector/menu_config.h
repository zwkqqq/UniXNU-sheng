/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef UNXNU_MENU_CONFIG_H
#define UNXNU_MENU_CONFIG_H

/* Xiaomi Pad 6S Pro (sheng): ABL cont_splash framebuffer, 3048x2032 BGRA8888. */
#define FB_BASE		0xB8000000UL
#define FB_BYTES	0x02B00000UL
#define FB_WIDTH	3048
#define FB_HEIGHT	2032
#define FB_STRIDE	(FB_WIDTH * 4)

/* Auto-boot timeout and input polling interval. */
/* 0 = Stage-0 dispatcher only: skip the pre-UEFI icon menu so the first
 * visible menu is the five-item UEFI UniXNULib menu (default HyperOS, 8 s). */
#define MENU_TIMEOUT_SEC	0
#define MENU_POLL_US		15000

#endif
