/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * sheng pre-UEFI graphical OS selector for the Android boot v4 boot_a image.
 *
 * ABL starts the stock HyperOS ARM64 Image; pack_dual_boot.py redirects its
 * second instruction to _start here. At entry x0 = FDT, x1..x3 = 0, MMU and
 * D-cache off, EL1. We save all of that, read keys/bootflag over SPMI, draw a
 * minimal 3048x2032 menu on ABL's cont_splash framebuffer, and restore the
 * stock register state before branching to either:
 *   - stock kernel original primary_entry (HyperOS), or
 *   - the embedded official BootShim + SILICIUM_UEFI.fd + UNXNFAT1 payload.
 *
 * Everything is one translation unit in .text with no relocations; data is
 * emitted by top-level assembly in the same section, so llvm-objcopy alone
 * produces the flat binary (no ELF linker required).
 */
#include "bootflag.h"
#include "selector_fdt.h"
#include "menu_logic.h"
#include "menu_config.h"

typedef unsigned char u8;
typedef unsigned short u16;
typedef unsigned int u32;
typedef unsigned long u64;

/* ---- entry and PIANO-UEFI-SEL1 metadata trailer (packed at kernel offset) ---- */
__asm__(
	".section .text,\"ax\",%progbits\n"
	"_start:\n"
	"	mov	x19, x0\n"		/* FDT */
	"	mov	x20, x1\n"
	"	mov	x21, x2\n"
	"	mov	x22, x3\n"
	"	mov	x23, sp\n"
	"	mrs	x24, daif\n"
	"	msr	daifset, #15\n"
	"	adr	x25, _start\n"
	"	adr	x26, piano_sel_meta\n"
	"	ldr	x9, [x26, #16]\n"	/* selector_offset */
	"	sub	x25, x25, x9\n"		/* loaded kernel base */
	"	adr	x9, piano_sel_stack_end\n"
	"	mov	sp, x9\n"
	"	mov	x0, x19\n"
	"	mov	x1, x26\n"
	"	mov	x2, x25\n"
	"	bl	piano_sel_main\n"	/* 0 = stock kernel, 1 = UEFI payload */
	"	cbz	w0, 1f\n"
	"	ldr	x9, [x26, #40]\n"	/* uefi_offset from kernel base */
	"	add	x9, x25, x9\n"
	"	b	2f\n"
	"1:	ldr	w8, [x26, #24]\n"	/* original code1: b primary_entry */
	"	sbfx	x8, x8, #0, #26\n"
	"	add	x9, x25, #4\n"
	"	add	x9, x9, x8, lsl #2\n"
	"2:	mov	sp, x23\n"
	"	mov	x0, x19\n"
	"	mov	x1, x20\n"
	"	mov	x2, x21\n"
	"	mov	x3, x22\n"
	"	msr	daif, x24\n"
	"	isb\n"
	"	br	x9\n"
	"	.balign 16\n"
	"piano_sel_meta:\n"
	"	.ascii	\"PIANO-UEFI-SEL1\\0\"\n"	/* 0: magic */
	"	.quad	0\n"			/* 16: selector_offset */
	"	.word	0\n"			/* 24: original code1 */
	"	.word	0\n"			/* 28: original image_size (low) */
	"	.quad	0\n"			/* 32: original image_size */
	"	.quad	0\n"			/* 40: uefi_offset */
	"	.quad	0\n"			/* 48: uefi_size */
	"	.quad	0\n"			/* 56: original kernel file size */
	"	.quad	0\n"			/* 64: esp_offset (unused) */
	"	.quad	0\n"			/* 72: esp_size (unused) */
	"	.ascii	\"PIANO-SW-SEL-V1\\0\"\n"	/* 80: version tag */
	"want_rec:	.asciz	\"bootmonitor.bootmode=recovery\"\n"
	"want_cg:	.asciz	\"bootmonitor.bootmode=poweroff_cg\"\n"
	"	.balign 16\n"
	"piano_sel_stack:\n"
	"	.zero	8192\n"
	"piano_sel_stack_end:\n"
	".previous\n");

/* Generated text sprite RLE + icon RGB565 palette/PackBits blob in .text. */
#include "selector_assets.h"

struct piano_meta {
	char magic[16];
	u64 selector_offset;
	u32 code1, image_size_lo;
	u64 image_size, uefi_offset, uefi_size;
	u64 kernel_size, esp_offset, esp_size;
};

extern const char want_rec[30], want_cg[33];

/* ---- MMIO and timer helpers ------------------------------------------------- */
static inline u32 rd32(u64 a)
{
	return *(volatile u32 *)(unsigned long)a;
}

static inline void wr32(u64 a, u32 v)
{
	*(volatile u32 *)(unsigned long)a = v;
}

static inline void dsb(void)
{
	__asm__ volatile("dsb sy" ::: "memory");
}

static u64 ticks(void)
{
	u64 t;
	__asm__ volatile("isb\n mrs %0, cntvct_el0" : "=r"(t));
	return t;
}

static u64 tick_freq(void)
{
	u64 f;
	__asm__ volatile("mrs %0, cntfrq_el0" : "=r"(f));
	return f;
}

static void delay_us(u32 us)
{
	u64 f = tick_freq();
	u64 end = ticks() + (f / 1000000u) * us + 1;
	while (ticks() < end)
		;
}

/* ---- SPMI arbiter v7, EE 0 ------------------------------------------------- */
#define SPMI_CORE	0x0C400000UL
#define SPMI_CNFG	0x0C42D000UL
#define SPMI_OBSV	0x0C440000UL
#define SPMI_CHNL	0x0C500000UL
#define CH_CMD		0x00
#define CH_STATUS	0x08
#define CH_WDATA0	0x10
#define CH_RDATA0	0x18
#define ST_DONE		0x1u
#define ST_ERRORS	0xEu
#define OP_EXT_WRITEL	0u
#define OP_EXT_READL	1u

struct apid {
	int apid;
	u32 owner;
};

static int spmi_ok(void)
{
	u32 v = rd32(SPMI_CORE), n = rd32(SPMI_CORE + 4) & 0x7FFu;
	return (v >> 28) == 7 && n && n <= 1024;
}

static struct apid spmi_find(u16 ppid)
{
	struct apid r = { -1, 0 };
	u32 n = rd32(SPMI_CORE + 4) & 0x7FFu, i;

	for (i = 0; i < n; i++) {
		u32 map = rd32(SPMI_CORE + 0x2000 + 4 * i), owner;
		if (!map || ((map >> 8) & 0xFFFu) != ppid)
			continue;
		owner = rd32(SPMI_CNFG + 4 * i) & 7u;
		if (r.apid < 0 || (owner == 0 && r.owner != 0)) {
			r.apid = (int)i;
			r.owner = owner;
		}
	}
	return r;
}

static int ch_poll(u64 ch)
{
	u32 i, st = 0;
	for (i = 0; i < 1000; i++) {
		st = rd32(ch + CH_STATUS);
		if (st & ST_DONE)
			return (st & ST_ERRORS) ? -1 : 0;
		delay_us(1);
	}
	for (i = 0; i < 5000 && !(rd32(ch + CH_STATUS) & ST_DONE); i++)
		delay_us(1);
	return -2;
}

static int spmi_read8(int apid, u8 reg, u8 *val)
{
	u64 ch = SPMI_OBSV + 0x20UL * (u32)apid;
	int t, r = -1;

	if (apid < 0)
		return -1;
	for (t = 0; t < 5; t++) {
		wr32(ch + CH_CMD, OP_EXT_READL << 27 | (u32)reg << 4);
		dsb();
		r = ch_poll(ch);
		if (!r) {
			*val = (u8)rd32(ch + CH_RDATA0);
			return 0;
		}
		delay_us(500);
	}
	return r;
}

static int spmi_write8(struct apid a, u8 reg, u8 val)
{
	u64 ch = SPMI_CHNL + 0x1000UL * (u32)a.apid;

	if (a.apid < 0 || a.owner != 0)
		return -1;
	wr32(ch + CH_WDATA0, val);
	wr32(ch + CH_CMD, OP_EXT_WRITEL << 27 | (u32)reg << 4);
	dsb();
	return ch_poll(ch);
}

/* ---- keys: PON 0x013 INT_RT_STS bit7 power, bit6 vol-down; GPIO6 0x18D bit0 vol-up (low) */
static u32 keys_sample(int pon, int gpio)
{
	u8 p = 0, g = 1;
	u32 k = 0;

	if (pon >= 0 && !spmi_read8(pon, 0x10, &p)) {
		if (p & 0x40)
			k |= MENU_KEY_DOWN;
		if (p & 0x80)
			k |= MENU_KEY_POWER;
	}
	if (gpio >= 0 && !spmi_read8(gpio, 0x10, &g) && !(g & 0x01))
		k |= MENU_KEY_UP;
	return k;
}

static u32 keys_held(int pon, int gpio)
{
	u32 k = MENU_KEY_UP | MENU_KEY_DOWN | MENU_KEY_POWER, i;
	for (i = 0; i < 4; i++) {
		if (i)
			delay_us(10000);
		k &= keys_sample(pon, gpio);
	}
	return k;
}

/* ---- guards, reset, cache --------------------------------------------------- */
static int can_run(void)
{
	u64 el, sctlr;
	__asm__ volatile("mrs %0, CurrentEL" : "=r"(el));
	if (el != 4)
		return 0;
	__asm__ volatile("mrs %0, sctlr_el1" : "=r"(sctlr));
	return !(sctlr & 1);
}

#define REASON_RECOVERY		0x01u
#define REASON_BOOTLOADER	0x02u
#define SDAM_REBOOT_REASON_OFFSET 0x48u
#define PSCI_SYSTEM_RESET	0x84000009UL

/*
 * Ask ABL to come back in recovery (reason 1) or fastboot (reason 2).
 * Same SDAM 0x48 bits 7:1 protocol as Linux nvmem reboot-mode / qcom_reboot.
 * Returns only if the request could not be verified or PSCI reset returned;
 * on return the previous reason byte is restored.
 */
static int reboot_with_reason(struct apid sdam, u8 reason)
{
	u8 old = 0, want, back = 0;
	int changed = 0;

	if (spmi_read8(sdam.apid, SDAM_REBOOT_REASON_OFFSET, &old))
		return -1;
	want = (u8)menu_sdam_reason_byte(old, reason);
	if (spmi_write8(sdam, SDAM_REBOOT_REASON_OFFSET, want))
		return -1;
	changed = 1;
	if (spmi_read8(sdam.apid, SDAM_REBOOT_REASON_OFFSET, &back) || back != want) {
		(void)spmi_write8(sdam, SDAM_REBOOT_REASON_OFFSET, old);
		return -1;
	}
	{
		register u64 x0 __asm__("x0") = PSCI_SYSTEM_RESET;
		__asm__ volatile("smc #0" : "+r"(x0) : : "x1", "x2", "x3", "memory");
	}
	if (changed)
		(void)spmi_write8(sdam, SDAM_REBOOT_REASON_OFFSET, old);
	return -1;
}

static void fb_clean(void)
{
	u64 ctr, line, a;
	__asm__ volatile("mrs %0, ctr_el0" : "=r"(ctr));
	line = 4UL << ((ctr >> 16) & 0xF);
	for (a = FB_BASE; a < FB_BASE + FB_BYTES; a += line)
		__asm__ volatile("dc civac, %0" : : "r"(a) : "memory");
	dsb();
}

/* ---- minimal framebuffer drawing (3048x2032 XRGB/BGRA little-endian) -------- */
#define C_BLACK		0xFF000000u
#define C_WHITE		0xFFFFFFFFu
#define C_TEXT_IDLE	0xFF8A8A8Au
#define C_FOOTER	0xFFA0A0A0u
#define C_TRACK		0xFF3A3A3Au

#define ICON_SIZE	256
#define FRAME_PAD	32
#define FRAME_W		(ICON_SIZE + FRAME_PAD * 2 + 8)
#define FRAME_H		(ICON_SIZE + FRAME_PAD * 2 + 16)
#define FRAME_RADIUS	56
#define FRAME_BW	4
#define COLUMN_SPACING	500
#define ICON_Y		832
#define FRAME_DROP_Y	14
#define FRAME_Y		(ICON_Y - FRAME_PAD + FRAME_DROP_Y)
#define LABEL_BOTTOM_Y	1124

#define FOOTER_BOX_Y	1820
#define FOOTER_BOX_H	60

#define PROGRESS_X	1124
#define PROGRESS_W	800
#define PROGRESS_Y	1740
#define PROGRESS_H	10
#define BOOTING_BOX_Y	1715
#define BOOTING_BOX_H	60

static u32 mix_color(u32 a, u32 b, u32 num, u32 den)
{
	u32 ar = (a >> 16) & 255u, ag = (a >> 8) & 255u, ab = a & 255u;
	u32 br = (b >> 16) & 255u, bg = (b >> 8) & 255u, bb = b & 255u;
	u32 r = (ar * (den - num) + br * num) / den;
	u32 g = (ag * (den - num) + bg * num) / den;
	u32 bl = (ab * (den - num) + bb * num) / den;
	return 0xFF000000u | (r << 16) | (g << 8) | bl;
}

static void fill_span(int y, int x, int w, u32 c)
{
	volatile u32 *p;
	u64 addr;
	int i;

	if (y < 0 || y >= FB_HEIGHT || w <= 0)
		return;
	if (x < 0) {
		w += x;
		x = 0;
	}
	if (x + w > FB_WIDTH)
		w = FB_WIDTH - x;
	if (w <= 0)
		return;
	addr = FB_BASE + (u64)y * FB_STRIDE + (u64)x * 4u;
	p = (volatile u32 *)(unsigned long)addr;
	i = 0;
	if ((addr & 7u) && w > 0) {
		p[0] = c;
		i = 1;
		w--;
	}
	if (w >= 2) {
		volatile u64 *q = (volatile u64 *)(unsigned long)(addr + (u64)i * 4u);
		u64 v = ((u64)c << 32) | (u64)c;
		for (; w >= 2; w -= 2)
			*q++ = v;
		i = (int)(((unsigned long)q - (unsigned long)(FB_BASE + (u64)y * FB_STRIDE + (u64)x * 4u)) >> 2);
	}
	if (w)
		p[i] = c;
}

static void fill_rect(int x, int y, int w, int h, u32 c)
{
	int iy;
	for (iy = 0; iy < h; iy++)
		fill_span(y + iy, x, w, c);
}

static u32 isqrt32(u32 n)
{
	u32 x = 0, bit = 1u << 30;
	while (bit > n)
		bit >>= 2;
	while (bit) {
		if (n >= x + bit) {
			n -= x + bit;
			x = (x >> 1) + bit;
		} else {
			x >>= 1;
		}
		bit >>= 2;
	}
	return x;
}

static int corner_inset(int iy, int h, int r)
{
	int dy;
	if (r <= 0 || iy < 0 || iy >= h)
		return 0;
	if (iy < r)
		dy = r - iy;
	else if (iy >= h - r)
		dy = r - (h - 1 - iy);
	else
		return 0;
	if (dy < 0)
		dy = 0;
	return r - (int)isqrt32((u32)(r * r - dy * dy));
}

static void fill_rounded_rect(int x, int y, int w, int h, int r, u32 c)
{
	int iy, maxr, inset;
	if (w <= 0 || h <= 0)
		return;
	maxr = (w < h ? w : h) / 2;
	if (r > maxr)
		r = maxr;
	for (iy = 0; iy < h; iy++) {
		inset = corner_inset(iy, h, r);
		fill_span(y + iy, x + inset, w - 2 * inset, c);
	}
}

static inline void put_pixel(int x, int y, u32 c)
{
	if ((unsigned)x < (unsigned)FB_WIDTH && (unsigned)y < (unsigned)FB_HEIGHT) {
		u64 addr = FB_BASE + (u64)y * FB_STRIDE + (u64)x * 4u;
		*(volatile u32 *)(unsigned long)addr = c;
	}
}

static void draw_sprite(u32 off, u32 len, int sw, int sh, int dx, int dy, u32 fg, u32 bg)
{
	const volatile u8 *blob = (const volatile u8 *)unxnu_asset_blob;
	u32 i = 0;
	int col = 0, row = 0;

	while (i < len) {
		u8 tok = blob[off + i++];
		u32 alpha = (u32)(tok >> 6);
		u32 run = (u32)(tok & 63u) + 1u;
		u32 c = alpha ? mix_color(bg, fg, alpha, 3) : 0;

		while (run--) {
			if (alpha)
				put_pixel(dx + col, dy + row, c);
			if (++col == sw) {
				col = 0;
				row++;
			}
		}
	}
	(void)sh;
}

static void draw_sprite_centered(u32 off, u32 len, int sw, int sh, int cx, int box_y, int box_h, u32 fg, u32 bg)
{
	int dx = cx - sw / 2;
	int dy = box_y + (box_h - sh) / 2;
	draw_sprite(off, len, sw, sh, dx, dy, fg, bg);
}

/* Generated text sprites are cropped ink + 3 px padding; last ink row = h - 4. */
static void draw_sprite_bottom_centered(u32 off, u32 len, int sw, int sh, int cx, int bottom_y, u32 fg, u32 bg)
{
	int dx = cx - sw / 2;
	int dy = bottom_y - (sh - 4);
	draw_sprite(off, len, sw, sh, dx, dy, fg, bg);
}

static u32 rgb565_expand(u32 v)
{
	u32 r = (v >> 11) & 31u, g = (v >> 5) & 63u, b = v & 31u;
	r = (r << 3) | (r >> 2);
	g = (g << 2) | (g >> 4);
	b = (b << 3) | (b >> 2);
	return 0xFF000000u | (r << 16) | (g << 8) | b;
}

static inline u32 icon_color(u32 pal_off, u32 pal_count, u8 idx)
{
	const volatile u8 *blob = (const volatile u8 *)unxnu_asset_blob;
	u32 i = (idx < pal_count) ? (u32)idx : 0u;
	u32 v = (u32)blob[pal_off + i * 2u] | ((u32)blob[pal_off + i * 2u + 1u] << 8);
	return rgb565_expand(v);
}

static void draw_icon(u32 pal_off, u32 pal_count, u32 data_off, u32 data_len, int dx, int dy)
{
	const volatile u8 *blob = (const volatile u8 *)unxnu_asset_blob;
	u32 i = 0;
	int x = 0, y = 0;

	while (i < data_len && y < ICON_SIZE) {
		u8 ctrl = blob[data_off + i++];
		if (ctrl & 0x80u) {
			u32 run = (u32)(ctrl & 0x7Fu) + 1u;
			u8 idx;
			u32 c;
			if (i >= data_len)
				break;
			idx = blob[data_off + i++];
			c = icon_color(pal_off, pal_count, idx);
			while (run-- && y < ICON_SIZE) {
				put_pixel(dx + x, dy + y, c);
				if (++x == ICON_SIZE) {
					x = 0;
					y++;
				}
			}
		} else {
			u32 lit = (u32)(ctrl & 0x7Fu) + 1u;
			while (lit-- && y < ICON_SIZE && i < data_len) {
				u8 idx = blob[data_off + i++];
				u32 c = icon_color(pal_off, pal_count, idx);
				put_pixel(dx + x, dy + y, c);
				if (++x == ICON_SIZE) {
					x = 0;
					y++;
				}
			}
		}
	}
}

static int column_center(int idx)
{
	return (FB_WIDTH / 2) + (idx - 1) * COLUMN_SPACING;
}

static void draw_icon_only(int idx)
{
	int cx = column_center(idx);
	int ix = cx - ICON_SIZE / 2;
	int iy = ICON_Y;

	if (idx == MENU_ITEM_HYPEROS)
		draw_icon(UNXNU_ICON_HYPEROS_PAL_OFF, UNXNU_ICON_HYPEROS_PAL_COUNT,
			  UNXNU_ICON_HYPEROS_DATA_OFF, UNXNU_ICON_HYPEROS_DATA_LEN, ix, iy);
	else if (idx == MENU_ITEM_UNIXNU)
		draw_icon(UNXNU_ICON_UNIXNU_PAL_OFF, UNXNU_ICON_UNIXNU_PAL_COUNT,
			  UNXNU_ICON_UNIXNU_DATA_OFF, UNXNU_ICON_UNIXNU_DATA_LEN, ix, iy);
	else
		draw_icon(UNXNU_ICON_RECOVERY_PAL_OFF, UNXNU_ICON_RECOVERY_PAL_COUNT,
			  UNXNU_ICON_RECOVERY_DATA_OFF, UNXNU_ICON_RECOVERY_DATA_LEN, ix, iy);
}

static void draw_icon_label(int idx, int active)
{
	int cx = column_center(idx);
	u32 fg = active ? C_WHITE : C_TEXT_IDLE;

	if (idx == MENU_ITEM_HYPEROS)
		draw_sprite_bottom_centered(UNXNU_SPR_HYPEROS_NAME_OFF, UNXNU_SPR_HYPEROS_NAME_LEN,
					    UNXNU_SPR_HYPEROS_NAME_W, UNXNU_SPR_HYPEROS_NAME_H,
					    cx, LABEL_BOTTOM_Y, fg, C_BLACK);
	else if (idx == MENU_ITEM_UNIXNU)
		draw_sprite_bottom_centered(UNXNU_SPR_UNIXNU_NAME_OFF, UNXNU_SPR_UNIXNU_NAME_LEN,
					    UNXNU_SPR_UNIXNU_NAME_W, UNXNU_SPR_UNIXNU_NAME_H,
					    cx, LABEL_BOTTOM_Y, fg, C_BLACK);
	else
		draw_sprite_bottom_centered(UNXNU_SPR_RECOVERY_NAME_OFF, UNXNU_SPR_RECOVERY_NAME_LEN,
					    UNXNU_SPR_RECOVERY_NAME_W, UNXNU_SPR_RECOVERY_NAME_H,
					    cx, LABEL_BOTTOM_Y, fg, C_BLACK);
}

/*
 * Draw only the rounded-rect ring pixels (outer span minus inner span), never
 * filling the whole rectangle. This prevents a flash on live framebuffer
 * scanout while changing selection, and keeps icon pixels untouched.
 */
static void draw_frame_outline(int idx, u32 color)
{
	int cx = column_center(idx);
	int fx = cx - FRAME_W / 2;
	int fy = FRAME_Y;
	int iy;

	for (iy = 0; iy < FRAME_H; iy++) {
		int oi = corner_inset(iy, FRAME_H, FRAME_RADIUS);
		int ol = fx + oi;
		int oright = fx + FRAME_W - oi;

		if (iy >= FRAME_BW && iy < FRAME_H - FRAME_BW) {
			int ii = corner_inset(iy - FRAME_BW, FRAME_H - 2 * FRAME_BW,
					      FRAME_RADIUS - FRAME_BW);
			int il = fx + FRAME_BW + ii;
			int ir = fx + FRAME_W - FRAME_BW - ii;
			if (il > ol)
				fill_span(fy + iy, ol, il - ol, color);
			if (oright > ir)
				fill_span(fy + iy, ir, oright - ir, color);
		} else if (oright > ol) {
			fill_span(fy + iy, ol, oright - ol, color);
		}
	}
}

static void draw_progress(int sel, u32 permille)
{
	int fill_w;
	int r;
	(void)sel;
	if (permille > 1000u)
		permille = 1000u;
	/* No outer box: dark-gray rounded track with a white remaining-time fill. */
	fill_rounded_rect(PROGRESS_X, PROGRESS_Y, PROGRESS_W, PROGRESS_H, PROGRESS_H / 2, C_TRACK);
	fill_w = (int)((u64)PROGRESS_W * permille / 1000u);
	if (fill_w > 0) {
		r = PROGRESS_H / 2;
		if (fill_w < PROGRESS_H)
			r = fill_w / 2;
		fill_rounded_rect(PROGRESS_X, PROGRESS_Y, fill_w, PROGRESS_H, r, C_WHITE);
	}
}

static void ui_draw_scene(int sel, u32 permille)
{
	fill_rect(0, 0, FB_WIDTH, FB_HEIGHT, C_BLACK);
	draw_icon_only(MENU_ITEM_HYPEROS);
	draw_icon_only(MENU_ITEM_UNIXNU);
	draw_icon_only(MENU_ITEM_RECOVERY);
	draw_icon_label(MENU_ITEM_HYPEROS, sel == MENU_ITEM_HYPEROS);
	draw_icon_label(MENU_ITEM_UNIXNU, sel == MENU_ITEM_UNIXNU);
	draw_icon_label(MENU_ITEM_RECOVERY, sel == MENU_ITEM_RECOVERY);
	draw_frame_outline(sel, C_TEXT_IDLE);
	draw_sprite_centered(UNXNU_SPR_FOOTER_OFF, UNXNU_SPR_FOOTER_LEN,
			     UNXNU_SPR_FOOTER_W, UNXNU_SPR_FOOTER_H,
			     FB_WIDTH / 2, FOOTER_BOX_Y, FOOTER_BOX_H, C_FOOTER, C_BLACK);
	draw_progress(sel, permille);
}

static void ui_redraw_cards(int sel)
{
	/* Move only the outline/label colors; icons stay in place. */
	draw_frame_outline(MENU_ITEM_HYPEROS, C_BLACK);
	draw_frame_outline(MENU_ITEM_UNIXNU, C_BLACK);
	draw_frame_outline(MENU_ITEM_RECOVERY, C_BLACK);
	draw_icon_label(MENU_ITEM_HYPEROS, sel == MENU_ITEM_HYPEROS);
	draw_icon_label(MENU_ITEM_UNIXNU, sel == MENU_ITEM_UNIXNU);
	draw_icon_label(MENU_ITEM_RECOVERY, sel == MENU_ITEM_RECOVERY);
	draw_frame_outline(sel, C_TEXT_IDLE);
}

static void ui_hide_progress(void)
{
	fill_rect(PROGRESS_X, PROGRESS_Y, PROGRESS_W, PROGRESS_H, C_BLACK);
}

static void ui_show_booting(void)
{
	int fdx = (FB_WIDTH - UNXNU_SPR_FOOTER_W) / 2;
	int fdy = FOOTER_BOX_Y + (FOOTER_BOX_H - UNXNU_SPR_FOOTER_H) / 2;

	/* Remove the progress bar and key hints, then show Booting... in the bar slot. */
	fill_rect(PROGRESS_X, PROGRESS_Y, PROGRESS_W, PROGRESS_H, C_BLACK);
	fill_rect(fdx, fdy, UNXNU_SPR_FOOTER_W, UNXNU_SPR_FOOTER_H, C_BLACK);
	draw_sprite_centered(UNXNU_SPR_BOOTING_OFF, UNXNU_SPR_BOOTING_LEN,
			     UNXNU_SPR_BOOTING_W, UNXNU_SPR_BOOTING_H,
			     FB_WIDTH / 2, BOOTING_BOX_Y, BOOTING_BOX_H, C_WHITE, C_BLACK);
}

/* ---- graphical menu loop ---------------------------------------------------- */
static int menu_run(int pon, int gpio, int initial_sel)
{
	struct menu_input_state ist;
	u64 freq = tick_freq();
	u64 timeout = freq * MENU_TIMEOUT_SEC;
	u64 deadline;
	u32 raw, pressed, permille, last_permille = 1000;
	int sel = initial_sel;
	int auto_boot = 1;

	/* Dispatcher mode: no pre-UEFI icon menu, the UEFI menu is the UI. */
	if (MENU_TIMEOUT_SEC == 0)
		return initial_sel;

	ui_draw_scene(sel, 1000);
	delay_us(60000);	/* let the panel settle before sampling keys */
	raw = keys_sample(pon, gpio);
	menu_input_reset(&ist, raw);
	deadline = ticks() + timeout;

	for (;;) {
		u64 now, rem;
		delay_us(MENU_POLL_US);
		raw = keys_sample(pon, gpio);
		pressed = menu_input_update(&ist, raw);

		if (pressed & MENU_KEY_POWER)
			break;
		if (pressed & (MENU_KEY_UP | MENU_KEY_DOWN)) {
			/* Any volume press cancels auto-boot permanently for this menu. */
			if (auto_boot) {
				auto_boot = 0;
				ui_hide_progress();
			}
			{
				int next = menu_move(sel, pressed);
				if (next != sel) {
					sel = next;
					ui_redraw_cards(sel);
				}
			}
		}

		if (!auto_boot)
			continue;
		now = ticks();
		if (now >= deadline)
			break;
		rem = deadline - now;
		permille = (u32)((rem * 1000u) / timeout);
		if (permille > 1000u)
			permille = 1000u;
		if (last_permille - permille >= 10u) {
			draw_progress(sel, permille);
			last_permille = permille;
		}
	}
	ui_show_booting();
	delay_us(200000);	/* let Booting... become visible before the jump */
	return sel;
}

/* ---- main ------------------------------------------------------------------- */
static __attribute__((used)) int piano_sel_main(void *fdt, const struct piano_meta *meta, u64 base)
{
	struct apid sdam = { -1, 0 }, pon = { -1, 0 }, gpio = { -1, 0 };
	int can, bootmode_stock, have_uefi, flag_ok, have_ours, once, selected_android;
	u32 k;
	u8 v = 0;

	(void)base;
	can = can_run();
	bootmode_stock = 0;
	if (can)
		bootmode_stock = piano_fdt_has_bootarg((const unsigned char *)fdt, PIANO_FDT_MAX,
						       want_rec, sizeof(want_rec) - 1) ||
				 piano_fdt_has_bootarg((const unsigned char *)fdt, PIANO_FDT_MAX,
						       want_cg, sizeof(want_cg) - 1);
	have_uefi = meta->uefi_offset != 0 && meta->uefi_size != 0;
	if (!can || bootmode_stock || !have_uefi)
		return 0;

	if (!spmi_ok()) {
		fb_clean();
		return 1;
	}
	pon = spmi_find(0x013);
	gpio = spmi_find(0x18D);
	sdam = spmi_find(PIANO_BOOTFLAG_PPID);

	k = keys_held(pon.apid, gpio.apid);
	if (k & MENU_KEY_DOWN)
		(void)reboot_with_reason(sdam, REASON_BOOTLOADER);

	flag_ok = !spmi_read8(sdam.apid, PIANO_BOOTFLAG_OFFSET, &v);
	have_ours = flag_ok && piano_bootflag_ours(v);
	once = have_ours && (v & PIANO_BOOTFLAG_ONCE_MASK);
	if (!have_ours)
		selected_android = 0;
	else if (v & PIANO_BOOTFLAG_ONCE_ANDROID)
		selected_android = 1;
	else if (v & PIANO_BOOTFLAG_ONCE_MACOS)
		selected_android = 0;
	else
		selected_android = piano_bootflag_default_android(v);

	/* Holding Vol-Up at power-on keeps the old blind flip/default shortcut. */
	if (k & MENU_KEY_UP)
		selected_android = !selected_android;

	if (once) {
		unsigned newv = piano_bootflag_encode(v & PIANO_BOOTFLAG_DEFAULT_ANDROID);
		u8 back = 0xFF;
		int wrote = !spmi_write8(sdam, PIANO_BOOTFLAG_OFFSET, (u8)newv) &&
			    !spmi_read8(sdam.apid, PIANO_BOOTFLAG_OFFSET, &back) &&
			    back == (u8)newv;
		if (!wrote) {
			fb_clean();
			return 1;
		}
		if (selected_android)
			return 0;
		fb_clean();
		return 1;
	}

	if (k & MENU_KEY_UP) {
		if (selected_android)
			return 0;
		fb_clean();
		return 1;
	}

	/* Normal boot: show the graphical menu. */
	fb_clean();
	{
		int chosen = menu_run(pon.apid, gpio.apid,
				      selected_android ? MENU_ITEM_HYPEROS : MENU_ITEM_UNIXNU);
		unsigned newv;
		if (chosen == MENU_ITEM_RECOVERY) {
			/* One-shot action: one-shot reason 1 makes ABL enter recovery. */
			fb_clean();
			(void)reboot_with_reason(sdam, REASON_RECOVERY);
			return 0;	/* fallback if reset could not be requested */
		}
		if (menu_persist_value(flag_ok, v, chosen, &newv) && newv != v) {
			u8 back = 0xFF;
			(void)(!spmi_write8(sdam, PIANO_BOOTFLAG_OFFSET, (u8)newv) &&
			       !spmi_read8(sdam.apid, PIANO_BOOTFLAG_OFFSET, &back) &&
			       back == (u8)newv);
		}
		fb_clean();
		return chosen == MENU_ITEM_HYPEROS ? 0 : 1;
	}
}
