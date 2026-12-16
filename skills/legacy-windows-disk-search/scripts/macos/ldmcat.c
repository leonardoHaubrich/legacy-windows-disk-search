/*
 * ldmcat: read-only FUSE filesystem that exposes Windows dynamic disk (LDM) volumes as flat
 * image files, each one the concatenation of extents of a raw device.
 *
 * Usage: ldmcat [-b BASE] DEVICE SPEC MOUNTPOINT [fuse options]
 *   SPEC = name=start+len[,start+len...][;name=...]   (512-byte sectors)
 *   BASE = sectors added to every start (the PRIVHEAD logical_disk_start when DEVICE is the
 *          whole disk; 0 when DEVICE is the LDM data partition itself).
 * Get both from: python3 disk_probe.py DEVICE --ldmcat-spec / --ldmcat-base
 *
 * The device is opened O_RDONLY, the mount is forced read-only and no write operation exists.
 * Build (macFUSE): cc -O2 -Wall -D_FILE_OFFSET_BITS=64 -I/usr/local/include/fuse \
 *                  -o ldmcat ldmcat.c -L/usr/local/lib -lfuse
 */
#define FUSE_USE_VERSION 26
#include <fuse.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <unistd.h>
#ifdef __APPLE__
#include <sys/disk.h>
#endif

#define SPEC_SECTOR 512ULL
#define MAX_VOLS 32
#define MAX_EXT 64
#define MAX_ARGS 64

typedef struct { uint64_t dev_off, len; } extent_t;
typedef struct { char name[64]; extent_t ext[MAX_EXT]; int n; uint64_t size; } vol_t;

static vol_t vols[MAX_VOLS];
static int nvols;
static int dev_fd = -1;
static uint64_t align = 512;

static vol_t *find_vol(const char *path) {
    if (path[0] != '/') return NULL;
    for (int i = 0; i < nvols; i++)
        if (strcmp(path + 1, vols[i].name) == 0) return &vols[i];
    return NULL;
}

/* Read [off, off+n) from the device through an aligned bounce buffer (raw devices need it). */
static int dev_read(char *dst, uint64_t off, size_t n) {
    uint64_t a0 = off & ~(align - 1), a1 = (off + n + align - 1) & ~(align - 1);
    size_t alen = (size_t)(a1 - a0), got = 0;
    char *bounce;
    if (posix_memalign((void **)&bounce, 4096, alen)) return -ENOMEM;
    while (got < alen) {
        ssize_t r = pread(dev_fd, bounce + got, alen - got, (off_t)(a0 + got));
        if (r < 0) {
            if (errno == EINTR) continue;
            int e = errno;
            free(bounce);
            return -e;
        }
        if (r == 0) break;
        got += (size_t)r;
    }
    if (got < (off - a0) + n) { free(bounce); return -EIO; }
    memcpy(dst, bounce + (off - a0), n);
    free(bounce);
    return 0;
}

static int lc_getattr(const char *path, struct stat *st) {
    memset(st, 0, sizeof *st);
    if (strcmp(path, "/") == 0) { st->st_mode = S_IFDIR | 0555; st->st_nlink = 2; return 0; }
    vol_t *v = find_vol(path);
    if (!v) return -ENOENT;
    st->st_mode = S_IFREG | 0444;
    st->st_nlink = 1;
    st->st_size = (off_t)v->size;
    return 0;
}

static int lc_readdir(const char *path, void *buf, fuse_fill_dir_t fill, off_t o,
                      struct fuse_file_info *fi) {
    (void)o; (void)fi;
    if (strcmp(path, "/") != 0) return -ENOENT;
    fill(buf, ".", NULL, 0);
    fill(buf, "..", NULL, 0);
    for (int i = 0; i < nvols; i++) fill(buf, vols[i].name, NULL, 0);
    return 0;
}

static int lc_open(const char *path, struct fuse_file_info *fi) {
    if (!find_vol(path)) return -ENOENT;
    if ((fi->flags & O_ACCMODE) != O_RDONLY) return -EROFS;
    return 0;
}

static int lc_read(const char *path, char *buf, size_t size, off_t offset, struct fuse_file_info *fi) {
    (void)fi;
    vol_t *v = find_vol(path);
    if (!v) return -ENOENT;
    uint64_t off = (uint64_t)offset, base = 0;
    if (off >= v->size) return 0;
    if (off + size > v->size) size = (size_t)(v->size - off);
    size_t done = 0;
    for (int i = 0; i < v->n && done < size; i++) {
        extent_t *e = &v->ext[i];
        uint64_t cur = off + done;
        if (cur < base + e->len) {
            uint64_t within = cur - base;
            size_t chunk = (size_t)(e->len - within);
            if (chunk > size - done) chunk = size - done;
            int r = dev_read(buf + done, e->dev_off + within, chunk);
            if (r) return r;
            done += chunk;
        }
        base += e->len;
    }
    return (int)done;
}

/* Parse SPEC into vols[]; returns 0 on success. */
static int parse_spec(char *spec, uint64_t base) {
    char *save = NULL;
    for (char *vs = strtok_r(spec, ";", &save); vs; vs = strtok_r(NULL, ";", &save)) {
        if (nvols == MAX_VOLS) return -1;
        vol_t *v = &vols[nvols++];
        char *eq = strchr(vs, '=');
        if (!eq || eq == vs || eq - vs >= (long)sizeof v->name) return -1;
        memcpy(v->name, vs, (size_t)(eq - vs));
        if (strchr(v->name, '/')) return -1;
        char *p = eq + 1;
        while (*p) {
            if (v->n == MAX_EXT) return -1;
            char *end;
            errno = 0;
            unsigned long long s = strtoull(p, &end, 10);
            if (end == p || *end != '+' || errno) return -1;
            p = end + 1;
            unsigned long long l = strtoull(p, &end, 10);
            if (end == p || l == 0 || errno) return -1;
            if (*end && *end != ',') return -1;
            v->ext[v->n].dev_off = (base + s) * SPEC_SECTOR;
            v->ext[v->n].len = l * SPEC_SECTOR;
            v->size += l * SPEC_SECTOR;
            v->n++;
            p = (*end == ',') ? end + 1 : end;
        }
        if (v->n == 0) return -1;
    }
    return nvols ? 0 : -1;
}

static struct fuse_operations ops = {
    .getattr = lc_getattr, .readdir = lc_readdir, .open = lc_open, .read = lc_read,
};

static void usage(const char *prog) {
    fprintf(stderr, "usage: %s [-b BASE_SECTORS] DEVICE SPEC MOUNTPOINT [fuse options]\n"
                    "  SPEC = name=start+len[,start+len...][;name=...] (512-byte sectors)\n"
                    "  example: %s -b 6144 /dev/rdisk4 'Volume1=0+2048,3200+4096' /Volumes/.ldmcat\n",
            prog, prog);
}

int main(int argc, char **argv) {
    uint64_t base = 0;
    int i = 1;
    if (argc > 2 && strcmp(argv[1], "-b") == 0) {
        char *end;
        base = strtoull(argv[2], &end, 10);
        if (*end) { usage(argv[0]); return 2; }
        i = 3;
    }
    if (argc - i < 3 || argc - i + 3 > MAX_ARGS) { usage(argv[0]); return 2; }
    dev_fd = open(argv[i], O_RDONLY);
    if (dev_fd < 0) { perror(argv[i]); return 1; }
#ifdef DKIOCGETBLOCKSIZE
    uint32_t bs = 0;
    if (ioctl(dev_fd, DKIOCGETBLOCKSIZE, &bs) == 0 && bs >= 512 && (bs & (bs - 1)) == 0) align = bs;
#endif
    char *spec = strdup(argv[i + 1]);
    if (!spec || parse_spec(spec, base)) { fprintf(stderr, "bad SPEC\n"); return 2; }
    for (int k = 0; k < nvols; k++)
        fprintf(stderr, "%s: %d extent(s), %llu bytes\n", vols[k].name, vols[k].n,
                (unsigned long long)vols[k].size);
    /* fuse argv: prog MOUNTPOINT -o ro [user options] */
    char *fargv[MAX_ARGS];
    int fargc = 0;
    fargv[fargc++] = argv[0];
    fargv[fargc++] = argv[i + 2];
    fargv[fargc++] = "-o";
    fargv[fargc++] = "ro";
    for (int k = i + 3; k < argc; k++) fargv[fargc++] = argv[k];
    fargv[fargc] = NULL;
    return fuse_main(fargc, fargv, &ops, NULL);
}
