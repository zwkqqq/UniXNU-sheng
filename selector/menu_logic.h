/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * Pure C99 menu input/debounce/selection policy. Shared by the bare-metal
 * selector and host tests. No library calls.
 */
#ifndef UNXNU_MENU_LOGIC_H
#define UNXNU_MENU_LOGIC_H

#include "bootflag.h"

#define MENU_ITEM_HYPEROS	0
#define MENU_ITEM_UNIXNU	1
#define MENU_ITEM_RECOVERY	2
#define MENU_ITEM_COUNT		3

#define MENU_KEY_UP		0x1u
#define MENU_KEY_DOWN		0x2u
#define MENU_KEY_POWER		0x4u

/* SDAM 0x48 restart-reason cell layout: bit 0 preserved, reason in bits 7:1. */
static inline unsigned menu_sdam_reason_byte(unsigned old, unsigned reason)
{
	return (old & 1u) | ((reason & 0x7Fu) << 1);
}

struct menu_input_state {
	unsigned last_raw;
	unsigned stable;
	unsigned samples;
	int armed;
};

static inline void menu_input_reset(struct menu_input_state *s, unsigned raw)
{
	s->last_raw = raw;
	s->stable = raw;
	s->samples = 0;
	s->armed = 0;
}

/*
 * Update the debouncer with one raw key sample. A key must be stable for
 * three polls (two unchanged repeats after a transition) before it matters.
 * Input stays disarmed until every key is released, so a key held from
 * power-on (or used to power on) neither navigates nor confirms by itself.
 * Returns newly pressed key bits (rising edges only).
 */
static inline unsigned menu_input_update(struct menu_input_state *s, unsigned raw)
{
	unsigned pressed;

	if (raw != s->last_raw) {
		s->last_raw = raw;
		s->samples = 0;
	} else if (s->samples < 3) {
		s->samples++;
	}
	if (s->samples < 2)
		return 0;
	if (!s->armed) {
		if (raw == 0) {
			s->armed = 1;
			s->stable = 0;
		}
		return 0;
	}
	pressed = raw & ~s->stable;
	s->stable = raw;
	return pressed;
}

static inline int menu_move(int selection, unsigned pressed)
{
	int up = (pressed & MENU_KEY_UP) != 0;
	int down = (pressed & MENU_KEY_DOWN) != 0;

	if (up == down)
		return selection;
	if (up)
		return (selection + MENU_ITEM_COUNT - 1) % MENU_ITEM_COUNT;
	return (selection + 1) % MENU_ITEM_COUNT;
}

static inline int menu_default_selection(int flag_ok, unsigned flag)
{
	if (flag_ok && piano_bootflag_ours(flag) && piano_bootflag_default_android(flag))
		return MENU_ITEM_HYPEROS;
	return MENU_ITEM_UNIXNU;
}

/*
 * Value to persist when the menu boots `selection`. Only writes over an owned
 * flag; foreign/unreadable bytes are never overwritten. Returns 1 and stores
 * the value in *out when persistence is allowed.
 */
static inline int menu_persist_value(int flag_ok, unsigned flag, int selection, unsigned *out)
{
	if (!flag_ok || !piano_bootflag_ours(flag))
		return 0;
	if (selection == MENU_ITEM_HYPEROS)
		*out = piano_bootflag_encode(PIANO_BOOTFLAG_DEFAULT_ANDROID);
	else if (selection == MENU_ITEM_UNIXNU)
		*out = piano_bootflag_encode(0u);
	else
		return 0;	/* Recovery is a one-shot action, not a default OS */
	return 1;
}

#endif
