// Wait-queue hash buckets (dm/host/hle_thread.c):
// - Priority and FIFO (wseq) wake ordering across mutex (0x1A/0x1B), condvar (0x1C/0x1D), and address (0x34/0x35) waits
// - Hash-bucket collision isolation (WAITERS_BIT, condvar key clearing, SignalToAddress type 2 waiter counts)
// - SetThreadPriority (0x0D) reordering already-blocked waiters in kind 1, 2, and 3 buckets
// - SignalProcessWideKey requeue into kind-1 mutex bucket with fresh wseq (equal-priority behind existing lock waiter, higher-priority ahead)
// - Timed wait expiration and g_wait_sync (WaitSynchronization / SignalEvent / CancelSynchronization) isolation
#include "../hle_thread.c"
#include <assert.h>
#include <unistd.h>

static int g_checks, g_fails;
#define CHECK(c, ...) do { g_checks++; int ok_ = (c); if (!ok_) g_fails++; printf("%s ", ok_ ? "✓" : "✗"); printf(__VA_ARGS__); printf("\n"); } while (0)

static thr_t *new_thread(int prio) {
    thr_t *t = calloc(1, sizeof *t); assert(t);
    pthread_cond_init(&t->cv, NULL); pthread_cond_init(&t->pcv, NULL);
    t->started = t->entered = 1; t->prio = prio; t->mask = 7;
    g_lock(); t->handle = h_new(O_THREAD, t); t->all = g_all; g_all = t; g_unlock();
    return t;
}

typedef struct {
    thr_t *t;
    int num;
    uint64_t r[31];
    _Atomic int done;
    _Atomic int wake_order;
    pthread_t pt;
} call_t;

static _Atomic int g_wake_seq;

static void *call_body(void *a) {
    call_t *c = a;
    t_cur_thr = c->t;
    pthread_setspecific(g_keythr, c->t);
    svc_thread(c->num, c->r);
    atomic_store_explicit(&c->wake_order, atomic_fetch_add(&g_wake_seq, 1) + 1, memory_order_release);
    atomic_store_explicit(&c->done, 1, memory_order_release);
    return NULL;
}

static call_t *call_start(thr_t *t, int num, uint64_t x0, uint64_t x1, uint64_t x2, uint64_t x3) {
    call_t *c = calloc(1, sizeof *c); assert(c);
    c->t = t; c->num = num; c->r[0] = x0; c->r[1] = x1; c->r[2] = x2; c->r[3] = x3;
    assert(!pthread_create(&c->pt, NULL, call_body, c));
    return c;
}

static void wait_until_blocked(thr_t *t, int kind) {
    for (int i = 0; i < 2000; i++) {
        g_lock(); int ok = (t->wkind == kind && t->wbucket != NULL); g_unlock();
        if (ok) return;
        usleep(1000);
    }
    assert(!"thread did not enter expected wait kind in time");
}

static void call_join(call_t *c) {
    assert(!pthread_join(c->pt, NULL));
}

// Verify doubly-linked integrity (head, tail, prev, next) and sorted order of a kind 1/2/3 bucket (caller holds G)
static void assert_bucket_valid(int kind, uint64_t key) {
    wait_bucket_t *b = wait_bucket_for(kind, key);
    thr_t *prev = NULL;
    for (thr_t *t = b->head; t; prev = t, t = t->wnext) {
        assert(t->wbucket == b);
        assert(t->wprev == prev);
        assert(t->wkind == kind);
        if (prev) assert(wait_before(prev, t));
    }
    assert(b->tail == prev);
}

// Find two uint32_t slots in pool[] that hash to the same bucket index
static void find_colliding_words(_Atomic uint32_t *pool, int n, int *i_out, int *j_out) {
    for (int i = 0; i < n; i++) {
        unsigned hi = wait_hash((uint64_t)&pool[i]);
        for (int j = i + 1; j < n; j++) {
            if (wait_hash((uint64_t)&pool[j]) == hi) {
                *i_out = i; *j_out = j;
                return;
            }
        }
    }
    assert(!"no hash collision found in pool");
}

static void test_mutex_order_and_collisions(uint32_t owner_h) {
    static _Atomic uint32_t pool[512];
    int ia = 0, ib = 0;
    find_colliding_words(pool, 512, &ia, &ib);
    _Atomic uint32_t *lock_a = &pool[ia], *lock_b = &pool[ib];
    atomic_store(lock_a, owner_h | WAITERS_BIT);
    atomic_store(lock_b, owner_h | WAITERS_BIT);

    // Block one waiter on colliding lock_b (higher priority so it sits ahead of lock_a waiters in the same bucket)
    thr_t *tb = new_thread(20);
    call_t *cb = call_start(tb, 0x1A, owner_h, (uint64_t)lock_b, tb->handle, 0);
    wait_until_blocked(tb, 1);

    // Block 4 waiters on lock_a in order: prio 50, prio 30 (first), prio 40, prio 30 (second)
    int prios[4] = {50, 30, 40, 30};
    thr_t *ta[4];
    call_t *ca[4];
    for (int i = 0; i < 4; i++) {
        ta[i] = new_thread(prios[i]);
        ca[i] = call_start(ta[i], 0x1A, owner_h, (uint64_t)lock_a, ta[i]->handle, 0);
        wait_until_blocked(ta[i], 1);
    }

    g_lock();
    assert_bucket_valid(1, (uint64_t)lock_a);
    g_unlock();

    // Expected wake order for lock_a: ta[1] (30,1st), ta[3] (30,2nd), ta[2] (40), ta[0] (50)
    int expect[4] = {1, 3, 2, 0};
    for (int step = 0; step < 4; step++) {
        int idx = expect[step];
        uint64_t r[31] = {(uint64_t)lock_a};
        svc_thread(0x1B, r);
        call_join(ca[idx]);
        uint32_t want_word = ta[idx]->handle | (step < 3 ? WAITERS_BIT : 0);
        CHECK(ca[idx]->r[0] == 0 && atomic_load(lock_a) == want_word,
              "mutex handoff step %d: woke prio %d (tag %#x), lock_a=%#x (expected %#x)",
              step, prios[idx], ta[idx]->handle, atomic_load(lock_a), want_word);
        free(ca[idx]);
    }

    // Colliding lock_b waiter must still be blocked and unaffected
    g_lock();
    int b_still_waiting = (tb->wkind == 1 && pick(1, (uint64_t)lock_b) == tb);
    assert_bucket_valid(1, (uint64_t)lock_b);
    g_unlock();
    CHECK(b_still_waiting, "colliding mutex waiter on lock_b unaffected by lock_a handoffs");

    uint64_t rb[31] = {(uint64_t)lock_b};
    svc_thread(0x1B, rb);
    call_join(cb);
    CHECK(cb->r[0] == 0 && atomic_load(lock_b) == tb->handle, "colliding mutex lock_b handoff succeeded");
    free(cb);
}

static void test_set_priority_reorders_waiters(uint32_t owner_h) {
    // Kind 1 (mutex): block prio 50 (t0) and prio 30 (t1), then promote t0 -> 20 and demote t1 -> 60
    static _Atomic uint32_t mlock;
    atomic_store(&mlock, owner_h | WAITERS_BIT);
    thr_t *t0 = new_thread(50), *t1 = new_thread(30), *t2 = new_thread(40);
    call_t *c0 = call_start(t0, 0x1A, owner_h, (uint64_t)&mlock, t0->handle, 0); wait_until_blocked(t0, 1);
    call_t *c1 = call_start(t1, 0x1A, owner_h, (uint64_t)&mlock, t1->handle, 0); wait_until_blocked(t1, 1);
    call_t *c2 = call_start(t2, 0x1A, owner_h, (uint64_t)&mlock, t2->handle, 0); wait_until_blocked(t2, 1);

    uint64_t p0[31] = {t0->handle, 20}; assert(svc_thread(0x0D, p0) && !p0[0]);
    uint64_t p1[31] = {t1->handle, 60}; assert(svc_thread(0x0D, p1) && !p1[0]);
    g_lock();
    assert_bucket_valid(1, (uint64_t)&mlock);
    thr_t *first = pick(1, (uint64_t)&mlock);
    g_unlock();
    CHECK(first == t0, "SetThreadPriority reordered blocked mutex waiters (promoted t0 is head)");

    // Expected unlock order: t0 (20), t2 (40), t1 (60)
    thr_t *ord[3] = {t0, t2, t1};
    call_t *cord[3] = {c0, c2, c1};
    for (int i = 0; i < 3; i++) {
        uint64_t u[31] = {(uint64_t)&mlock}; svc_thread(0x1B, u);
        call_join(cord[i]);
        CHECK(atomic_load(&mlock) == (ord[i]->handle | (i < 2 ? WAITERS_BIT : 0)),
              "reordered mutex wake %d got expected thread %#x", i, ord[i]->handle);
        free(cord[i]);
    }

    // Kind 3 (address): block prio 50 (a0) and prio 30 (a1), promote a0 -> 10, wake 1
    static _Atomic uint32_t aword = 7;
    thr_t *a0 = new_thread(50), *a1 = new_thread(30);
    call_t *ca0 = call_start(a0, 0x34, (uint64_t)&aword, 2, 7, (uint64_t)-1); wait_until_blocked(a0, 3);
    call_t *ca1 = call_start(a1, 0x34, (uint64_t)&aword, 2, 7, (uint64_t)-1); wait_until_blocked(a1, 3);
    uint64_t pa[31] = {a0->handle, 10}; assert(svc_thread(0x0D, pa) && !pa[0]);
    g_lock(); assert_bucket_valid(3, (uint64_t)&aword); g_unlock();

    uint64_t s1[31] = {(uint64_t)&aword, 0, 0, 1}; assert(svc_thread(0x35, s1) && !s1[0]);
    call_join(ca0);
    g_lock(); int a1_still = (a1->wkind == 3); g_unlock();
    CHECK(ca0->r[0] == 0 && a1_still, "SetThreadPriority reordered blocked address waiter (a0 woken first, a1 still waiting)");
    free(ca0);
    uint64_t s2[31] = {(uint64_t)&aword, 0, 0, 1}; assert(svc_thread(0x35, s2) && !s2[0]);
    call_join(ca1); free(ca1);
}

static void test_condvar_requeue_and_collisions(uint32_t owner_h) {
    static _Atomic uint32_t key_pool[512];
    static _Atomic uint32_t mutex_word, other_mutex;
    int ia = 0, ib = 0;
    find_colliding_words(key_pool, 512, &ia, &ib);
    _Atomic uint32_t *key_a = &key_pool[ia], *key_b = &key_pool[ib];

    // Put a waiter on colliding key_b
    thr_t *tb = new_thread(25);
    atomic_store(&other_mutex, tb->handle);
    call_t *cb = call_start(tb, 0x1C, (uint64_t)&other_mutex, (uint64_t)key_b, tb->handle, (uint64_t)-1);
    wait_until_blocked(tb, 2);

    // Put two waiters on key_a: cv_eq (prio 40) and cv_hi (prio 30)
    thr_t *cv_eq = new_thread(40), *cv_hi = new_thread(30);
    atomic_store(&mutex_word, cv_eq->handle);
    call_t *c_eq = call_start(cv_eq, 0x1C, (uint64_t)&mutex_word, (uint64_t)key_a, cv_eq->handle, (uint64_t)-1);
    wait_until_blocked(cv_eq, 2);
    atomic_store(&mutex_word, cv_hi->handle);
    call_t *c_hi = call_start(cv_hi, 0x1C, (uint64_t)&mutex_word, (uint64_t)key_a, cv_hi->handle, (uint64_t)-1);
    wait_until_blocked(cv_hi, 2);

    // Now owner_h holds mutex_word, and an existing lock waiter lw (prio 40) is waiting on mutex_word
    atomic_store(&mutex_word, owner_h | WAITERS_BIT);
    thr_t *lw = new_thread(40);
    call_t *c_lw = call_start(lw, 0x1A, owner_h, (uint64_t)&mutex_word, lw->handle, 0);
    wait_until_blocked(lw, 1);

    // SignalProcessWideKey(key_a, 1): wakes cv_hi (prio 30) -> requeues to kind-1 BEFORE lw (prio 40); key_a stays 1
    uint64_t sig1[31] = {(uint64_t)key_a, 1};
    assert(svc_thread(0x1D, sig1) && !sig1[0]);
    g_lock();
    assert_bucket_valid(1, (uint64_t)&mutex_word);
    assert_bucket_valid(2, (uint64_t)key_a);
    int hi_requeued = (cv_hi->wkind == 1 && pick(1, (uint64_t)&mutex_word) == cv_hi);
    int eq_still_cv = (cv_eq->wkind == 2);
    g_unlock();
    CHECK(hi_requeued && eq_still_cv && atomic_load(key_a) == 1,
          "SignalProcessWideKey(1) requeued higher-prio cv_hi ahead of lw and kept key_a=1");

    // SignalProcessWideKey(key_a, 1): requeues cv_eq (prio 40) with fresh wseq AFTER lw (prio 40); key_a clears to 0 (even with colliding key_b!)
    uint64_t sig2[31] = {(uint64_t)key_a, 1};
    assert(svc_thread(0x1D, sig2) && !sig2[0]);
    g_lock();
    assert_bucket_valid(1, (uint64_t)&mutex_word);
    assert_bucket_valid(2, (uint64_t)key_b);
    int b_still_cv = (tb->wkind == 2);
    g_unlock();
    CHECK(atomic_load(key_a) == 0 && b_still_cv && atomic_load(key_b) == 1,
          "SignalProcessWideKey cleared key_a=0 while preserving colliding key_b waiter");

    // Unlock mutex_word 3 times: exact order must be cv_hi (30), lw (40, older wseq), cv_eq (40, newer wseq)
    thr_t *ord[3] = {cv_hi, lw, cv_eq};
    call_t *cord[3] = {c_hi, c_lw, c_eq};
    for (int i = 0; i < 3; i++) {
        uint64_t u[31] = {(uint64_t)&mutex_word}; svc_thread(0x1B, u);
        call_join(cord[i]);
        CHECK(cord[i]->r[0] == 0 && atomic_load(&mutex_word) == (ord[i]->handle | (i < 2 ? WAITERS_BIT : 0)),
              "requeued lock handoff %d woke expected thread %#x", i, ord[i]->handle);
        free(cord[i]);
    }

    // Wake colliding key_b waiter
    uint64_t sigb[31] = {(uint64_t)key_b, 0};
    assert(svc_thread(0x1D, sigb) && !sigb[0]);
    call_join(cb);
    CHECK(cb->r[0] == 0 && atomic_load(key_b) == 0, "colliding key_b waiter woken and key_b cleared");
    free(cb);
}

static void test_signal_to_address_type2_and_timeout(void) {
    static _Atomic uint32_t pool[512];
    int ia = 0, ib = 0;
    find_colliding_words(pool, 512, &ia, &ib);
    _Atomic uint32_t *wa = &pool[ia], *wb = &pool[ib];
    atomic_store(wa, 10);
    atomic_store(wb, 10);

    // Block 2 waiters on colliding wb so bucket is non-empty even when wa has 0 waiters
    thr_t *tb0 = new_thread(40), *tb1 = new_thread(40);
    call_t *cb0 = call_start(tb0, 0x34, (uint64_t)wb, 2, 10, (uint64_t)-1); wait_until_blocked(tb0, 3);
    call_t *cb1 = call_start(tb1, 0x34, (uint64_t)wb, 2, 10, (uint64_t)-1); wait_until_blocked(tb1, 3);

    // SignalToAddress type 2 on wa with 0 waiters on wa -> val + 1 (11), despite 2 waiters on colliding wb
    uint64_t r0[31] = {(uint64_t)wa, 2, 10, 1};
    assert(svc_thread(0x35, r0) && !r0[0]);
    CHECK(atomic_load(wa) == 11, "SignalToAddress type 2 with 0 waiters (colliding bucket non-empty) wrote val+1 (11)");

    // Block 3 waiters on wa (value 11)
    thr_t *ta[3]; call_t *ca[3];
    for (int i = 0; i < 3; i++) {
        ta[i] = new_thread(40 + i);
        ca[i] = call_start(ta[i], 0x34, (uint64_t)wa, 2, 11, (uint64_t)-1);
        wait_until_blocked(ta[i], 3);
    }

    // Wake 1 of 3 (nw > cnt): word stays 11, ta[0] woken
    uint64_t r1[31] = {(uint64_t)wa, 2, 11, 1};
    assert(svc_thread(0x35, r1) && !r1[0]);
    call_join(ca[0]); free(ca[0]);
    CHECK(atomic_load(wa) == 11, "SignalToAddress type 2 with nw=3 > cnt=1 kept word unchanged (11)");

    // Wake all (cnt <= 0) of remaining 2: word becomes 11 - 2 = 9
    uint64_t r2[31] = {(uint64_t)wa, 2, 11, (uint64_t)-1};
    assert(svc_thread(0x35, r2) && !r2[0]);
    call_join(ca[1]); free(ca[1]);
    call_join(ca[2]); free(ca[2]);
    CHECK(atomic_load(wa) == 9, "SignalToAddress type 2 with cnt<=0 and nw=2 wrote val-2 (9)");

    // Timed wait expiration on wb while cb0, cb1 are in the same bucket
    thr_t *tt = new_thread(30);
    call_t *ct = call_start(tt, 0x34, (uint64_t)wb, 2, 10, 5000000);   // 5 ms timeout
    call_join(ct);
    g_lock(); assert_bucket_valid(3, (uint64_t)wb); g_unlock();
    CHECK(ct->r[0] == R_TIMEOUT && !tt->wbucket, "timed WaitForAddress unlinked cleanly on timeout without corrupting bucket");
    free(ct);

    // Wake remaining 2 waiters on wb with cnt=2 (nw <= cnt -> val - 1 = 9)
    uint64_t rb[31] = {(uint64_t)wb, 2, 10, 2};
    assert(svc_thread(0x35, rb) && !rb[0]);
    call_join(cb0); free(cb0);
    call_join(cb1); free(cb1);
    CHECK(atomic_load(wb) == 9, "SignalToAddress type 2 with nw=2 <= cnt=2 wrote val-1 (9)");
}

static void test_sync_wait_isolation(uint32_t owner_h) {
    // Populate kind 1/2/3 buckets while testing g_wait_sync
    static _Atomic uint32_t mlock, aword = 1;
    atomic_store(&mlock, owner_h | WAITERS_BIT);
    thr_t *tm = new_thread(44), *ta = new_thread(44);
    call_t *cm = call_start(tm, 0x1A, owner_h, (uint64_t)&mlock, tm->handle, 0); wait_until_blocked(tm, 1);
    call_t *ca = call_start(ta, 0x34, (uint64_t)&aword, 2, 1, (uint64_t)-1); wait_until_blocked(ta, 3);

    uint64_t ev[31] = {0}; assert(svc_thread(0x45, ev) && !ev[0]);
    uint32_t ev_w = (uint32_t)ev[1], ev_r = (uint32_t)ev[2];
    uint32_t hs[1] = {ev_r};

    thr_t *ts1 = new_thread(44), *ts2 = new_thread(44);
    call_t *cs1 = call_start(ts1, 0x18, 0, (uint64_t)hs, 1, (uint64_t)-1); wait_until_blocked(ts1, 4);
    call_t *cs2 = call_start(ts2, 0x18, 0, (uint64_t)hs, 1, (uint64_t)-1); wait_until_blocked(ts2, 4);

    // Cancel ts1 via CancelSynchronization
    uint64_t can[31] = {ts1->handle}; assert(svc_thread(0x19, can) && !can[0]);
    call_join(cs1);
    CHECK(cs1->r[0] == R_CANCELLED, "CancelSynchronization unlinked ts1 from g_wait_sync");
    free(cs1);

    // SignalEvent wakes ts2 without touching tm or ta
    uint64_t sig[31] = {ev_w}; assert(svc_thread(0x11, sig) && !sig[0]);
    call_join(cs2);
    g_lock();
    int isolated = (g_wait_sync.head == NULL && g_wait_sync.tail == NULL && tm->wkind == 1 && ta->wkind == 3);
    g_unlock();
    CHECK(cs2->r[0] == 0 && isolated, "SignalEvent drained g_wait_sync while leaving mutex/address buckets intact");
    free(cs2);

    // Clean up background waiters and event
    uint64_t u[31] = {(uint64_t)&mlock}; svc_thread(0x1B, u); call_join(cm); free(cm);
    uint64_t sa[31] = {(uint64_t)&aword, 0, 0, 1}; svc_thread(0x35, sa); call_join(ca); free(ca);
    uint64_t cl[31] = {ev_w}; svc_thread(0x16, cl); cl[0] = ev_r; svc_thread(0x16, cl);
}

int main(void) {
    alarm(30);
    uint32_t self = svc_thread_main_init();
    test_mutex_order_and_collisions(self);
    test_set_priority_reorders_waiters(self);
    test_condvar_requeue_and_collisions(self);
    test_signal_to_address_type2_and_timeout();
    test_sync_wait_isolation(self);
    if (g_fails) printf("FAILED: %d/%d\n", g_fails, g_checks);
    else printf("all passed: %d/%d\n", g_checks, g_checks);
    fflush(stdout);
    _exit(g_fails ? 1 : 0);
}
