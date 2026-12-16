// Achievements engine unit test (hle_achievements.c):
// Verifies save: trigger path confinement (relative paths & subdirectories succeed;
// .., ., leading /, backslashes, compound && traversal, sibling-prefix dirs, and symlinks
// escaping the save directory stay locked) and safe achievement ID enforcement.
#include "../hle_achievements.c"
#include <sys/stat.h>

static module_t g_test_mods[1];
module_t *g_mod = g_test_mods;
int g_nmod = 0;
__thread _Atomic int dm_host_work;

void dm_guest_heap_range(uint64_t *base, size_t *open_len) { *base = 0; *open_len = 0; }
int dm_guest_heap_read(uint64_t addr, void *out, size_t len) { (void)addr; (void)out; (void)len; return 1; }
void svc_guest_range(uint8_t **base, size_t *size) { *base = NULL; *size = 0; }
void svc_alias_range(uint8_t **base, size_t *size) { *base = NULL; *size = 0; }
int dm_guest_as_contains(uintptr_t a) { (void)a; return 0; }
int gate_obs_present(int id) { (void)id; return 0; }
void gate_obs_set(int id, void (*fn)(uint64_t *regs, int param)) { (void)id; (void)fn; }

static int checks, fails;
#define CHECK(c, s) do { \
    checks++; \
    int ok_ = !!(c); \
    fails += !ok_; \
    printf("%s %s\n", ok_ ? "PASS" : "FAIL", s); \
} while (0)

static void write_file(const char *path, const char *data) {
    FILE *fp = fopen(path, "wb");
    if (!fp) { perror(path); exit(1); }
    fwrite(data, 1, strlen(data), fp);
    fclose(fp);
}

static int find_unlocked(const char *id) {
    int n = dm_ach_count();
    for (int i = 0; i < n; i++) {
        dm_ach_info_t info;
        if (dm_ach_get(i, &info) && !strcmp(info.id, id)) return info.unlocked ? 1 : 0;
    }
    return -1;
}

int main(void) {
    const char *tmp = getenv("TMPDIR");
    if (!tmp || !*tmp) tmp = "/tmp";
    char root[512];
    snprintf(root, sizeof root, "%s/dm_ach_test_%ld", tmp, (long)getpid());
    mkdir_p(root);

    char dm_dir[640], save_dir[640], save_sub[700], sibling_dir[640], ach_dir[640];
    char canary_path[700], sibling_file[700], valid_file[700], nested_file[760];
    char escape_link[700], sibling_link[700], inner_link[700], tsv_path[700];

    snprintf(dm_dir, sizeof dm_dir, "%s/dm", root);
    snprintf(save_dir, sizeof save_dir, "%s/game_save", root);
    snprintf(save_sub, sizeof save_sub, "%s/slot0", save_dir);
    snprintf(sibling_dir, sizeof sibling_dir, "%s/game_save_other", root);
    snprintf(ach_dir, sizeof ach_dir, "%s/ach_state", root);

    mkdir_p(dm_dir);
    mkdir_p(save_sub);
    mkdir_p(sibling_dir);
    mkdir_p(ach_dir);

    snprintf(canary_path, sizeof canary_path, "%s/canary_outside_save.txt", root);
    snprintf(sibling_file, sizeof sibling_file, "%s/secret.sav", sibling_dir);
    snprintf(valid_file, sizeof valid_file, "%s/valid.sav", save_dir);
    snprintf(nested_file, sizeof nested_file, "%s/save.dat", save_sub);
    snprintf(escape_link, sizeof escape_link, "%s/escape_link.sav", save_dir);
    snprintf(sibling_link, sizeof sibling_link, "%s/sibling_link.sav", save_dir);
    snprintf(inner_link, sizeof inner_link, "%s/inner_link.sav", save_dir);
    snprintf(tsv_path, sizeof tsv_path, "%s/achievements.tsv", dm_dir);

    write_file(canary_path, "NX_CANARY_MARKER_42\n");
    write_file(sibling_file, "SIBLING_MARKER\n");
    write_file(valid_file, "VALID_SAVE\n");
    write_file(nested_file, "NESTED_MARKER_OK\n");

    if (symlink(canary_path, escape_link) != 0) { perror("symlink escape_link"); return 1; }
    if (symlink(sibling_file, sibling_link) != 0) { perror("symlink sibling_link"); return 1; }
    if (symlink(valid_file, inner_link) != 0) { perror("symlink inner_link"); return 1; }

    char tsv[4096];
    snprintf(tsv, sizeof tsv,
        "id\ttitle\tdescription\tglobal_pct\thidden\ttrigger\n"
        "baseline_valid\tValid Save\tChecks file inside save dir\t50.0\t0\tsave:exists:valid.sav\n"
        "nested_valid\tNested Save\tChecks subdir inside save dir\t40.0\t0\tsave:exists:slot0/save.dat && contains:slot0/save.dat:NESTED_MARKER_OK && u8:slot0/save.dat@0==0x4e\n"
        "inner_symlink\tInner Symlink\tSymlink staying inside save dir\t30.0\t0\tsave:exists:inner_link.sav\n"
        "trav_exists\tExists Probe\tProbes file outside save dir\t10.0\t0\tsave:exists:../canary_outside_save.txt\n"
        "trav_contains\tContains Probe\tSearches file outside save dir\t10.0\t0\tsave:contains:../canary_outside_save.txt:NX_CANARY_MARKER_42\n"
        "trav_offset\tOffset Probe\tReads byte outside save dir\t10.0\t0\tsave:u8:../canary_outside_save.txt@0==0x4e\n"
        "trav_abs\tAbs Probe\tLeading slash absolute path\t10.0\t0\tsave:exists:%s\n"
        "trav_bslash\tBackslash Probe\tBackslash traversal\t10.0\t0\tsave:exists:..\\canary_outside_save.txt\n"
        "trav_dot\tDot Probe\tDot segment\t10.0\t0\tsave:exists:./valid.sav\n"
        "trav_compound\tCompound Probe\tValid plus traversal\t10.0\t0\tsave:exists:valid.sav && exists:../canary_outside_save.txt\n"
        "trav_symlink\tSymlink Probe\tSymlink escaping save dir\t10.0\t0\tsave:exists:escape_link.sav\n"
        "trav_sibling\tSibling Probe\tSymlink into sibling prefix dir\t10.0\t0\tsave:exists:sibling_link.sav\n"
        "../bad_id\tBad ID 1\tTraversal ID\t10.0\t0\thook\n"
        "a/b\tBad ID 2\tSlash ID\t10.0\t0\thook\n"
        "a\\b\tBad ID 3\tBackslash ID\t10.0\t0\thook\n"
        "..\tBad ID 4\tDotDot ID\t10.0\t0\thook\n",
        canary_path);
    write_file(tsv_path, tsv);

    setenv("DM_ACHIEVEMENTS", "1", 1);
    setenv("DM_ACHIEVEMENTS_DIR", ach_dir, 1);
    unsetenv("DM_SAVE");

    dm_ach_init(dm_dir);
    dm_ach_save_committed(save_dir);

    CHECK(find_unlocked("baseline_valid") == 1, "baseline_valid unlocks");
    CHECK(find_unlocked("nested_valid") == 1, "nested_valid unlocks (subdir + contains + offset)");
    CHECK(find_unlocked("inner_symlink") == 1, "inner_symlink confined inside save_dir unlocks");

    CHECK(find_unlocked("trav_exists") == 0, "trav_exists stays locked");
    CHECK(find_unlocked("trav_contains") == 0, "trav_contains stays locked");
    CHECK(find_unlocked("trav_offset") == 0, "trav_offset stays locked");
    CHECK(find_unlocked("trav_abs") == 0, "trav_abs (leading /) stays locked");
    CHECK(find_unlocked("trav_bslash") == 0, "trav_bslash (backslash) stays locked");
    CHECK(find_unlocked("trav_dot") == 0, "trav_dot (./ segment) stays locked");
    CHECK(find_unlocked("trav_compound") == 0, "trav_compound (valid && traversal) stays locked");
    CHECK(find_unlocked("trav_symlink") == 0, "trav_symlink (escape symlink) stays locked");
    CHECK(find_unlocked("trav_sibling") == 0, "trav_sibling (sibling prefix dir) stays locked");

    CHECK(find_unlocked("../bad_id") == -1, "unsafe catalog ID '../bad_id' rejected");
    CHECK(find_unlocked("a/b") == -1, "unsafe catalog ID 'a/b' rejected");
    CHECK(find_unlocked("a\\b") == -1, "unsafe catalog ID 'a\\b' rejected");
    CHECK(find_unlocked("..") == -1, "unsafe catalog ID '..' rejected");

    // Auto-registration via dm_ach_unlock_id must also reject unsafe IDs
    CHECK(dm_ach_unlock_id("../hook_escape") == 0, "dm_ach_unlock_id rejects '../hook_escape'");
    CHECK(dm_ach_unlock_id("sub/id") == 0, "dm_ach_unlock_id rejects 'sub/id'");
    CHECK(dm_ach_unlock_id("safe_hook.id-1") == 1, "dm_ach_unlock_id accepts 'safe_hook.id-1'");

    // Direct eval_save_cond check against manually crafted traversal cond (defense in depth)
    save_cond_t crafted;
    memset(&crafted, 0, sizeof crafted);
    crafted.kind = SAVE_EXISTS;
    strlcpy(crafted.relpath, "../canary_outside_save.txt", sizeof crafted.relpath);
    CHECK(eval_save_cond(save_dir, &crafted) == 0, "eval_save_cond rejects crafted ../ relpath");

    // Clean up test directory
    unlink(escape_link); unlink(sibling_link); unlink(inner_link);
    unlink(canary_path); unlink(sibling_file); unlink(valid_file); unlink(nested_file); unlink(tsv_path);
    rmdir(save_sub); rmdir(save_dir); rmdir(sibling_dir); rmdir(dm_dir);

    printf("t_achievements: %d/%d checks passed\n", checks - fails, checks);
    return fails ? 1 : 0;
}
