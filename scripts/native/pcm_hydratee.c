/*
 * Hydra Sound ALSA tee ("type hydratee"): passes audio to its slave (the DAC) and sends a copy of
 * every frame to a Unix datagram socket at the moment it is handed to the DAC.
 *
 * alsa-lib's own "file" plugin holds the copy back by one whole DAC buffer (about 85 ms), so a
 * remote subwoofer only gets the audio when the front speakers already play it. This plugin sends
 * it at once: the receiver is ahead by whatever is queued in the DAC.
 *
 * It must never disturb the DAC: sending does not block, and a copy that cannot be delivered is
 * dropped. The receiver sees the hole, because every datagram carries its frame position.
 *
 * Datagram: 'B' + little-endian <u32 rate, u16 channels, u16 bits, u16 frame_bytes, u32 stream,
 * u64 first_frame> + interleaved PCM. "stream" changes whenever the DAC restarts from frame 0, so
 * first_frame counts exactly like the DAC's own hw_ptr.
 *
 * asound.conf: pcm.x { type hydratee  slave.pcm "hw:1,0"  socket "/run/hydrasound/dba_tee.sock" }
 * Built on the box by app/audio/native.py.
 */
#include <alsa/asoundlib.h>
#include <alsa/pcm_external.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define HDR 23
#define MAX_FRAMES 2048
#define MAX_FRAME_BYTES 32

typedef struct {
	snd_pcm_extplug_t ext;
	int fd;
	struct sockaddr_un addr;
	uint32_t stream;
	uint64_t pos;
	unsigned char msg[HDR + MAX_FRAMES * MAX_FRAME_BYTES];
} tee_t;

static void put(unsigned char *p, uint64_t v, int n)
{
	for (int i = 0; i < n; i++)
		p[i] = (unsigned char)(v >> (8 * i));
}

static void send_copy(tee_t *t, const snd_pcm_channel_area_t *src, snd_pcm_uframes_t off, snd_pcm_uframes_t size)
{
	int width = snd_pcm_format_physical_width(t->ext.format) / 8;
	unsigned int ch = t->ext.channels, frame = width * ch;

	if (t->fd < 0 || width <= 0 || frame == 0 || frame > MAX_FRAME_BYTES)
		return;
	put(t->msg + 1, t->ext.rate, 4);
	put(t->msg + 5, ch, 2);
	put(t->msg + 7, snd_pcm_format_width(t->ext.format), 2);
	put(t->msg + 9, frame, 2);
	put(t->msg + 11, t->stream, 4);
	for (snd_pcm_uframes_t done = 0; done < size;) {
		snd_pcm_uframes_t n = size - done > MAX_FRAMES ? MAX_FRAMES : size - done;

		for (unsigned int c = 0; c < ch; c++) {
			const unsigned char *s = (const unsigned char *)src[c].addr + (src[c].first + (off + done) * src[c].step) / 8;
			unsigned char *d = t->msg + HDR + c * width;
			unsigned int step = src[c].step / 8;

			for (snd_pcm_uframes_t i = 0; i < n; i++, s += step, d += frame)
				memcpy(d, s, width);
		}
		put(t->msg + 15, t->pos + done, 8);
		(void)!sendto(t->fd, t->msg, HDR + n * frame, MSG_DONTWAIT | MSG_NOSIGNAL, (struct sockaddr *)&t->addr,
			      sizeof(t->addr));
		done += n;
	}
}

static snd_pcm_sframes_t tee_transfer(snd_pcm_extplug_t *ext, const snd_pcm_channel_area_t *dst,
				      snd_pcm_uframes_t dst_off, const snd_pcm_channel_area_t *src,
				      snd_pcm_uframes_t src_off, snd_pcm_uframes_t size)
{
	tee_t *t = ext->private_data;

	snd_pcm_areas_copy(dst, dst_off, src, src_off, ext->channels, size, ext->format);
	send_copy(t, src, src_off, size);
	t->pos += size;
	return size;
}

static int tee_init(snd_pcm_extplug_t *ext) /* called on every prepare: the DAC starts again at frame 0 */
{
	tee_t *t = ext->private_data;

	t->stream++;
	t->pos = 0;
	return 0;
}

static int tee_close(snd_pcm_extplug_t *ext)
{
	tee_t *t = ext->private_data;

	if (t->fd >= 0)
		close(t->fd);
	free(t);
	return 0;
}

static const snd_pcm_extplug_callback_t tee_callback = {
	.transfer = tee_transfer,
	.init = tee_init,
	.close = tee_close,
};

SND_PCM_PLUGIN_DEFINE_FUNC(hydratee)
{
	snd_config_iterator_t i, next;
	snd_config_t *slave = NULL;
	const char *path = "/run/hydrasound/dba_tee.sock";
	struct timespec now;
	tee_t *t;
	int err;

	(void)root;
	snd_config_for_each(i, next, conf) {
		snd_config_t *n = snd_config_iterator_entry(i);
		const char *id;

		if (snd_config_get_id(n, &id) < 0 || !strcmp(id, "comment") || !strcmp(id, "type") || !strcmp(id, "hint"))
			continue;
		if (!strcmp(id, "slave")) {
			slave = n;
			continue;
		}
		if (!strcmp(id, "socket") && snd_config_get_string(n, &path) >= 0)
			continue;
		SNDERR("hydratee: unknown field %s", id);
		return -EINVAL;
	}
	if (!slave) {
		SNDERR("hydratee: no slave configuration");
		return -EINVAL;
	}
	t = calloc(1, sizeof(*t));
	if (!t)
		return -ENOMEM;
	clock_gettime(CLOCK_REALTIME, &now);
	t->stream = (uint32_t)(now.tv_sec * 1000 + now.tv_nsec / 1000000) << 8;
	t->msg[0] = 'B';
	t->addr.sun_family = AF_UNIX;
	strncpy(t->addr.sun_path, path, sizeof(t->addr.sun_path) - 1);
	t->fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_CLOEXEC, 0);
	t->ext.version = SND_PCM_EXTPLUG_VERSION;
	t->ext.name = "Hydra Sound tee";
	t->ext.callback = &tee_callback;
	t->ext.private_data = t;
	err = snd_pcm_extplug_create(&t->ext, name, root, slave, stream, mode);
	if (err < 0) {
		if (t->fd >= 0)
			close(t->fd);
		free(t);
		return err;
	}
	/* The copy must be what the DAC gets: same channels and format on both sides. */
	snd_pcm_extplug_set_param_link(&t->ext, SND_PCM_EXTPLUG_HW_FORMAT, 1);
	snd_pcm_extplug_set_param_link(&t->ext, SND_PCM_EXTPLUG_HW_CHANNELS, 1);
	*pcmp = t->ext.pcm;
	return 0;
}

SND_PCM_PLUGIN_SYMBOL(hydratee);
