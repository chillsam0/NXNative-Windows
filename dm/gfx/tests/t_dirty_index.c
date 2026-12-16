// Regression tests for the double-buffered sorted interval index in nvn_dirty.c:
// 1. Overlapping 4 KB-aligned pools on shared host pages + >32 overlapping pools (stack-buffer fallback).
// 2. Canonical lowest-slot selection in find_span (nvn_dirty_span) across slot reuse and overlap.
// 3. Concurrent add/remove churn during write faults, host pre-writes, open/close, GPU writes, and lookups.
// 4. High-pool-count (4,500+ live pools) lookup, fault, pre-write, open/close, GPU write, and removal correctness.
#include "../nvn/nvn_dirty.h"
#include "../../host/dm.h"
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

module_t *g_mod;
int g_nmod;
module_t *module_of(const void *p) { (void)p; return NULL; }
void crash_install(void);

static int g_fail;
#define EXPECT(name, want, got) do { \
    long long want_ = (long long)(want), got_ = (long long)(got); \
    if (want_ != got_) { printf("FAIL %-58s expected %-4lld got %-4lld\n", name, want_, got_); g_fail++; } \
} while (0)

enum { GUEST_PG = 4096 };

// 1. Shared 16 KB host pages (when pg > 4 KB) and >32 overlapping pools (overflow fallback)
static void test_shared_pages_and_overflow(size_t pg) {
    // 1a. Adjacent 4 KB-aligned pools sharing a 16 KB host page (up to 4 pools on one host page)
    if (pg >= 4 * GUEST_PG) {
        uint8_t *blk = mmap(NULL, 2 * pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
        if (blk == MAP_FAILED) { perror("mmap"); exit(2); }
        uint8_t *p[4] = { blk, blk + GUEST_PG, blk + 2 * GUEST_PG, blk + 3 * GUEST_PG };
        for (int i = 0; i < 4; i++) nvn_dirty_add_range(p[i], GUEST_PG);
        const void *sp0 = nvn_dirty_span(p[0], GUEST_PG);
        for (int i = 0; i < 4; i++) {
            EXPECT("shared host page: all 4 sub-pools resolve to canonical lowest slot", 1,
                   nvn_dirty_span(p[i], GUEST_PG) == sp0);
        }
        uint64_t stamp = nvn_dirty_now();
        nvn_dirty_protect(p[3], GUEST_PG);
        EXPECT("shared host page: clean after protect", 0, nvn_dirty_since(p[0], GUEST_PG, stamp));
        ((volatile uint8_t *)p[2])[0] = 0xab;   // faults on shared host page
        for (int i = 0; i < 4; i++) {
            EXPECT("shared host page: fault dirties every overlapping pool", 1,
                   nvn_dirty_since(p[i], GUEST_PG, stamp));
        }
        stamp = nvn_dirty_now();
        nvn_dirty_protect(p[0], pg);
        dm_guest_write_prepare(p[1], 64);
        p[1][0] = 0xcd;
        for (int i = 0; i < 4; i++) {
            EXPECT("shared host page: prep_write dirties every overlapping pool", 1,
                   nvn_dirty_since(p[i], GUEST_PG, stamp));
        }
        for (int i = 0; i < 4; i++) nvn_dirty_remove_range(p[i]);
        munmap(blk, 2 * pg);
    }

    // 1b. >32 overlapping pools on the same pages to exercise IDX_STACK_CAP overflow fallback
    enum { NOV = 40 };
    uint8_t *ov = mmap(NULL, 2 * pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (ov == MAP_FAILED) { perror("mmap"); exit(2); }
    uint8_t *ptrs[NOV];
    for (int i = 0; i < NOV; i++) {
        ptrs[i] = ov + (size_t)i * 16;   // distinct mem addresses, all rounded to [ov, ov + pg)
        nvn_dirty_add_range(ptrs[i], pg);
    }
    uint64_t stamp = nvn_dirty_now();
    nvn_dirty_protect(ov, pg);
    ((volatile uint8_t *)ov)[8] = 0x77;   // write fault must release ALL 40 overlapping ranges
    for (int i = 0; i < NOV; i++) {
        EXPECT("overflow (>32) fault dirties all overlapping pools", 1, nvn_dirty_since(ptrs[i], 16, stamp));
    }
    stamp = nvn_dirty_now();
    nvn_dirty_protect(ov, pg);
    dm_guest_write_prepare(ov + 32, 32);
    ov[32] = 0x88;
    for (int i = 0; i < NOV; i++) {
        EXPECT("overflow (>32) prep_write dirties all overlapping pools", 1, nvn_dirty_since(ptrs[i], 16, stamp));
    }
    char desc[256];
    nvn_dirty_describe(ov, NULL, desc, sizeof desc);
    EXPECT("overflow (>32) describe succeeds", 1, strstr(desc, "slot ") != NULL);
    for (int i = 0; i < NOV; i++) nvn_dirty_remove_range(ptrs[i]);
    munmap(ov, 2 * pg);
}

// 2. Canonical lowest-slot selection in find_span (nvn_dirty_span)
static void test_canonical_lowest_slot(size_t pg) {
    uint8_t *blk = mmap(NULL, 6 * pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (blk == MAP_FAILED) { perror("mmap"); exit(2); }

    // Allocate 3 slots: slot A (higher base), slot B (lower base), slot C (middle)
    uint8_t *pa = blk + 2 * pg;
    uint8_t *pb = blk;
    uint8_t *pc = blk + pg;
    nvn_dirty_add_range(pa, 3 * pg);   // lowest slot
    const void *sa = nvn_dirty_span(pa, 2 * pg);
    nvn_dirty_add_range(pb, 5 * pg);   // higher slot, strictly lower base & wider span
    const void *sb = nvn_dirty_span(pb, pg);
    nvn_dirty_add_range(pc, 4 * pg);   // highest slot
    EXPECT("canonical: distinct descriptors", 1, sa != NULL && sb != NULL && sa != sb);
    // For [pa, pa + 2*pg), all three ranges contain it; lowest slot (sa) must win despite pb having smaller base
    EXPECT("canonical: lowest slot wins over smaller-base range", 1, nvn_dirty_span(pa, 2 * pg) == sa);
    // For [pc, pc + pg), pb and pc contain it; pb has lower slot than pc
    EXPECT("canonical: lower slot wins between pb and pc", 1, nvn_dirty_span(pc, pg) == sb);

    // Retire sa, reuse its slot for a new range covering [pc, pc + 2*pg)
    nvn_dirty_remove_range(pa);
    EXPECT("canonical: after removing sa, pb wins on pa", 1, nvn_dirty_span(pa, 2 * pg) == sb);
    uint8_t *pd = blk + pg + 64;   // distinct mem, rounds to [blk + pg, blk + 4*pg)
    nvn_dirty_add_range(pd, 2 * pg);   // reuses sa's lower slot
    EXPECT("canonical: reused lowest slot wins over pb and pc", 1, nvn_dirty_span(pd, pg) == sa);

    nvn_dirty_remove_range(pd);
    nvn_dirty_remove_range(pb);
    nvn_dirty_remove_range(pc);
    munmap(blk, 6 * pg);
}

// 3. Concurrent add/remove churn during faults, pre-writes, open/close, GPU writes, and lookups
enum { CHURN_PAGES = 128, CHURN_LIVE = 48 };
static uint8_t *g_arena;
static size_t g_pg;
static _Atomic int g_stop;

static uint32_t xorshift32(uint32_t *s) { *s ^= *s << 13; *s ^= *s >> 17; *s ^= *s << 5; return *s; }

static void *churn_thread(void *arg) {
    int rounds = (int)(intptr_t)arg;
    uint32_t s = 0x13579bdf;
    uint8_t *live[CHURN_LIVE] = {0};
    for (int k = 0; k < rounds; k++) {
        int j = k % CHURN_LIVE;
        if (live[j]) { nvn_dirty_remove_range(live[j]); live[j] = NULL; }
        size_t first = xorshift32(&s) % (CHURN_PAGES - 8);
        size_t pages = 1 + (xorshift32(&s) % 8);
        size_t sub = (xorshift32(&s) % 4) * (g_pg >= 4 * GUEST_PG ? GUEST_PG : 0);
        uint8_t *addr = g_arena + first * g_pg + sub;
        size_t len = pages * g_pg - sub;
        // Avoid duplicate exact mem pointer in live[]
        int dup = 0;
        for (int m = 0; m < CHURN_LIVE; m++) if (live[m] == addr) { dup = 1; break; }
        if (dup) continue;
        live[j] = addr;
        nvn_dirty_add_range(addr, len);
        nvn_dirty_protect(addr, len);
        if ((k & 7) == 0) {
            nvn_dirty_gpu_written((uintptr_t)addr, g_pg);
        }
    }
    for (int j = 0; j < CHURN_LIVE; j++) if (live[j]) nvn_dirty_remove_range(live[j]);
    atomic_store(&g_stop, 1);
    return NULL;
}

static void *fault_worker(void *arg) {
    uint32_t s = (uint32_t)(intptr_t)arg;
    while (!atomic_load(&g_stop)) {
        size_t pg_idx = (xorshift32(&s) % (CHURN_PAGES / 2)) * 2;
        size_t off = pg_idx * g_pg + (xorshift32(&s) % g_pg);
        ((volatile uint8_t *)g_arena)[off] = (uint8_t)s;
    }
    return NULL;
}

static void *prep_worker(void *arg) {
    uint32_t s = (uint32_t)(intptr_t)arg;
    while (!atomic_load(&g_stop)) {
        size_t pg_idx = (xorshift32(&s) % (CHURN_PAGES / 2)) * 2 + 1;
        size_t off = pg_idx * g_pg;
        size_t len = 1 + (xorshift32(&s) % g_pg);
        dm_guest_write_prepare(g_arena + off, len);
        memset(g_arena + off, (int)(s & 0xff), len);
    }
    return NULL;
}

static void *lookup_worker(void *arg) {
    uint32_t s = (uint32_t)(intptr_t)arg;
    const void *span = NULL;
    while (!atomic_load(&g_stop)) {
        size_t off = xorshift32(&s) % ((CHURN_PAGES - 1) * g_pg);
        (void)nvn_dirty_since_cached(&span, g_arena + off, g_pg, nvn_dirty_now() / 2);
        (void)nvn_dirty_tracked(g_arena + off, g_pg);
    }
    return NULL;
}

static void test_concurrent_churn(size_t pg, int rounds) {
    g_pg = pg;
    atomic_store(&g_stop, 0);
    g_arena = mmap(NULL, CHURN_PAGES * pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (g_arena == MAP_FAILED) { perror("mmap"); exit(2); }
    pthread_t tc, tw[4];
    pthread_create(&tw[0], NULL, fault_worker, (void *)(intptr_t)0x11111111);
    pthread_create(&tw[1], NULL, prep_worker, (void *)(intptr_t)0x22222222);
    pthread_create(&tw[2], NULL, lookup_worker, (void *)(intptr_t)0x33333333);
    pthread_create(&tw[3], NULL, lookup_worker, (void *)(intptr_t)0x44444444);
    pthread_create(&tc, NULL, churn_thread, (void *)(intptr_t)rounds);
    pthread_join(tc, NULL);
    for (int i = 0; i < 4; i++) pthread_join(tw[i], NULL);
    for (size_t o = 0; o < CHURN_PAGES * pg; o += pg) g_arena[o] = 1;
    int live = -1, peak = 0, cap = 0;
    nvn_dirty_stat(&live, &peak, &cap);
    EXPECT("concurrent churn: zero pools left live", 0, live);
    munmap(g_arena, CHURN_PAGES * pg);
}

// 4. High-pool-count (4,500+ pools) lookup, fault, pre-write, open/close, GPU write, and removal correctness
static void test_high_pool_count(size_t pg) {
    enum { NPOOLS = 4500 };
    // Reserve one large contiguous arena of NPOOLS * 2 * pg (1 page per pool + 1 gap page so pools are disjoint)
    size_t stride = 2 * pg;
    uint8_t *arena = mmap(NULL, (size_t)NPOOLS * stride, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (arena == MAP_FAILED) { perror("mmap"); exit(2); }

    // Register pools in scrambled order (coprime step) so binary-search insertion is exercised thoroughly
    int order[NPOOLS];
    for (int i = 0; i < NPOOLS; i++) order[i] = (i * 1777) % NPOOLS;
    for (int i = 0; i < NPOOLS; i++) {
        nvn_dirty_add_range(arena + (size_t)order[i] * stride, pg);
    }
    int live = 0, peak = 0, cap = 0;
    nvn_dirty_stat(&live, &peak, &cap);
    EXPECT("high pool count: 4500 pools live", NPOOLS, live);

    // Check lookups, gaps, protect, fault, prep_write, open/close, and gpu_written across samples
    int samples[] = { 0, 1, 7, 1023, 2048, 4005, 4299, NPOOLS - 1 };
    for (size_t s = 0; s < sizeof samples / sizeof samples[0]; s++) {
        uint8_t *p = arena + (size_t)samples[s] * stride;
        uint8_t *gap = p + pg;
        EXPECT("high pool count: pool tracked", 1, nvn_dirty_tracked(p, pg));
        EXPECT("high pool count: gap untracked", 0, nvn_dirty_tracked(gap, pg));
        uint64_t st = nvn_dirty_now();
        nvn_dirty_protect(p, pg);
        EXPECT("high pool count: clean after protect", 0, nvn_dirty_since(p, pg, st));
        ((volatile uint8_t *)p)[0] = 0x3c;
        EXPECT("high pool count: direct fault marks dirty", 1, nvn_dirty_since(p, pg, st));
        st = nvn_dirty_now();
        nvn_dirty_protect(p, pg);
        dm_guest_write_prepare(p, 64);
        p[1] = 0x5a;
        EXPECT("high pool count: prep_write marks dirty", 1, nvn_dirty_since(p, pg, st));
        st = nvn_dirty_now();
        nvn_dirty_protect(p, pg);
        nvn_dirty_gpu_written((uintptr_t)p, 32);
        EXPECT("high pool count: gpu_written marks dirty", 1, nvn_dirty_since(p, pg, st));
        st = nvn_dirty_now();
        nvn_dirty_open(p, pg);
        p[2] = 0x99;
        nvn_dirty_close();
        EXPECT("high pool count: open/close sees modification", 1, nvn_dirty_since(p, pg, st));
    }

    // Remove every even pool, verify odd pools still tracked and even pools untracked
    for (int i = 0; i < NPOOLS; i += 2) {
        nvn_dirty_remove_range(arena + (size_t)i * stride);
    }
    nvn_dirty_stat(&live, &peak, &cap);
    EXPECT("high pool count: half removed leaves 2250 live", NPOOLS / 2, live);
    for (int i = 0; i < NPOOLS; i += 150) {
        EXPECT("high pool count: removed even pool untracked", 0, nvn_dirty_tracked(arena + (size_t)i * stride, pg));
        EXPECT("high pool count: surviving odd pool tracked", 1, nvn_dirty_tracked(arena + (size_t)(i + 1) * stride, pg));
    }

    // Remove remaining odd pools
    for (int i = 1; i < NPOOLS; i += 2) {
        nvn_dirty_remove_range(arena + (size_t)i * stride);
    }
    nvn_dirty_stat(&live, &peak, &cap);
    EXPECT("high pool count: all removed leaves 0 live", 0, live);
    munmap(arena, (size_t)NPOOLS * stride);
}

int main(int argc, char **argv) {
    crash_install();
    alarm(60);
    int rounds = argc > 1 ? atoi(argv[1]) : 4000;
    size_t pg = (size_t)getpagesize();
    test_shared_pages_and_overflow(pg);
    test_canonical_lowest_slot(pg);
    test_concurrent_churn(pg, rounds);
    test_high_pool_count(pg);
    printf("t_dirty_index: %s (%d failed)\n", g_fail ? "FAILED" : "all passed", g_fail);
    return g_fail != 0;
}
