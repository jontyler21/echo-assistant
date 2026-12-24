/* spicap: minimal ALSA capture for the Echo Show 5 FPGA mic PCM (S24_3LE, 4 ch).
 * Freestanding, ARM EABI raw syscalls, no libc.
 * usage: spicap <pcm-dev-path> <rate> <seconds> [gain_shift]
 *   without gain_shift: raw S24_3LE 4-ch interleaved on stdout
 *   with gain_shift N (0..8): S16_LE mono = (ch0+ch1)/2 scaled to 16 bit, then << N (clipped)
 *   with gain_shift N and ref_shift R (0..8): S16_LE stereo, L = mic mono as above,
 *     R = ch2 (the FPGA's copy of the DAC playback = echo reference, sample-locked to the mics) << R
 * seconds = 0 means run forever. Diagnostics on stderr.
 */
typedef unsigned int u32;
typedef int s32;

static long sys3(long n, long a, long b, long c) {
    register long r7 __asm__("r7") = n;
    register long r0 __asm__("r0") = a;
    register long r1 __asm__("r1") = b;
    register long r2 __asm__("r2") = c;
    __asm__ volatile("svc 0" : "+r"(r0) : "r"(r7), "r"(r1), "r"(r2) : "memory");
    return r0;
}
#define SYS_exit 1
#define SYS_write 4
#define SYS_open 5
#define SYS_ioctl 54

static int slen(const char *s) { int n = 0; while (s[n]) n++; return n; }
static void put(int fd, const char *s) { sys3(SYS_write, fd, (long)s, slen(s)); }
static void putn(int fd, long v) {
    char b[24]; int i = 23; int neg = v < 0; unsigned long u = neg ? -v : v;
    b[i] = 0; do { b[--i] = '0' + u % 10; u /= 10; } while (u);
    if (neg) b[--i] = '-';
    put(fd, b + i);
}
static long atoi_(const char *s) { long v = 0; while (*s >= '0' && *s <= '9') v = v * 10 + (*s++ - '0'); return v; }
static void *mset(void *d, int c, unsigned n) { unsigned char *p = d; while (n--) *p++ = c; return d; }
void *memset(void *d, int c, unsigned n) { return mset(d, c, n); }

struct mask { u32 bits[8]; };
struct interval { u32 min, max; u32 flags; };
struct hw_params {
    u32 flags;
    struct mask masks[3];
    struct mask mres[5];
    struct interval intervals[12];
    struct interval ires[9];
    u32 rmask, cmask, info, msbits, rate_num, rate_den;
    u32 fifo_size;
    unsigned char reserved[64];
};
struct xferi { s32 result; void *buf; u32 frames; };

#define IOC(dir, nr, size) (((dir) << 30) | ((size) << 16) | ('A' << 8) | (nr))
#define HW_PARAMS IOC(3, 0x11, sizeof(struct hw_params))
#define PREPARE IOC(0, 0x40, 0)
#define READI IOC(2, 0x51, sizeof(struct xferi))

enum { P_SAMPLE_BITS = 8, P_FRAME_BITS, P_CHANNELS, P_RATE, P_PERIOD_TIME, P_PERIOD_SIZE,
       P_PERIOD_BYTES, P_PERIODS, P_BUFFER_TIME, P_BUFFER_SIZE, P_BUFFER_BYTES, P_TICK_TIME };

static struct interval *iv(struct hw_params *p, int k) { return &p->intervals[k - 8]; }
static void setiv(struct hw_params *p, int k, u32 v) { iv(p, k)->min = v; iv(p, k)->max = v; iv(p, k)->flags = 4; }

static unsigned char buf[257 * 12 * 4];
static short mono[257 * 4 * 2];

void main_c(int argc, char **argv) {
    if (argc < 4) { put(2, "usage: spicap <dev> <rate> <seconds> [gain_shift [ref_shift]]\n"); sys3(SYS_exit, 2, 0, 0); }
    int rate = atoi_(argv[2]); long secs = atoi_(argv[3]);
    int monomode = argc > 4; int shift = monomode ? atoi_(argv[4]) : 0;
    int refmode = argc > 5; int rshift = refmode ? atoi_(argv[5]) : 0;
    int fd = sys3(SYS_open, (long)argv[1], 0 /*O_RDONLY*/, 0);
    if (fd < 0) { put(2, "open failed "); putn(2, fd); put(2, "\n"); sys3(SYS_exit, 1, 0, 0); }
    struct hw_params p; mset(&p, 0, sizeof p);
    for (int i = 0; i < 8; i++) mset(&p.masks[i], 0xff, sizeof(struct mask));
    for (int i = 0; i < 21; i++) { p.intervals[i].min = 0; p.intervals[i].max = 0xffffffff; p.intervals[i].flags = 0; }
    mset(&p.masks[0], 0, 32); p.masks[0].bits[0] = 1u << 3;   /* RW_INTERLEAVED */
    mset(&p.masks[1], 0, 32); p.masks[1].bits[1] = 1u << 0;   /* format 32 = S24_3LE */
    mset(&p.masks[2], 0, 32); p.masks[2].bits[0] = 1u << 0;   /* subformat STD */
    setiv(&p, P_CHANNELS, 4);
    setiv(&p, P_RATE, rate);
    p.rmask = 0xffffffff;
    long r = sys3(SYS_ioctl, fd, HW_PARAMS, (long)&p);
    if (r < 0) { put(2, "HW_PARAMS failed "); putn(2, r); put(2, "\n"); sys3(SYS_exit, 1, 0, 0); }
    u32 period = iv(&p, P_PERIOD_SIZE)->min, bsize = iv(&p, P_BUFFER_SIZE)->min;
    put(2, "hw ok: rate "); putn(2, iv(&p, P_RATE)->min); put(2, " ch "); putn(2, iv(&p, P_CHANNELS)->min);
    put(2, " period "); putn(2, period); put(2, " buffer "); putn(2, bsize); put(2, "\n");
    r = sys3(SYS_ioctl, fd, PREPARE, 0);
    if (r < 0) { put(2, "PREPARE failed "); putn(2, r); put(2, "\n"); sys3(SYS_exit, 1, 0, 0); }
    u32 chunk = period; if (chunk * 12 > sizeof buf) chunk = sizeof buf / 12;
    long want = secs ? (long)secs * rate : -1, got = 0;
    while (want < 0 || got < want) {
        struct xferi x; x.result = 0; x.buf = buf; x.frames = chunk;
        r = sys3(SYS_ioctl, fd, READI, (long)&x);
        if (r < 0) {
            put(2, "READI err "); putn(2, r); put(2, "\n");
            if (r == -32) { sys3(SYS_ioctl, fd, PREPARE, 0); continue; } /* EPIPE overrun */
            sys3(SYS_exit, 1, 0, 0);
        }
        unsigned char *out = buf; long n = x.result * 12, off = 0;
        if (monomode) {
            for (int i = 0; i < x.result; i++) {
                unsigned char *f = buf + i * 12;
                int a = (int)((unsigned)f[0] << 8 | (unsigned)f[1] << 16 | (unsigned)f[2] << 24) >> 8;
                int b = (int)((unsigned)f[3] << 8 | (unsigned)f[4] << 16 | (unsigned)f[5] << 24) >> 8;
                int v = ((a + b) >> 1) >> (8 - shift);
                if (v > 32767) v = 32767; if (v < -32768) v = -32768;
                if (refmode) {
                    int c = (int)((unsigned)f[6] << 8 | (unsigned)f[7] << 16 | (unsigned)f[8] << 24) >> 8;
                    int rv = c >> (8 - rshift);
                    if (rv > 32767) rv = 32767; if (rv < -32768) rv = -32768;
                    mono[2 * i] = (short)v; mono[2 * i + 1] = (short)rv;
                } else {
                    mono[i] = (short)v;
                }
            }
            out = (unsigned char *)mono; n = x.result * (refmode ? 4 : 2);
        }
        while (off < n) { long w = sys3(SYS_write, 1, (long)(out + off), n - off); if (w <= 0) sys3(SYS_exit, 0, 0, 0); off += w; }
        got += x.result;
    }
    put(2, "frames "); putn(2, got); put(2, "\n");
    sys3(SYS_exit, 0, 0, 0);
}

__asm__(".text\n.global _start\n_start:\n ldr r0, [sp]\n add r1, sp, #4\n bl main_c\n");
