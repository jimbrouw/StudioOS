/*
 * coreaudio_capture.c — Real-time CoreAudio HAL multitrack capture helper.
 *
 * Replaces FFmpeg's AVFoundation demuxer (which overwrites a single-slot
 * CMSampleBufferRef whenever the read loop is delayed, silently discarding
 * audio samples under load or background priority).
 *
 * Architecture:
 *   - Enumerates CoreAudio input devices in milliseconds without probing
 *     video/CMIO plugins (`--list-devices`).
 *   - Registers a real-time CoreAudio HAL IOProc (`AudioDeviceCreateIOProcID`)
 *     that performs zero locks, zero allocations, and zero syscalls, writing
 *     interleaved native-endian Float32 PCM into a pre-allocated lock-free
 *     SPSC ring buffer (default 16 seconds).
 *   - Drains the ring buffer from the main thread to stdout as raw f32le PCM
 *     for FFmpeg's filter graph (4-stem WAV split + silencedetect).
 *   - Monitors device disconnect, sample-rate/layout changes, callback stalls,
 *     and ring-buffer overruns; emits READY and STATS JSON lines on stderr.
 *
 * Build:
 *   clang -O2 -Wall -Wextra -Werror -framework CoreAudio -framework CoreFoundation \
 *       coreaudio_capture.c -o coreaudio_capture
 */

#include <CoreAudio/CoreAudio.h>
#include <CoreFoundation/CoreFoundation.h>
#include <errno.h>
#include <math.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <time.h>
#include <unistd.h>

static const AudioObjectPropertyElement kMainElement = 0;

static volatile sig_atomic_t g_stop = 0;

static void handle_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

static double monotonic_seconds(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static bool cfstring_to_utf8(CFStringRef str, char *buf, size_t size) {
    if (!str || size == 0) {
        return false;
    }
    return CFStringGetCString(str, buf, (CFIndex)size, kCFStringEncodingUTF8) != 0;
}

static void print_json_string(FILE *out, const char *s) {
    fputc('"', out);
    for (const unsigned char *p = (const unsigned char *)s; *p; ++p) {
        if (*p == '"' || *p == '\\') {
            fputc('\\', out);
            fputc(*p, out);
        } else if (*p == '\n') {
            fputs("\\n", out);
        } else if (*p == '\r') {
            fputs("\\r", out);
        } else if (*p == '\t') {
            fputs("\\t", out);
        } else if (*p < 0x20) {
            fprintf(out, "\\u%04x", *p);
        } else {
            fputc(*p, out);
        }
    }
    fputc('"', out);
}

static uint32_t get_input_channels(AudioDeviceID device_id) {
    AudioObjectPropertyAddress addr = {
        kAudioDevicePropertyStreamConfiguration,
        kAudioDevicePropertyScopeInput,
        kMainElement
    };
    UInt32 size = 0;
    if (AudioObjectGetPropertyDataSize(device_id, &addr, 0, NULL, &size) != noErr || size == 0) {
        return 0;
    }
    AudioBufferList *list = (AudioBufferList *)malloc(size);
    if (!list) {
        return 0;
    }
    uint32_t channels = 0;
    if (AudioObjectGetPropertyData(device_id, &addr, 0, NULL, &size, list) == noErr) {
        for (UInt32 i = 0; i < list->mNumberBuffers; ++i) {
            channels += list->mBuffers[i].mNumberChannels;
        }
    }
    free(list);
    return channels;
}

static double get_nominal_sample_rate(AudioDeviceID device_id) {
    AudioObjectPropertyAddress addr = {
        kAudioDevicePropertyNominalSampleRate,
        kAudioObjectPropertyScopeGlobal,
        kMainElement
    };
    Float64 rate = 0.0;
    UInt32 size = sizeof(rate);
    if (AudioObjectGetPropertyData(device_id, &addr, 0, NULL, &size, &rate) != noErr) {
        return 0.0;
    }
    return (double)rate;
}

static bool get_device_is_alive(AudioDeviceID device_id) {
    AudioObjectPropertyAddress addr = {
        kAudioDevicePropertyDeviceIsAlive,
        kAudioObjectPropertyScopeGlobal,
        kMainElement
    };
    UInt32 alive = 0;
    UInt32 size = sizeof(alive);
    if (AudioObjectGetPropertyData(device_id, &addr, 0, NULL, &size, &alive) != noErr) {
        return false;
    }
    return alive != 0;
}

static bool get_device_string(
    AudioDeviceID device_id,
    AudioObjectPropertySelector selector,
    char *buf,
    size_t size
) {
    AudioObjectPropertyAddress addr = {
        selector,
        kAudioObjectPropertyScopeGlobal,
        kMainElement
    };
    CFStringRef cf = NULL;
    UInt32 prop_size = sizeof(cf);
    if (AudioObjectGetPropertyData(device_id, &addr, 0, NULL, &prop_size, &cf) != noErr || !cf) {
        return false;
    }
    bool ok = cfstring_to_utf8(cf, buf, size);
    CFRelease(cf);
    return ok;
}

static bool validate_input_stream_formats(AudioDeviceID device_id) {
    AudioObjectPropertyAddress addr = {
        kAudioDevicePropertyStreams,
        kAudioDevicePropertyScopeInput,
        kMainElement
    };
    UInt32 size = 0;
    if (AudioObjectGetPropertyDataSize(device_id, &addr, 0, NULL, &size) != noErr || size == 0) {
        fprintf(stderr, "ERROR: audio device has no CoreAudio input streams\n");
        return false;
    }
    UInt32 count = size / sizeof(AudioStreamID);
    AudioStreamID *streams = (AudioStreamID *)malloc(size);
    if (!streams) {
        fprintf(stderr, "ERROR: out of memory inspecting input streams\n");
        return false;
    }
    bool ok = true;
    if (AudioObjectGetPropertyData(device_id, &addr, 0, NULL, &size, streams) != noErr) {
        fprintf(stderr, "ERROR: failed to query CoreAudio input streams\n");
        free(streams);
        return false;
    }
    AudioObjectPropertyAddress fmt_addr = {
        kAudioStreamPropertyVirtualFormat,
        kAudioObjectPropertyScopeGlobal,
        kMainElement
    };
    for (UInt32 i = 0; i < count; ++i) {
        AudioStreamBasicDescription asbd;
        UInt32 fmt_size = sizeof(asbd);
        if (AudioObjectGetPropertyData(streams[i], &fmt_addr, 0, NULL, &fmt_size, &asbd) != noErr) {
            continue;
        }
        bool is_float32 = (asbd.mFormatID == kAudioFormatLinearPCM) &&
                          ((asbd.mFormatFlags & kAudioFormatFlagIsFloat) != 0) &&
                          (asbd.mBitsPerChannel == 32);
        if (!is_float32) {
            fprintf(
                stderr,
                "ERROR: unsupported CoreAudio input stream format (formatID=0x%08x flags=0x%08x bits=%u)\n",
                (unsigned)asbd.mFormatID,
                (unsigned)asbd.mFormatFlags,
                (unsigned)asbd.mBitsPerChannel
            );
            ok = false;
            break;
        }
    }
    free(streams);
    return ok;
}

static int list_devices(void) {
    AudioObjectPropertyAddress addr = {
        kAudioHardwarePropertyDevices,
        kAudioObjectPropertyScopeGlobal,
        kMainElement
    };
    UInt32 size = 0;
    OSStatus status = AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &addr, 0, NULL, &size);
    if (status != noErr) {
        fprintf(stderr, "ERROR: AudioObjectGetPropertyDataSize failed: %d\n", (int)status);
        return 1;
    }
    UInt32 count = size / sizeof(AudioDeviceID);
    AudioDeviceID *devices = count ? (AudioDeviceID *)malloc(size) : NULL;
    if (count && !devices) {
        fprintf(stderr, "ERROR: out of memory listing CoreAudio devices\n");
        return 1;
    }
    if (count) {
        status = AudioObjectGetPropertyData(kAudioObjectSystemObject, &addr, 0, NULL, &size, devices);
        if (status != noErr) {
            free(devices);
            fprintf(stderr, "ERROR: AudioObjectGetPropertyData failed: %d\n", (int)status);
            return 1;
        }
    }
    fputc('[', stdout);
    bool first = true;
    for (UInt32 i = 0; i < count; ++i) {
        uint32_t channels = get_input_channels(devices[i]);
        if (channels == 0) {
            continue;
        }
        char name[512] = "";
        char uid[512] = "";
        get_device_string(devices[i], kAudioObjectPropertyName, name, sizeof(name));
        get_device_string(devices[i], kAudioDevicePropertyDeviceUID, uid, sizeof(uid));
        double rate = get_nominal_sample_rate(devices[i]);
        if (!first) {
            fputc(',', stdout);
        }
        first = false;
        fprintf(stdout, "{\"id\":%u,\"uid\":", (unsigned)devices[i]);
        print_json_string(stdout, uid);
        fputs(",\"name\":", stdout);
        print_json_string(stdout, name);
        fprintf(stdout, ",\"channels\":%u,\"sample_rate\":%.0f}", (unsigned)channels, rate);
    }
    fputs("]\n", stdout);
    fflush(stdout);
    free(devices);
    return 0;
}

typedef struct {
    float *ring;
    uint64_t ring_frames;
    uint32_t channels;
    double sample_rate;
    AudioDeviceID device_id;
    atomic_uint_fast64_t write_frames;
    atomic_uint_fast64_t read_frames;
    atomic_uint_fast64_t dropped_frames;
    atomic_uint_fast64_t callbacks;
    atomic_int device_died;
    atomic_int format_changed;
} CaptureCtx;

static OSStatus property_listener(
    AudioObjectID inObjectID,
    UInt32 inNumberAddresses,
    const AudioObjectPropertyAddress *inAddresses,
    void *inClientData
) {
    CaptureCtx *ctx = (CaptureCtx *)inClientData;
    for (UInt32 i = 0; i < inNumberAddresses; ++i) {
        AudioObjectPropertySelector sel = inAddresses[i].mSelector;
        if (sel == kAudioDevicePropertyDeviceIsAlive) {
            if (!get_device_is_alive(inObjectID)) {
                atomic_store_explicit(&ctx->device_died, 1, memory_order_release);
            }
        } else if (sel == kAudioDevicePropertyNominalSampleRate) {
            double rate = get_nominal_sample_rate(inObjectID);
            if (rate > 0.0 && fabs(rate - ctx->sample_rate) > 0.5) {
                atomic_store_explicit(&ctx->format_changed, 1, memory_order_release);
            }
        } else if (sel == kAudioDevicePropertyStreamConfiguration) {
            uint32_t ch = get_input_channels(inObjectID);
            if (ch != ctx->channels) {
                atomic_store_explicit(&ctx->format_changed, 2, memory_order_release);
            }
        }
    }
    return kAudioHardwareNoError;
}

static OSStatus io_proc(
    AudioDeviceID inDevice,
    const AudioTimeStamp *inNow,
    const AudioBufferList *inInputData,
    const AudioTimeStamp *inInputTime,
    AudioBufferList *outOutputData,
    const AudioTimeStamp *inOutputTime,
    void *inClientData
) {
    (void)inDevice;
    (void)inNow;
    (void)inInputTime;
    (void)outOutputData;
    (void)inOutputTime;

    CaptureCtx *ctx = (CaptureCtx *)inClientData;
    if (!inInputData || inInputData->mNumberBuffers == 0) {
        return kAudioHardwareNoError;
    }

    uint32_t nframes = 0;
    for (UInt32 b = 0; b < inInputData->mNumberBuffers; ++b) {
        const AudioBuffer *buf = &inInputData->mBuffers[b];
        if (buf->mData && buf->mNumberChannels > 0 && buf->mDataByteSize > 0) {
            nframes = buf->mDataByteSize / (buf->mNumberChannels * (UInt32)sizeof(float));
            break;
        }
    }
    if (nframes == 0) {
        return kAudioHardwareNoError;
    }

    atomic_fetch_add_explicit(&ctx->callbacks, 1, memory_order_relaxed);

    uint64_t r = atomic_load_explicit(&ctx->read_frames, memory_order_acquire);
    uint64_t w = atomic_load_explicit(&ctx->write_frames, memory_order_relaxed);
    uint64_t used = w - r;
    uint64_t avail = (used < ctx->ring_frames) ? (ctx->ring_frames - used) : 0;
    uint32_t to_write = (nframes <= avail) ? nframes : (uint32_t)avail;
    if (to_write < nframes) {
        atomic_fetch_add_explicit(&ctx->dropped_frames, (uint64_t)(nframes - to_write), memory_order_relaxed);
    }
    if (to_write == 0) {
        return kAudioHardwareNoError;
    }

    uint32_t ch = ctx->channels;
    uint64_t start_idx = w % ctx->ring_frames;

    if (inInputData->mNumberBuffers == 1 &&
        inInputData->mBuffers[0].mData != NULL &&
        inInputData->mBuffers[0].mNumberChannels == ch &&
        inInputData->mBuffers[0].mDataByteSize >= (UInt32)(to_write * ch * sizeof(float))) {
        const float *src = (const float *)inInputData->mBuffers[0].mData;
        uint64_t first_part = ctx->ring_frames - start_idx;
        if (first_part > to_write) {
            first_part = to_write;
        }
        memcpy(&ctx->ring[start_idx * ch], src, (size_t)(first_part * ch) * sizeof(float));
        if (to_write > first_part) {
            uint64_t second_part = to_write - first_part;
            memcpy(&ctx->ring[0], src + first_part * ch, (size_t)(second_part * ch) * sizeof(float));
        }
    } else {
        for (uint32_t f = 0; f < to_write; ++f) {
            uint64_t idx = (start_idx + f) % ctx->ring_frames;
            float *dst = &ctx->ring[idx * ch];
            uint32_t dst_ch = 0;
            for (UInt32 b = 0; b < inInputData->mNumberBuffers && dst_ch < ch; ++b) {
                const AudioBuffer *buf = &inInputData->mBuffers[b];
                uint32_t bch = buf->mNumberChannels;
                if (buf->mData && buf->mDataByteSize >= (UInt32)((f + 1) * bch * sizeof(float))) {
                    const float *src = ((const float *)buf->mData) + (size_t)f * bch;
                    for (uint32_t c = 0; c < bch && dst_ch < ch; ++c) {
                        dst[dst_ch++] = src[c];
                    }
                } else {
                    for (uint32_t c = 0; c < bch && dst_ch < ch; ++c) {
                        dst[dst_ch++] = 0.0f;
                    }
                }
            }
            while (dst_ch < ch) {
                dst[dst_ch++] = 0.0f;
            }
        }
    }

    atomic_store_explicit(&ctx->write_frames, w + to_write, memory_order_release);
    return kAudioHardwareNoError;
}

static bool write_all(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    while (len > 0) {
        ssize_t n = write(fd, p, len);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        p += n;
        len -= (size_t)n;
    }
    return true;
}

#define MAX_METER_CHANNELS 32

typedef struct {
    float peak[MAX_METER_CHANNELS];
    double sum_sq[MAX_METER_CHANNELS];
    uint64_t frames;
    uint64_t interval_frames;
    uint32_t channels;
    bool monitor_only;
} MeterState;

static double amp_to_db(double amp) {
    if (amp <= 1.58489319e-5) { /* -96 dBFS */
        return -96.0;
    }
    double db = 20.0 * log10(amp);
    if (db < -96.0) return -96.0;
    if (db > 0.0) return 0.0;
    return db;
}

static void meter_emit(MeterState *m, uint64_t total_frames, uint64_t dropped_frames, double sample_rate) {
    if (m->frames == 0 || m->channels == 0) {
        return;
    }
    uint32_t count = m->channels < MAX_METER_CHANNELS ? m->channels : MAX_METER_CHANNELS;
    double elapsed = sample_rate > 0.0 ? (double)total_frames / sample_rate : 0.0;
    fprintf(
        stderr,
        "LEVELS {\"elapsed_sec\":%.3f,\"dropped_frames\":%llu,\"monitor_only\":%s,\"peaks_db\":[",
        elapsed,
        (unsigned long long)dropped_frames,
        m->monitor_only ? "true" : "false"
    );
    for (uint32_t c = 0; c < count; ++c) {
        if (c > 0) fputc(',', stderr);
        fprintf(stderr, "%.1f", amp_to_db((double)m->peak[c]));
    }
    fputs("],\"rms_db\":[", stderr);
    for (uint32_t c = 0; c < count; ++c) {
        if (c > 0) fputc(',', stderr);
        double rms = sqrt(m->sum_sq[c] / (double)m->frames);
        fprintf(stderr, "%.1f", amp_to_db(rms));
    }
    fputs("]}\n", stderr);
    fflush(stderr);
    for (uint32_t c = 0; c < count; ++c) {
        m->peak[c] = 0.0f;
        m->sum_sq[c] = 0.0;
    }
    m->frames = 0;
}

static void meter_accumulate(MeterState *m, const float *data, uint64_t nframes,
                             uint32_t stride_ch, uint64_t total_frames_after,
                             uint64_t dropped_frames, double sample_rate) {
    if (m->interval_frames == 0 || nframes == 0) {
        return;
    }
    uint32_t count = stride_ch < MAX_METER_CHANNELS ? stride_ch : MAX_METER_CHANNELS;
    for (uint64_t f = 0; f < nframes; ++f) {
        const float *frame = data + (size_t)f * stride_ch;
        for (uint32_t c = 0; c < count; ++c) {
            float v = fabsf(frame[c]);
            if (v > m->peak[c]) {
                m->peak[c] = v;
            }
            m->sum_sq[c] += (double)frame[c] * (double)frame[c];
        }
    }
    m->frames += nframes;
    if (m->frames >= m->interval_frames) {
        meter_emit(m, total_frames_after, dropped_frames, sample_rate);
    }
}

static bool drain_ring(CaptureCtx *ctx, bool *pipe_err, bool monitor_only, MeterState *meter) {
    uint64_t w = atomic_load_explicit(&ctx->write_frames, memory_order_acquire);
    uint64_t r = atomic_load_explicit(&ctx->read_frames, memory_order_relaxed);
    if (r >= w) {
        return false;
    }
    uint32_t ch = ctx->channels;
    while (r < w) {
        uint64_t idx = r % ctx->ring_frames;
        uint64_t chunk = w - r;
        if (idx + chunk > ctx->ring_frames) {
            chunk = ctx->ring_frames - idx;
        }
        const float *slice = &ctx->ring[idx * ch];
        if (!monitor_only) {
            if (!write_all(STDOUT_FILENO, slice, (size_t)(chunk * ch) * sizeof(float))) {
                *pipe_err = true;
                return true;
            }
        }
        r += chunk;
        atomic_store_explicit(&ctx->read_frames, r, memory_order_release);
        if (meter != NULL) {
            uint64_t dropped = atomic_load_explicit(&ctx->dropped_frames, memory_order_relaxed);
            meter_accumulate(meter, slice, chunk, ch, r, dropped, ctx->sample_rate);
        }
    }
    return true;
}

static AudioDeviceID find_device(const char *uid_arg, const char *match_arg) {
    AudioObjectPropertyAddress addr = {
        kAudioHardwarePropertyDevices,
        kAudioObjectPropertyScopeGlobal,
        kMainElement
    };
    UInt32 size = 0;
    if (AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &addr, 0, NULL, &size) != noErr || size == 0) {
        return kAudioObjectUnknown;
    }
    UInt32 count = size / sizeof(AudioDeviceID);
    AudioDeviceID *devices = (AudioDeviceID *)malloc(size);
    if (!devices) {
        return kAudioObjectUnknown;
    }
    AudioDeviceID found = kAudioObjectUnknown;
    uint32_t best_channels = 0;
    bool found_exact = false;
    if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &addr, 0, NULL, &size, devices) == noErr) {
        for (UInt32 i = 0; i < count; ++i) {
            uint32_t ch = get_input_channels(devices[i]);
            if (ch == 0) {
                continue;
            }
            char uid[512] = "";
            char name[512] = "";
            get_device_string(devices[i], kAudioDevicePropertyDeviceUID, uid, sizeof(uid));
            get_device_string(devices[i], kAudioObjectPropertyName, name, sizeof(name));
            if (uid_arg && strcmp(uid, uid_arg) == 0) {
                found = devices[i];
                break;
            }
            if (match_arg && strcasestr(name, match_arg) != NULL) {
                bool exact = (strcasecmp(name, match_arg) == 0);
                if (found == kAudioObjectUnknown || (exact && !found_exact) || (exact == found_exact && ch > best_channels)) {
                    found = devices[i];
                    best_channels = ch;
                    found_exact = exact;
                }
            }
        }
    }
    free(devices);
    return found;
}

int main(int argc, char **argv) {
    signal(SIGINT, handle_signal);
    signal(SIGTERM, handle_signal);
    signal(SIGPIPE, SIG_IGN);

    /* Ensure CoreAudio delivers property listeners on its own thread (no CFRunLoop needed). */
    CFRunLoopRef run_loop = NULL;
    AudioObjectPropertyAddress rl_addr = {
        kAudioHardwarePropertyRunLoop,
        kAudioObjectPropertyScopeGlobal,
        kMainElement
    };
    AudioObjectSetPropertyData(kAudioObjectSystemObject, &rl_addr, 0, NULL, sizeof(run_loop), &run_loop);

    if (argc >= 2 && strcmp(argv[1], "--list-devices") == 0) {
        return list_devices();
    }

    const char *uid_arg = NULL;
    const char *match_arg = NULL;
    uint32_t expected_channels = 0;
    double expected_sample_rate = 0.0;
    double buffer_seconds = 16.0;
    bool buffer_seconds_set = false;
    double stall_timeout = 5.0;
    double meter_interval_ms = 100.0;
    bool monitor_only = false;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--device-uid") == 0 && i + 1 < argc) {
            uid_arg = argv[++i];
        } else if (strcmp(argv[i], "--device-match") == 0 && i + 1 < argc) {
            match_arg = argv[++i];
        } else if (strcmp(argv[i], "--expected-channels") == 0 && i + 1 < argc) {
            expected_channels = (uint32_t)strtoul(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--expected-sample-rate") == 0 && i + 1 < argc) {
            expected_sample_rate = strtod(argv[++i], NULL);
        } else if (strcmp(argv[i], "--buffer-seconds") == 0 && i + 1 < argc) {
            buffer_seconds = strtod(argv[++i], NULL);
            buffer_seconds_set = true;
        } else if (strcmp(argv[i], "--stall-timeout") == 0 && i + 1 < argc) {
            stall_timeout = strtod(argv[++i], NULL);
        } else if (strcmp(argv[i], "--meter-interval-ms") == 0 && i + 1 < argc) {
            meter_interval_ms = strtod(argv[++i], NULL);
        } else if (strcmp(argv[i], "--monitor-only") == 0) {
            monitor_only = true;
        }
    }

    if (monitor_only && !buffer_seconds_set) {
        buffer_seconds = 4.0;
    }

    if (!uid_arg && !match_arg) {
        fprintf(stderr, "ERROR: specify --list-devices, --device-uid, or --device-match\n");
        return 2;
    }
    if (buffer_seconds < 4.0) {
        buffer_seconds = 4.0;
    } else if (buffer_seconds > 60.0) {
        buffer_seconds = 60.0;
    }
    if (stall_timeout < 1.0) {
        stall_timeout = 1.0;
    }

    AudioDeviceID dev = find_device(uid_arg, match_arg);
    if (dev == kAudioObjectUnknown) {
        fprintf(stderr, "ERROR: CoreAudio input device not found\n");
        return 2;
    }

    uint32_t channels = get_input_channels(dev);
    double sample_rate = get_nominal_sample_rate(dev);
    char name[512] = "";
    char uid[512] = "";
    get_device_string(dev, kAudioObjectPropertyName, name, sizeof(name));
    get_device_string(dev, kAudioDevicePropertyDeviceUID, uid, sizeof(uid));

    if (channels == 0 || sample_rate <= 0.0) {
        fprintf(stderr, "ERROR: invalid CoreAudio device parameters (channels=%u sample_rate=%.0f)\n",
                (unsigned)channels, sample_rate);
        return 3;
    }
    if (expected_channels > 0 && channels != expected_channels) {
        fprintf(stderr, "ERROR: device channel count changed (expected %u, got %u)\n",
                (unsigned)expected_channels, (unsigned)channels);
        return 3;
    }
    if (expected_sample_rate > 0.0 && fabs(sample_rate - expected_sample_rate) > 0.5) {
        fprintf(stderr, "ERROR: device sample rate changed (expected %.0f, got %.0f)\n",
                expected_sample_rate, sample_rate);
        return 3;
    }
    if (!validate_input_stream_formats(dev)) {
        return 3;
    }

    CaptureCtx ctx;
    memset(&ctx, 0, sizeof(ctx));
    ctx.channels = channels;
    ctx.sample_rate = sample_rate;
    ctx.device_id = dev;
    ctx.ring_frames = (uint64_t)llround(sample_rate * buffer_seconds);
    if (ctx.ring_frames < 4096) {
        ctx.ring_frames = 4096;
    }
    ctx.ring = (float *)calloc((size_t)(ctx.ring_frames * channels), sizeof(float));
    if (!ctx.ring) {
        fprintf(stderr, "ERROR: ring buffer allocation failed (%llu frames x %u ch)\n",
                (unsigned long long)ctx.ring_frames, (unsigned)channels);
        return 4;
    }

    AudioObjectPropertyAddress alive_addr = {
        kAudioDevicePropertyDeviceIsAlive, kAudioObjectPropertyScopeGlobal, kMainElement
    };
    AudioObjectPropertyAddress rate_addr = {
        kAudioDevicePropertyNominalSampleRate, kAudioObjectPropertyScopeGlobal, kMainElement
    };
    AudioObjectPropertyAddress cfg_addr = {
        kAudioDevicePropertyStreamConfiguration, kAudioDevicePropertyScopeInput, kMainElement
    };
    AudioObjectAddPropertyListener(dev, &alive_addr, property_listener, &ctx);
    AudioObjectAddPropertyListener(dev, &rate_addr, property_listener, &ctx);
    AudioObjectAddPropertyListener(dev, &cfg_addr, property_listener, &ctx);

    AudioDeviceIOProcID proc_id = NULL;
    OSStatus st = AudioDeviceCreateIOProcID(dev, io_proc, &ctx, &proc_id);
    if (st != noErr) {
        fprintf(stderr, "ERROR: AudioDeviceCreateIOProcID failed: %d\n", (int)st);
        AudioObjectRemovePropertyListener(dev, &alive_addr, property_listener, &ctx);
        AudioObjectRemovePropertyListener(dev, &rate_addr, property_listener, &ctx);
        AudioObjectRemovePropertyListener(dev, &cfg_addr, property_listener, &ctx);
        free(ctx.ring);
        return 5;
    }

    st = AudioDeviceStart(dev, proc_id);
    if (st != noErr) {
        fprintf(stderr, "ERROR: AudioDeviceStart failed: %d\n", (int)st);
        AudioDeviceDestroyIOProcID(dev, proc_id);
        AudioObjectRemovePropertyListener(dev, &alive_addr, property_listener, &ctx);
        AudioObjectRemovePropertyListener(dev, &rate_addr, property_listener, &ctx);
        AudioObjectRemovePropertyListener(dev, &cfg_addr, property_listener, &ctx);
        free(ctx.ring);
        return 6;
    }

    fprintf(stderr, "READY {\"id\":%u,\"uid\":", (unsigned)dev);
    print_json_string(stderr, uid);
    fputs(",\"name\":", stderr);
    print_json_string(stderr, name);
    fprintf(stderr, ",\"channels\":%u,\"sample_rate\":%.0f,\"buffer_seconds\":%.1f}\n",
            (unsigned)channels, sample_rate, buffer_seconds);
    fflush(stderr);

    MeterState meter;
    memset(&meter, 0, sizeof(meter));
    meter.channels = channels;
    meter.monitor_only = monitor_only;
    if (meter_interval_ms > 0.0 && sample_rate > 0.0) {
        meter.interval_frames = (uint64_t)llround(sample_rate * (meter_interval_ms / 1000.0));
        if (meter.interval_frames < 512) {
            meter.interval_frames = 512;
        }
    }

    bool pipe_err = false;
    bool stalled = false;
    uint64_t last_callbacks = 0;
    uint64_t last_reported_dropped = 0;
    double last_activity = monotonic_seconds();

    while (!g_stop && !pipe_err) {
        if (atomic_load_explicit(&ctx.device_died, memory_order_acquire)) {
            fprintf(stderr, "ERROR: CoreAudio device disconnected during capture\n");
            break;
        }
        int fmt_changed = atomic_load_explicit(&ctx.format_changed, memory_order_acquire);
        if (fmt_changed != 0) {
            fprintf(stderr, "ERROR: CoreAudio device %s changed during capture\n",
                    fmt_changed == 1 ? "sample rate" : "channel configuration");
            break;
        }

        bool wrote = drain_ring(&ctx, &pipe_err, monitor_only, &meter);
        uint64_t cbs = atomic_load_explicit(&ctx.callbacks, memory_order_relaxed);
        double now = monotonic_seconds();
        if (cbs != last_callbacks) {
            last_callbacks = cbs;
            last_activity = now;
        } else if (now - last_activity >= stall_timeout) {
            stalled = true;
            fprintf(stderr, "ERROR: CoreAudio callbacks stalled for %.1fs (callbacks=%llu)\n",
                    now - last_activity, (unsigned long long)cbs);
            break;
        }

        uint64_t dropped = atomic_load_explicit(&ctx.dropped_frames, memory_order_relaxed);
        if (dropped > last_reported_dropped) {
            fprintf(stderr, "WARNING: CoreAudio ring buffer overrun (dropped_frames=%llu)\n",
                    (unsigned long long)dropped);
            fflush(stderr);
            last_reported_dropped = dropped;
        }

        if (!wrote) {
            usleep(4000);
        }
    }

    AudioDeviceStop(dev, proc_id);
    AudioDeviceDestroyIOProcID(dev, proc_id);
    AudioObjectRemovePropertyListener(dev, &alive_addr, property_listener, &ctx);
    AudioObjectRemovePropertyListener(dev, &rate_addr, property_listener, &ctx);
    AudioObjectRemovePropertyListener(dev, &cfg_addr, property_listener, &ctx);

    if (!pipe_err) {
        drain_ring(&ctx, &pipe_err, monitor_only, &meter);
    }

    uint64_t written = atomic_load_explicit(&ctx.read_frames, memory_order_relaxed);
    uint64_t dropped = atomic_load_explicit(&ctx.dropped_frames, memory_order_relaxed);
    uint64_t cbs = atomic_load_explicit(&ctx.callbacks, memory_order_relaxed);
    int died = atomic_load_explicit(&ctx.device_died, memory_order_acquire);
    int fmt_changed = atomic_load_explicit(&ctx.format_changed, memory_order_acquire);

    fprintf(
        stderr,
        "STATS {\"frames_written\":%llu,\"dropped_frames\":%llu,\"callbacks\":%llu,"
        "\"sample_rate\":%.0f,\"channels\":%u,\"duration_sec\":%.6f,"
        "\"device_died\":%s,\"format_changed\":%s,\"stalled\":%s}\n",
        (unsigned long long)written,
        (unsigned long long)dropped,
        (unsigned long long)cbs,
        sample_rate,
        (unsigned)channels,
        sample_rate > 0.0 ? (double)written / sample_rate : 0.0,
        died ? "true" : "false",
        fmt_changed ? "true" : "false",
        stalled ? "true" : "false"
    );
    fflush(stderr);
    free(ctx.ring);

    if (died) return 7;
    if (fmt_changed) return 8;
    if (stalled) return 9;
    if (pipe_err) return 10;
    return 0;
}
