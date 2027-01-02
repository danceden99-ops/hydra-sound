// A simulated sound card for tests: playback and capture of one process share one clock and one ring.
// What is played on a channel comes back on the recording channels that SIM_ROUTE names.
#include <alsa/asoundlib.h>
#include <alsa/pcm_external.h>
#include <sys/timerfd.h>
#include <pthread.h>
#include <stdint.h>
#include <time.h>
#include <unistd.h>
#define RING (1 << 18)
#define MAXCH 32
static int32_t ring[RING][MAXCH];
static int64_t stamp[RING];            // card time of the frame that is in the ring
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
typedef struct { snd_pcm_ioplug_t io; int fd; int64_t start; int64_t done; int running; } card_t;
static int64_t now_frames(unsigned rate) {
    struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec % 100000 * rate + (int64_t)t.tv_nsec * rate / 1000000000LL;
}
static int c_start(snd_pcm_ioplug_t *io) {
    card_t *c = io->private_data;
    int64_t t = now_frames(io->rate) / 48 * 48 + 48;   // like USB: whole milliseconds or less
    c->start = t; c->running = 1;
    return 0;
}
static int c_stop(snd_pcm_ioplug_t *io) { ((card_t *)io->private_data)->running = 0; return 0; }
static snd_pcm_sframes_t c_pointer(snd_pcm_ioplug_t *io) {
    card_t *c = io->private_data;
    if (!c->running) return 0;
    int64_t pos = now_frames(io->rate) - c->start;
    if (pos < 0) pos = 0;
    pos = pos / 12 * 12;
    snd_pcm_sframes_t q = io->stream == SND_PCM_STREAM_PLAYBACK ? c->done - pos : pos - c->done;
    if (io->stream == SND_PCM_STREAM_PLAYBACK ? q < 0 : q > (snd_pcm_sframes_t)io->buffer_size) return -EPIPE;
    return pos % io->buffer_size;
}
// SIM_ROUTE="0:4:10:1.0,3:5:960:0.5"   recording channel : playing channel : frames later : gain
static const char *route(int ch, int *from, int *late, double *gain) {
    for (const char *s = getenv("SIM_ROUTE"); s && *s; s++) {
        int a; if (sscanf(s, "%d:%d:%d:%lf", &a, from, late, gain) == 4 && a == ch) return s;
        if (!(s = strchr(s, ','))) break;
    }
    return NULL;
}
static snd_pcm_sframes_t c_transfer(snd_pcm_ioplug_t *io, const snd_pcm_channel_area_t *areas, snd_pcm_uframes_t off, snd_pcm_uframes_t size) {
    card_t *c = io->private_data;
    pthread_mutex_lock(&lock);
    if (io->stream == SND_PCM_STREAM_PLAYBACK) {
        // before the start the frames wait: their place is known once it has started
        static int32_t held[RING][MAXCH]; static snd_pcm_uframes_t nheld;
        for (snd_pcm_uframes_t i = 0; i < size; i++) {
            int32_t f[MAXCH] = {0};
            for (unsigned k = 0; k < io->channels; k++) f[k] = *(int32_t *)((char *)areas[k].addr + (areas[k].first + areas[k].step * (off + i)) / 8);
            if (!c->running) { if (nheld < RING) memcpy(held[nheld++], f, sizeof f); continue; }
            if (nheld) { for (snd_pcm_uframes_t j = 0; j < nheld; j++) { int64_t t = c->start + j; memcpy(ring[t % RING], held[j], sizeof f); stamp[t % RING] = t; } nheld = 0; }
            int64_t t = c->start + c->done + i;
            memcpy(ring[t % RING], f, sizeof f); stamp[t % RING] = t;
        }
    } else {
        for (unsigned k = 0; k < io->channels; k++) {
            int from = -1, late = 0; double gain = 0; const char *on = route(k, &from, &late, &gain);
            for (snd_pcm_uframes_t i = 0; i < size; i++) {
                int64_t t = c->start + c->done + i - late;
                int32_t v = on && t >= 0 && stamp[t % RING] == t ? (int32_t)(ring[t % RING][from] * gain) : 0;
                *(int32_t *)((char *)areas[k].addr + (areas[k].first + areas[k].step * (off + i)) / 8) = v;
            }
        }
    }
    c->done += size;
    pthread_mutex_unlock(&lock);
    return size;
}
static int c_prepare(snd_pcm_ioplug_t *io) { card_t *c = io->private_data; c->running = 0; c->done = 0; return 0; }
static int c_revents(snd_pcm_ioplug_t *io, struct pollfd *p, unsigned n, unsigned short *ev) {
    uint64_t x; card_t *c = io->private_data;
    if (p[0].revents & POLLIN) (void)!read(c->fd, &x, 8);
    snd_pcm_sframes_t a = snd_pcm_avail_update(io->pcm);
    snd_pcm_uframes_t min = 1; snd_pcm_sw_params_t *sw; snd_pcm_sw_params_alloca(&sw);
    if (!snd_pcm_sw_params_current(io->pcm, sw)) snd_pcm_sw_params_get_avail_min(sw, &min);
    *ev = a < 0 ? POLLERR : a >= (snd_pcm_sframes_t)min ? (io->stream == SND_PCM_STREAM_PLAYBACK ? POLLOUT : POLLIN) : 0;
    return 0;
}
static int c_close(snd_pcm_ioplug_t *io) { card_t *c = io->private_data; close(c->fd); free(c); return 0; }
static const snd_pcm_ioplug_callback_t cb = {.start = c_start, .stop = c_stop, .pointer = c_pointer, .transfer = c_transfer, .prepare = c_prepare, .poll_revents = c_revents, .close = c_close};
SND_PCM_PLUGIN_DEFINE_FUNC(simcard) {
    long channels = 14; snd_config_iterator_t i, next;
    snd_config_for_each(i, next, conf) { snd_config_t *n = snd_config_iterator_entry(i); const char *id; if (snd_config_get_id(n, &id) < 0) continue; if (!strcmp(id, "channels")) snd_config_get_integer(n, &channels); }
    card_t *c = calloc(1, sizeof *c);
    c->fd = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK);
    struct itimerspec it = {{0, 1000000}, {0, 1000000}}; timerfd_settime(c->fd, 0, &it, 0);
    c->io.version = SND_PCM_IOPLUG_VERSION; c->io.name = "Simulated card"; c->io.callback = &cb; c->io.private_data = c; c->io.poll_fd = c->fd; c->io.poll_events = POLLIN; c->io.mmap_rw = 0;
    int err = snd_pcm_ioplug_create(&c->io, name, stream, mode);
    if (err < 0) return err;
    static const unsigned acc[] = {SND_PCM_ACCESS_RW_INTERLEAVED}, fmt[] = {SND_PCM_FORMAT_S32_LE};
    snd_pcm_ioplug_set_param_list(&c->io, SND_PCM_IOPLUG_HW_ACCESS, 1, acc);
    snd_pcm_ioplug_set_param_list(&c->io, SND_PCM_IOPLUG_HW_FORMAT, 1, fmt);
    snd_pcm_ioplug_set_param_minmax(&c->io, SND_PCM_IOPLUG_HW_CHANNELS, channels, channels);
    snd_pcm_ioplug_set_param_minmax(&c->io, SND_PCM_IOPLUG_HW_RATE, 44100, 192000);
    snd_pcm_ioplug_set_param_minmax(&c->io, SND_PCM_IOPLUG_HW_PERIOD_BYTES, 64 * 4 * channels, 65536 * 4 * channels);
    snd_pcm_ioplug_set_param_minmax(&c->io, SND_PCM_IOPLUG_HW_PERIODS, 2, 1024);
    *pcmp = c->io.pcm;
    return 0;
}
SND_PCM_PLUGIN_SYMBOL(simcard);
