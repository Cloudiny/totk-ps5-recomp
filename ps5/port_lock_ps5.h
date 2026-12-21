/*
 * totk-ps5-recomp — Single-word RW lock logic shared between PS5 (_umtx_op) and host futex tests.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Originally contributed by @ItxFilas (dkb-ps5-recomp PR #25); hardened for PS5 startup lock-freeze safety.
 *
 * Includers must define before including this header:
 *   PORT_LK_WAIT(addr, val)    — block while *(addr) == (val)
 *   PORT_LK_WAKE(addr, count)  — wake up to (count) waiters (INT_MAX for all)
 *   PORT_LK_PAUSE()            — CPU spin-wait hint
 */
#pragma once

#include <limits.h>
#include <stdint.h>

typedef volatile uint32_t __attribute__((__may_alias__)) port_u32_v;

#define PORT_LK_W 0x80000000u
#define PORT_LK_S 0x40000000u
#define PORT_LK_R 0x3fffffffu
#define PORT_LK_SPINS 64

static inline void port_lk_sleep(port_u32_v *w, uint32_t seen) {
    if ((seen & PORT_LK_S) == 0u &&
        !__atomic_compare_exchange_n(w, &seen, seen | PORT_LK_S, 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) {
        return;
    }
    PORT_LK_WAIT(w, seen | PORT_LK_S);
}

static inline int port_lk_trylock(port_u32_v *w) {
    uint32_t s = __atomic_load_n(w, __ATOMIC_RELAXED);
    while ((s & (PORT_LK_W | PORT_LK_R)) == 0u) {
        if (__atomic_compare_exchange_n(w, &s, s | PORT_LK_W, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
            return 1;
        }
    }
    return 0;
}

static inline void port_lk_lock(port_u32_v *w, int wake_one) {
    int slept = 0;
    for (int spin = 0;; ++spin) {
        uint32_t s = __atomic_load_n(w, __ATOMIC_RELAXED);
        if ((s & (PORT_LK_W | PORT_LK_R)) == 0u) {
            uint32_t next = s | PORT_LK_W | ((wake_one && slept) ? PORT_LK_S : 0u);
            if (__atomic_compare_exchange_n(w, &s, next, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
                return;
            }
            continue;
        }
        if (spin < PORT_LK_SPINS) {
            PORT_LK_PAUSE();
        } else {
            port_lk_sleep(w, s);
            slept = 1;
        }
    }
}

static inline void port_lk_unlock(port_u32_v *w, int wake_one) {
    if (wake_one) {
        uint32_t s = __atomic_fetch_and(w, ~(PORT_LK_W | PORT_LK_S), __ATOMIC_RELEASE);
        if ((s & PORT_LK_S) != 0u) {
            PORT_LK_WAKE(w, 1);
        }
        return;
    }
    uint32_t s = __atomic_fetch_and(w, ~PORT_LK_W, __ATOMIC_RELEASE);
    if ((s & PORT_LK_S) != 0u) {
        __atomic_fetch_and(w, ~PORT_LK_S, __ATOMIC_RELAXED);
        PORT_LK_WAKE(w, INT_MAX);
    }
}

static inline int port_lk_trylock_shared(port_u32_v *w) {
    uint32_t s = __atomic_load_n(w, __ATOMIC_RELAXED);
    while ((s & (PORT_LK_W | PORT_LK_S)) == 0u && (s & PORT_LK_R) < PORT_LK_R) {
        if (__atomic_compare_exchange_n(w, &s, s + 1u, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
            return 1;
        }
    }
    return 0;
}

static inline void port_lk_lock_shared(port_u32_v *w, int wake_one) {
    int slept = 0;
    for (int spin = 0;; ++spin) {
        uint32_t s = __atomic_load_n(w, __ATOMIC_RELAXED);
        int can_acq = (wake_one && slept) ? ((s & PORT_LK_W) == 0u) : ((s & (PORT_LK_W | PORT_LK_S)) == 0u);
        if (can_acq && (s & PORT_LK_R) < PORT_LK_R) {
            uint32_t next = (s + 1u) | ((wake_one && slept) ? PORT_LK_S : 0u);
            if (__atomic_compare_exchange_n(w, &s, next, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
                return;
            }
            continue;
        }
        if (spin < PORT_LK_SPINS) {
            PORT_LK_PAUSE();
        } else {
            port_lk_sleep(w, s);
            slept = 1;
        }
    }
}

static inline void port_lk_unlock_shared(port_u32_v *w, int wake_one) {
    uint32_t s = __atomic_sub_fetch(w, 1u, __ATOMIC_RELEASE);
    if ((s & PORT_LK_R) == 0u && (s & PORT_LK_S) != 0u) {
        if (wake_one) {
            uint32_t cur = PORT_LK_S;
            if (__atomic_compare_exchange_n(w, &cur, 0u, 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) {
                PORT_LK_WAKE(w, INT_MAX);
            }
        } else {
            __atomic_fetch_and(w, ~PORT_LK_S, __ATOMIC_RELAXED);
            PORT_LK_WAKE(w, INT_MAX);
        }
    }
}
