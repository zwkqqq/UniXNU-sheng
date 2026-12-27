/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * Android/HyperOS boot flag in SPMI SDAM (PPID 0x071, SID 0, offset 0x49).
 * This file is preserved from the piano/sheng pre-UEFI selector contract so
 * UniXNU/sheng, UEFI, and Android writers keep a single flag state machine.
 *
 *   0x00              factory baseline: default UniXNU (macOS), no one-shot
 *   0xA0 | bits       ours: bit 0 ONCE_ANDROID, bit 1 ONCE_MACOS,
 *                     bit 2 DEFAULT_ANDROID, bit 3 must be 0, and at most one
 *                     ONCE bit may be set
 *   anything else     not ours: never written; selector fails safe to UniXNU
 *
 * A writer only writes over 0x00 or one of our values. The selector consumes
 * a ONCE bit (clears it, reads it back) before jumping.
 */
#ifndef PIANO_BOOTFLAG_H
#define PIANO_BOOTFLAG_H

#define PIANO_BOOTFLAG_PPID		0x071u	/* SID 0, SDAM 0x7100 */
#define PIANO_BOOTFLAG_OFFSET		0x49u
#define PIANO_BOOTFLAG_MAGIC		0xA0u
#define PIANO_BOOTFLAG_MAGIC_MASK	0xF8u	/* magic nibble + reserved bit 3 */
#define PIANO_BOOTFLAG_ONCE_ANDROID	0x01u
#define PIANO_BOOTFLAG_ONCE_MACOS	0x02u
#define PIANO_BOOTFLAG_DEFAULT_ANDROID	0x04u
#define PIANO_BOOTFLAG_ONCE_MASK	0x03u

/* What starts. */
enum piano_target {
	PIANO_TARGET_STOCK = 0,		/* stock kernel, ABL's own path */
	PIANO_TARGET_ANDROID = 1,	/* stock kernel because flag/key asked */
	PIANO_TARGET_MACOS = 2,		/* UEFI payload (BootShim + FD + payload) */
	PIANO_TARGET_FASTBOOT = 3	/* ABL fastboot via PSCI reset */
};

/* 1 when the byte is ours (or the 0x00 baseline), 0 when another writer owns it. */
static inline int piano_bootflag_ours(unsigned v)
{
	if (v == 0)
		return 1;
	if ((v & PIANO_BOOTFLAG_MAGIC_MASK) != PIANO_BOOTFLAG_MAGIC)
		return 0;
	return (v & PIANO_BOOTFLAG_ONCE_MASK) != PIANO_BOOTFLAG_ONCE_MASK;
}

/* The stored form of a set of bits: 0x00 when nothing is set. */
static inline unsigned piano_bootflag_encode(unsigned bits)
{
	bits &= PIANO_BOOTFLAG_ONCE_MASK | PIANO_BOOTFLAG_DEFAULT_ANDROID;
	return bits ? (PIANO_BOOTFLAG_MAGIC | bits) : 0u;
}

static inline int piano_bootflag_default_android(unsigned v)
{
	return piano_bootflag_ours(v) && (v & PIANO_BOOTFLAG_DEFAULT_ANDROID);
}

/* Requests of the writers (UEFI menu, sysctl, Android module). */
enum piano_bootflag_req {
	PIANO_REQ_ONCE_ANDROID = 1,
	PIANO_REQ_ONCE_MACOS = 2,
	PIANO_REQ_ONCE_CLEAR = 3,
	PIANO_REQ_DEFAULT_ANDROID = 4,
	PIANO_REQ_DEFAULT_MACOS = 5,
	PIANO_REQ_RESET = 6
};

static inline int piano_bootflag_apply(unsigned old, int req, unsigned *out)
{
	unsigned bits;

	if (!piano_bootflag_ours(old))
		return -1;
	bits = old ? (old & (PIANO_BOOTFLAG_ONCE_MASK | PIANO_BOOTFLAG_DEFAULT_ANDROID)) : 0u;
	switch (req) {
	case PIANO_REQ_ONCE_ANDROID:
		bits = (bits & ~PIANO_BOOTFLAG_ONCE_MASK) | PIANO_BOOTFLAG_ONCE_ANDROID;
		break;
	case PIANO_REQ_ONCE_MACOS:
		bits = (bits & ~PIANO_BOOTFLAG_ONCE_MASK) | PIANO_BOOTFLAG_ONCE_MACOS;
		break;
	case PIANO_REQ_ONCE_CLEAR:
		bits &= ~PIANO_BOOTFLAG_ONCE_MASK;
		break;
	case PIANO_REQ_DEFAULT_ANDROID:
		bits |= PIANO_BOOTFLAG_DEFAULT_ANDROID;
		break;
	case PIANO_REQ_DEFAULT_MACOS:
		bits &= ~PIANO_BOOTFLAG_DEFAULT_ANDROID;
		break;
	case PIANO_REQ_RESET:
		bits = 0;
		break;
	default:
		return -1;
	}
	*out = piano_bootflag_encode(bits);
	return 0;
}

/* Inputs/decision retained for host contract tests and writer compatibility. */
struct piano_sel_in {
	int can_run;
	int bootmode_stock;
	int have_uefi;
	int key_down;
	int key_up;
	int flag_ok;
	unsigned flag;
};

struct piano_sel_out {
	enum piano_target target;
	int write_flag;
	unsigned new_flag;
	enum piano_target if_write_fails;
};

static inline struct piano_sel_out piano_select(const struct piano_sel_in *in)
{
	struct piano_sel_out o;
	unsigned v = in->flag;
	int android;

	o.target = PIANO_TARGET_MACOS;
	o.write_flag = 0;
	o.new_flag = 0;
	o.if_write_fails = PIANO_TARGET_MACOS;
	if (!in->can_run || in->bootmode_stock || !in->have_uefi) {
		o.target = PIANO_TARGET_STOCK;
		return o;
	}
	if (in->key_down) {
		o.target = PIANO_TARGET_FASTBOOT;
		return o;
	}
	if (!in->flag_ok || !piano_bootflag_ours(v)) {
		o.target = in->key_up ? PIANO_TARGET_ANDROID : PIANO_TARGET_MACOS;
		return o;
	}
	if (v & PIANO_BOOTFLAG_ONCE_ANDROID)
		android = 1;
	else if (v & PIANO_BOOTFLAG_ONCE_MACOS)
		android = 0;
	else
		android = (v & PIANO_BOOTFLAG_DEFAULT_ANDROID) != 0;
	if (in->key_up)
		android = !android;
	o.target = android ? PIANO_TARGET_ANDROID : PIANO_TARGET_MACOS;
	if (v && (v & PIANO_BOOTFLAG_ONCE_MASK)) {
		o.write_flag = 1;
		o.new_flag = piano_bootflag_encode(v & PIANO_BOOTFLAG_DEFAULT_ANDROID);
	}
	return o;
}

#endif
