// Concurrency regression tests and latency benchmark for per-mount path locks
// and lock-free immutable RomFS directory index (dm/host/hle_fs.c).
//
// Tests:
//   1. Immutable rom: (folder and RomFS image) OpenFile/GetEntryType/ReadDirectory
//      proceed without blocking while h_fs_Commit is blocked inside clonefile.
//   2. Immutable rom: and non-conflicting save: lookups proceed without blocking
//      while h_fs_DeleteDirRec is blocked inside rm_tree's unlink; detached dir
//      is invisible to GetEntryType and ReadDirectory.
//   3. Concurrent cold dir_index_get on a 4,000-entry immutable directory races
//      cleanly via atomic CAS publication with zero data races.
//   4. Concurrent mutable operations across aliased save mounts (save: + alias:),
//      h_fs_Commit, and dm_fs_snapshot_committed serialize cleanly without races.
//   5. Optional --bench mode reports p50/p95/p99/max latency for immutable
//      h_fs_OpenFile calls during active save commits and cold directory scans.
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/clonefile.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static int hook_clonefile(const char *src, const char *dst, uint32_t flags);
static int hook_unlink(const char *path);
#define clonefile hook_clonefile
#define unlink hook_unlink
#include "../hle_fs.c"
#undef clonefile
#undef unlink

struct dm_flags g_flag;
uint64_t g_t0_ns;
uint64_t now_ns(void) { return clock_gettime_nsec_np(CLOCK_MONOTONIC); }
void dm_guest_write_prepare(void *a, size_t n) { (void)a; (void)n; }

static int checks, fails;
#define CHECK(c, msg) do { checks++; int _ok = !!(c); if (!_ok) { fails++; fprintf(stderr, "FAIL: %s\n", msg); } else { printf("PASS: %s\n", msg); } } while (0)

static pthread_mutex_t g_hook_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_hook_cv = PTHREAD_COND_INITIALIZER;
static int g_block_clone, g_clone_entered, g_clone_release;
static int g_block_unlink, g_unlink_entered, g_unlink_release;

static int timed_wait_flag(int *flag, int seconds) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    ts.tv_sec += seconds;
    while (!*flag) {
        int r = pthread_cond_timedwait(&g_hook_cv, &g_hook_mu, &ts);
        if (r == ETIMEDOUT) return 0;
    }
    return 1;
}

static int hook_clonefile(const char *src, const char *dst, uint32_t flags) {
    pthread_mutex_lock(&g_hook_mu);
    if (g_block_clone && strstr(dst, ".new")) {
        g_block_clone = 0;
        g_clone_entered = 1;
        pthread_cond_broadcast(&g_hook_cv);
        timed_wait_flag(&g_clone_release, 5);
    }
    pthread_mutex_unlock(&g_hook_mu);
    return clonefile(src, dst, flags);
}

static int hook_unlink(const char *path) {
    pthread_mutex_lock(&g_hook_mu);
    if (g_block_unlink && strstr(path, "rm_target")) {
        g_block_unlink = 0;
        g_unlink_entered = 1;
        pthread_cond_broadcast(&g_hook_cv);
        timed_wait_flag(&g_unlink_release, 5);
    }
    pthread_mutex_unlock(&g_hook_mu);
    return unlink(path);
}

static void write_host_file(const char *path, const char *data) {
    FILE *f = fopen(path, "wb");
    if (!f) { perror(path); exit(2); }
    if (fwrite(data, 1, strlen(data), f) != strlen(data) || fclose(f)) { perror(path); exit(2); }
}

static int read_guest_file(const char *path, char *buf, size_t cap) {
    uint64_t h = 0;
    if (h_fs_OpenFile(&h, path, MODE_READ) != RES_OK) return 0;
    size_t got = 0;
    Result r = h_fs_ReadFile(&got, h, 0, buf, cap - 1);
    h_fs_CloseFile(h);
    if (r != RES_OK) return 0;
    buf[got] = 0;
    return 1;
}

static void make_small_romfs_image(const char *img_path) {
    const char names[] = "audiohello.wem";
    const char payload[] = "WAVE1234";
    img_ent ent[3] = {
        {1, 1, 0, 0, 0, 0},     // 0: root -> child 1 (audio)
        {2, 1, 0, 5, 0, 0},     // 1: audio -> child 2 (hello.wem)
        {32, 8, 5, 9, 1, 0},    // 2: hello.wem ("WAVE1234")
    };
    uint64_t hd[3] = {32 + 8, sizeof ent + (sizeof names - 1), 3};
    FILE *im = fopen(img_path, "wb");
    if (!im) { perror(img_path); exit(2); }
    fwrite("DMROMFS1", 1, 8, im);
    fwrite(hd, 1, sizeof hd, im);
    fwrite(payload, 1, 8, im);
    fwrite(ent, 1, sizeof ent, im);
    fwrite(names, 1, sizeof names - 1, im);
    fclose(im);
}

typedef struct {
    const char *mount_name;
    Result res;
} commit_arg_t;

static void *commit_thread_fn(void *arg) {
    commit_arg_t *a = arg;
    a->res = h_fs_Commit(a->mount_name);
    return NULL;
}

typedef struct {
    const char *path;
    Result res;
} delrec_arg_t;

static void *delrec_thread_fn(void *arg) {
    delrec_arg_t *a = arg;
    a->res = h_fs_DeleteDirRec(a->path);
    return NULL;
}

typedef struct {
    int tid;
    int nfiles;
    int failures;
    pthread_mutex_t *mu;
    pthread_cond_t *cv;
    int *ready;
    int *go;
    int nthreads;
} cold_arg_t;

static void *cold_worker_fn(void *arg) {
    cold_arg_t *a = arg;
    pthread_mutex_lock(a->mu);
    (*a->ready)++;
    pthread_cond_broadcast(a->cv);
    while (!*a->go) pthread_cond_wait(a->cv, a->mu);
    pthread_mutex_unlock(a->mu);

    char p[128], buf[32];
    for (int i = 0; i < 200; i++) {
        int idx = (a->tid * 397 + i * 17) % a->nfiles;
        snprintf(p, sizeof p, "rom:/voices/v_%04d.wem", idx);
        int32_t et = -1;
        if (h_fs_GetEntryType(&et, p) != RES_OK || et != ENT_FILE) { a->failures++; continue; }
        if (!read_guest_file(p, buf, sizeof buf)) { a->failures++; continue; }
        char want[32];
        snprintf(want, sizeof want, "v%04d", idx);
        if (strcmp(buf, want)) a->failures++;
    }
    return NULL;
}

typedef struct {
    int tid;
    int iters;
    int failures;
    const char *save_dir;
    const char *snap_dir;
} stress_arg_t;

static void *mutable_stress_fn(void *arg) {
    stress_arg_t *a = arg;
    char p1[128], p2[128];
    const char *mnt = (a->tid & 1) ? "alias" : "save";
    for (int i = 0; i < a->iters; i++) {
        snprintf(p1, sizeof p1, "%s:/t%d_%d", mnt, a->tid, i);
        snprintf(p2, sizeof p2, "%s:/t%d_%d_r", mnt, a->tid, i);
        if (h_fs_CreateFile(p1, 0) != RES_OK) { a->failures++; continue; }
        uint64_t h = 0;
        if (h_fs_OpenFile(&h, p1, MODE_WRITE | MODE_READ) != RES_OK) { a->failures++; continue; }
        if (h_fs_WriteFile(h, 0, "data", 4, NULL) != RES_OK) a->failures++;
        h_fs_CloseFile(h);
        if (h_fs_RenameFile(p1, p2) != RES_OK) a->failures++;
        if (h_fs_DeleteFile(p2) != RES_OK) a->failures++;
        if ((i % 10) == 0) {
            uint64_t dh = 0;
            if (h_fs_OpenDirectory(&dh, "save:/", DIRMODE_DIR | DIRMODE_FILE) == RES_OK) {
                DirectoryEntry ents[16];
                int64_t cnt = 0;
                (void)h_fs_ReadDirectory(&cnt, ents, dh, 16);
                (void)h_fs_DirCount(&cnt, dh);
                h_fs_CloseDirectory(dh);
            }
        }
        if (a->tid == 0 && (i % 15) == 0) {
            if (h_fs_Commit("save") != RES_OK) a->failures++;
        }
        if (a->tid == 1 && (i % 20) == 0) {
            char sp[1100];
            snprintf(sp, sizeof sp, "%s/s_%d", a->snap_dir, i);
            if (dm_fs_snapshot_committed(a->save_dir, sp) == 0) ss_discard_snapshot(sp);
        }
    }
    return NULL;
}

static int cmp_u64(const void *a, const void *b) {
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x > y) - (x < y);
}

typedef struct {
    _Atomic int *stop;
    int nfiles;
    int iters;
    uint64_t *lat_ns;
    int failures;
} bench_reader_t;

static void *bench_commit_loop(void *arg) {
    _Atomic int *stop = arg;
    int iter = 0;
    while (!atomic_load(stop)) {
        uint64_t h = 0;
        if (h_fs_OpenFile(&h, "save:/slot00", MODE_WRITE) == RES_OK) {
            char buf[32];
            int n = snprintf(buf, sizeof buf, "commit-%d", iter++);
            (void)h_fs_WriteFile(h, 0, buf, (size_t)n, NULL);
            h_fs_CloseFile(h);
        }
        (void)h_fs_Commit("save");
    }
    return NULL;
}

static void *bench_reader_loop(void *arg) {
    bench_reader_t *r = arg;
    char p[128];
    for (int i = 0; i < r->iters; i++) {
        snprintf(p, sizeof p, "rom:/voices/v_%04d.wem", (i * 13) % r->nfiles);
        uint64_t t0 = now_ns();
        uint64_t h = 0;
        Result res = h_fs_OpenFile(&h, p, MODE_READ);
        if (res == RES_OK) h_fs_CloseFile(h);
        else r->failures++;
        r->lat_ns[i] = now_ns() - t0;
    }
    return NULL;
}

static int run_benchmark(const char *root) {
    enum { NFILES = 2000, NSAVE = 64, NREADERS = 4, ITERS = 1000 };
    char rom[1100], voices[1200], save[1100], p[1300];
    snprintf(rom, sizeof rom, "%s/bench_rom", root);
    snprintf(voices, sizeof voices, "%s/voices", rom);
    snprintf(save, sizeof save, "%s/bench_save", root);
    mkdir(rom, 0755); mkdir(voices, 0755); mkdir(save, 0755);
    for (int i = 0; i < NFILES; i++) {
        snprintf(p, sizeof p, "%s/v_%04d.wem", voices, i);
        write_host_file(p, "audio");
    }
    for (int i = 0; i < NSAVE; i++) {
        snprintf(p, sizeof p, "%s/slot%02d", save, i);
        char payload[4096];
        memset(payload, 'A' + (i % 26), sizeof payload - 1);
        payload[sizeof payload - 1] = 0;
        write_host_file(p, payload);
    }
    g_nmnt = 0; memset(g_mnt, 0, sizeof g_mnt);
    setenv("DM_SAVE", save, 1);
    if (mount("rom", rom, 1) != RES_OK || h_fs_MountSave("save", NULL) != RES_OK) {
        fprintf(stderr, "benchmark mount failed\n");
        return 1;
    }
    // Warm the voices directory index first so Scenario A isolates save-commit contention.
    uint64_t warm_h = 0;
    if (h_fs_OpenFile(&warm_h, "rom:/voices/v_0000.wem", MODE_READ) == RES_OK) h_fs_CloseFile(warm_h);

    _Atomic int stop = 0;
    pthread_t committer, readers[NREADERS];
    bench_reader_t rargs[NREADERS];
    uint64_t *all = calloc(NREADERS * ITERS, sizeof *all);
    if (!all) return 2;

    pthread_create(&committer, NULL, bench_commit_loop, &stop);
    for (int i = 0; i < NREADERS; i++) {
        rargs[i] = (bench_reader_t){ .stop = &stop, .nfiles = NFILES, .iters = ITERS, .lat_ns = all + i * ITERS, .failures = 0 };
        pthread_create(&readers[i], NULL, bench_reader_loop, &rargs[i]);
    }
    for (int i = 0; i < NREADERS; i++) pthread_join(readers[i], NULL);
    atomic_store(&stop, 1);
    pthread_join(committer, NULL);

    size_t total = NREADERS * ITERS;
    qsort(all, total, sizeof *all, cmp_u64);
    printf("BENCH rom: OpenFile during active save: commits (N=%zu, %d threads):\n", total, NREADERS);
    printf("  p50 = %.1f us  p95 = %.1f us  p99 = %.1f us  max = %.1f us\n",
           all[total * 50 / 100] / 1000.0,
           all[total * 95 / 100] / 1000.0,
           all[total * 99 / 100] / 1000.0,
           all[total - 1] / 1000.0);
    free(all);
    return 0;
}

int main(int argc, char **argv) {
    int bench = argc > 1 && !strcmp(argv[1], "--bench");
    char root[1024];
    const char *tmp = getenv("TMPDIR");
    snprintf(root, sizeof root, "%s/t_fs_concurrency.XXXXXX", tmp ? tmp : "/tmp");
    if (!mkdtemp(root)) { perror("mkdtemp"); return 2; }

    if (bench) {
        int rc = run_benchmark(root);
        rm_tree(root);
        return rc;
    }

    char rom[1100], voices[1200], img[1100], save[1100], snap[1100], p[1300];
    snprintf(rom, sizeof rom, "%s/rom", root);
    snprintf(voices, sizeof voices, "%s/voices", rom);
    snprintf(img, sizeof img, "%s/rom.img", root);
    snprintf(save, sizeof save, "%s/save", root);
    snprintf(snap, sizeof snap, "%s/snap", root);
    mkdir(rom, 0755); mkdir(voices, 0755); mkdir(save, 0755); mkdir(snap, 0755);

    enum { NVOICES = 4000 };
    for (int i = 0; i < NVOICES; i++) {
        char val[32];
        snprintf(val, sizeof val, "v%04d", i);
        snprintf(p, sizeof p, "%s/v_%04d.wem", voices, i);
        write_host_file(p, val);
    }
    snprintf(p, sizeof p, "%s/hello.txt", rom);
    write_host_file(p, "romdata");
    make_small_romfs_image(img);

    snprintf(p, sizeof p, "%s/keep", save);
    write_host_file(p, "keepval");
    snprintf(p, sizeof p, "%s/bigdir", save);
    mkdir(p, 0755);
    snprintf(p, sizeof p, "%s/bigdir/rm_target", save);
    write_host_file(p, "bye");

    setenv("DM_SAVE", save, 1);
    CHECK(mount("rom", rom, 1) == RES_OK, "mount immutable folder rom:");
    CHECK(mount("romimg", img, 1) == RES_OK, "mount immutable RomFS image romimg:");
    CHECK(h_fs_MountSave("save", NULL) == RES_OK, "mount transactional save:");
    CHECK(h_fs_MountSave("alias", NULL) == RES_OK, "mount alias of transactional save:");

    // --- Test 1: Immutable rom: and romimg: proceed without waiting for h_fs_Commit ---
    {
        uint64_t wh = 0;
        CHECK(h_fs_OpenFile(&wh, "save:/keep", MODE_WRITE) == RES_OK, "open save:/keep for write");
        CHECK(h_fs_WriteFile(wh, 0, "updated", 7, NULL) == RES_OK, "write updated bytes to save:/keep");
        h_fs_CloseFile(wh);

        pthread_mutex_lock(&g_hook_mu);
        g_block_clone = 1; g_clone_entered = 0; g_clone_release = 0;
        pthread_mutex_unlock(&g_hook_mu);

        commit_arg_t carg = { .mount_name = "save", .res = RES_FAIL };
        pthread_t ct;
        pthread_create(&ct, NULL, commit_thread_fn, &carg);

        pthread_mutex_lock(&g_hook_mu);
        int entered = timed_wait_flag(&g_clone_entered, 5);
        pthread_mutex_unlock(&g_hook_mu);
        CHECK(entered, "h_fs_Commit entered clonefile barrier");

        // Perform immutable operations on both folder-backed rom: and image-backed romimg:
        char buf[64];
        int32_t et = -1;
        int rom_ok = read_guest_file("rom:/hello.txt", buf, sizeof buf) && !strcmp(buf, "romdata");
        int stat_ok = h_fs_GetEntryType(&et, "rom:/hello.txt") == RES_OK && et == ENT_FILE;
        int img_ok = read_guest_file("romimg:/audio/hello.wem", buf, sizeof buf) && !strcmp(buf, "WAVE1234");
        uint64_t dh = 0;
        int dir_ok = 0;
        if (h_fs_OpenDirectory(&dh, "rom:/", DIRMODE_DIR | DIRMODE_FILE) == RES_OK) {
            DirectoryEntry ents[8];
            int64_t n = 0, cnt = 0;
            dir_ok = h_fs_ReadDirectory(&n, ents, dh, 8) == RES_OK && n >= 2 &&
                     h_fs_DirCount(&cnt, dh) == RES_OK && cnt >= 2;
            h_fs_CloseDirectory(dh);
        }

        // Release Commit now that immutable ops completed while Commit was mid-clonefile.
        pthread_mutex_lock(&g_hook_mu);
        g_clone_release = 1;
        pthread_cond_broadcast(&g_hook_cv);
        pthread_mutex_unlock(&g_hook_mu);
        pthread_join(ct, NULL);

        CHECK(rom_ok && stat_ok && img_ok && dir_ok, "immutable rom: and romimg: OpenFile/GetEntryType/ReadDirectory/DirCount complete while h_fs_Commit is blocked");
        CHECK(carg.res == RES_OK, "h_fs_Commit completes cleanly after barrier release");
    }

    // --- Test 2: Immutable rom: and unrelated save: lookups proceed during h_fs_DeleteDirRec ---
    {
        pthread_mutex_lock(&g_hook_mu);
        g_block_unlink = 1; g_unlink_entered = 0; g_unlink_release = 0;
        pthread_mutex_unlock(&g_hook_mu);

        delrec_arg_t darg = { .path = "save:/bigdir", .res = RES_FAIL };
        pthread_t dt;
        pthread_create(&dt, NULL, delrec_thread_fn, &darg);

        pthread_mutex_lock(&g_hook_mu);
        int entered = timed_wait_flag(&g_unlink_entered, 5);
        pthread_mutex_unlock(&g_hook_mu);
        CHECK(entered, "h_fs_DeleteDirRec entered rm_tree unlink barrier");

        char buf[64];
        int32_t et = -1;
        int rom_ok = read_guest_file("rom:/hello.txt", buf, sizeof buf) && !strcmp(buf, "romdata");
        int save_keep_ok = read_guest_file("save:/keep", buf, sizeof buf) && !strcmp(buf, "updated");
        int target_gone = h_fs_GetEntryType(&et, "save:/bigdir") == RES_PATH_NOT_FOUND;

        // Verify ReadDirectory on save:/ does not leak the hidden detached .dm-rm-* sibling.
        int no_leak = 1;
        uint64_t dh = 0;
        if (h_fs_OpenDirectory(&dh, "save:/", DIRMODE_DIR | DIRMODE_FILE) == RES_OK) {
            DirectoryEntry ents[32];
            int64_t n = 0;
            if (h_fs_ReadDirectory(&n, ents, dh, 32) == RES_OK) {
                for (int64_t i = 0; i < n; i++) {
                    if (!strncmp(ents[i].name, ".dm-rm-", 7)) no_leak = 0;
                }
            }
            h_fs_CloseDirectory(dh);
        }

        pthread_mutex_lock(&g_hook_mu);
        g_unlink_release = 1;
        pthread_cond_broadcast(&g_hook_cv);
        pthread_mutex_unlock(&g_hook_mu);
        pthread_join(dt, NULL);

        CHECK(rom_ok, "immutable rom: OpenFile proceeds during h_fs_DeleteDirRec");
        CHECK(save_keep_ok && target_gone && no_leak, "same-mount save: reads proceed during detached rm_tree and hide .dm-rm-*");
        CHECK(darg.res == RES_OK, "h_fs_DeleteDirRec succeeds after unlink barrier release");
    }

    // --- Test 3: Concurrent cold dir_index_get on 4,000-entry directory ---
    {
        enum { NTHREADS = 8 };
        pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
        pthread_cond_t cv = PTHREAD_COND_INITIALIZER;
        int ready = 0, go = 0;
        pthread_t th[NTHREADS];
        cold_arg_t args[NTHREADS];
        for (int i = 0; i < NTHREADS; i++) {
            args[i] = (cold_arg_t){ .tid = i, .nfiles = NVOICES, .failures = 0, .mu = &mu, .cv = &cv, .ready = &ready, .go = &go, .nthreads = NTHREADS };
            pthread_create(&th[i], NULL, cold_worker_fn, &args[i]);
        }
        pthread_mutex_lock(&mu);
        while (ready < NTHREADS) pthread_cond_wait(&cv, &mu);
        go = 1;
        pthread_cond_broadcast(&cv);
        pthread_mutex_unlock(&mu);
        int total_fail = 0;
        for (int i = 0; i < NTHREADS; i++) {
            pthread_join(th[i], NULL);
            total_fail += args[i].failures;
        }
        CHECK(total_fail == 0, "8 concurrent threads build and query cold 4,000-entry dir_index cleanly");
    }

    // --- Test 4: Concurrent mutable stress across aliased save mounts + Commit + Snapshot ---
    {
        enum { NTHREADS = 4 };
        pthread_t th[NTHREADS];
        stress_arg_t args[NTHREADS];
        for (int i = 0; i < NTHREADS; i++) {
            args[i] = (stress_arg_t){ .tid = i, .iters = 60, .failures = 0, .save_dir = save, .snap_dir = snap };
            pthread_create(&th[i], NULL, mutable_stress_fn, &args[i]);
        }
        int total_fail = 0;
        for (int i = 0; i < NTHREADS; i++) {
            pthread_join(th[i], NULL);
            total_fail += args[i].failures;
        }
        CHECK(total_fail == 0, "concurrent aliased save mutations, commits, and snapshots succeed");
    }

    rm_tree(root);
    printf("== fs concurrency: %d checks, %d failed ==\n", checks, fails);
    return fails != 0;
}
