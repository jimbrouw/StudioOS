/*
 * coremidi_send.c — Minimal native macOS CoreMIDI Control-Change sender for StudioOS.
 *
 * Replaces Bitfocus Companion's MIDI CC17 relay for triggering RØDECaster Pro II
 * internal microSD recording directly from StudioOS V4 Service with zero external
 * dependencies.
 *
 * Build:
 *   clang -O2 -Wall -Wextra -Werror \
 *     -framework CoreMIDI -framework CoreFoundation \
 *     coremidi_send.c -o coremidi_send
 *
 * Usage:
 *   coremidi_send --list
 *   coremidi_send --match "RODECaster" --cc 17 --value 127 [--channel 1]
 */

#include <CoreFoundation/CoreFoundation.h>
#include <CoreMIDI/CoreMIDI.h>
#include <ctype.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"

static void json_print_escaped(const char *s) {
    putchar('"');
    for (; s && *s; ++s) {
        unsigned char c = (unsigned char)*s;
        if (c == '"' || c == '\\') {
            putchar('\\');
            putchar((char)c);
        } else if (c == '\n') {
            fputs("\\n", stdout);
        } else if (c == '\r') {
            fputs("\\r", stdout);
        } else if (c == '\t') {
            fputs("\\t", stdout);
        } else if (c < 0x20) {
            printf("\\u%04x", c);
        } else {
            putchar((char)c);
        }
    }
    putchar('"');
}

static bool contains_icase(const char *haystack, const char *needle) {
    if (!needle || !*needle) return true;
    if (!haystack) return false;
    size_t nlen = strlen(needle);
    for (const char *p = haystack; *p; ++p) {
        size_t i = 0;
        while (i < nlen && p[i] && tolower((unsigned char)p[i]) == tolower((unsigned char)needle[i])) {
            ++i;
        }
        if (i == nlen) return true;
    }
    return false;
}

static void endpoint_name(MIDIEndpointRef ep, char *buf, size_t buf_size) {
    CFStringRef cf_name = NULL;
    if (MIDIObjectGetStringProperty(ep, kMIDIPropertyDisplayName, &cf_name) != noErr || !cf_name) {
        MIDIObjectGetStringProperty(ep, kMIDIPropertyName, &cf_name);
    }
    if (cf_name) {
        if (!CFStringGetCString(cf_name, buf, (CFIndex)buf_size, kCFStringEncodingUTF8)) {
            snprintf(buf, buf_size, "Unknown MIDI Endpoint");
        }
        CFRelease(cf_name);
    } else {
        snprintf(buf, buf_size, "Unknown MIDI Endpoint");
    }
}

static int cmd_list(void) {
    ItemCount count = MIDIGetNumberOfDestinations();
    fputs("{\"ok\":true,\"destinations\":[", stdout);
    for (ItemCount i = 0; i < count; ++i) {
        MIDIEndpointRef ep = MIDIGetDestination(i);
        char name[256];
        endpoint_name(ep, name, sizeof(name));
        if (i > 0) putchar(',');
        printf("{\"index\":%lu,\"name\":", (unsigned long)i);
        json_print_escaped(name);
        putchar('}');
    }
    fputs("]}\n", stdout);
    return 0;
}

static int cmd_send_cc(const char *match, int channel, int cc, int value) {
    if (channel < 1 || channel > 16 || cc < 0 || cc > 127 || value < 0 || value > 127) {
        fputs("{\"ok\":false,\"sent\":false,\"error\":\"Invalid MIDI channel/cc/value range\"}\n", stdout);
        return 2;
    }

    ItemCount count = MIDIGetNumberOfDestinations();
    MIDIEndpointRef target = 0;
    char matched_name[256] = {0};

    for (ItemCount i = 0; i < count; ++i) {
        MIDIEndpointRef ep = MIDIGetDestination(i);
        char name[256];
        endpoint_name(ep, name, sizeof(name));
        if (contains_icase(name, match)) {
            target = ep;
            snprintf(matched_name, sizeof(matched_name), "%s", name);
            break;
        }
    }

    if (!target) {
        fputs("{\"ok\":false,\"sent\":false,\"error\":\"No matching CoreMIDI destination found\",\"match\":", stdout);
        json_print_escaped(match);
        fputs("}\n", stdout);
        return 1;
    }

    MIDIClientRef client = 0;
    MIDIPortRef out_port = 0;
    OSStatus err = MIDIClientCreate(CFSTR("StudioOSCoreMIDI"), NULL, NULL, &client);
    if (err != noErr) {
        printf("{\"ok\":false,\"sent\":false,\"error\":\"MIDIClientCreate failed (%d)\"}\n", (int)err);
        return 1;
    }
    err = MIDIOutputPortCreate(client, CFSTR("StudioOSCoreMIDIOut"), &out_port);
    if (err != noErr) {
        MIDIClientDispose(client);
        printf("{\"ok\":false,\"sent\":false,\"error\":\"MIDIOutputPortCreate failed (%d)\"}\n", (int)err);
        return 1;
    }

    Byte packet_buf[128];
    MIDIPacketList *packet_list = (MIDIPacketList *)packet_buf;
    MIDIPacket *packet = MIDIPacketListInit(packet_list);
    Byte msg[3] = {
        (Byte)(0xB0 | ((channel - 1) & 0x0F)),
        (Byte)(cc & 0x7F),
        (Byte)(value & 0x7F),
    };
    packet = MIDIPacketListAdd(packet_list, sizeof(packet_buf), packet, 0, sizeof(msg), msg);
    if (!packet) {
        MIDIPortDispose(out_port);
        MIDIClientDispose(client);
        fputs("{\"ok\":false,\"sent\":false,\"error\":\"MIDIPacketListAdd failed\"}\n", stdout);
        return 1;
    }

    err = MIDISend(out_port, target, packet_list);
    /* Give CoreMIDI daemon a brief flush moment before disposing the port. */
    usleep(30000);
    MIDIPortDispose(out_port);
    MIDIClientDispose(client);

    if (err != noErr) {
        printf("{\"ok\":false,\"error\":\"MIDISend failed (%d)\"}\n", (int)err);
        return 1;
    }

    fputs("{\"ok\":true,\"sent\":true,\"endpoint\":", stdout);
    json_print_escaped(matched_name);
    printf(",\"channel\":%d,\"cc\":%d,\"value\":%d}\n", channel, cc, value);
    return 0;
}

int main(int argc, char **argv) {
    bool list_only = false;
    const char *match = "RODECaster";
    int channel = 1;
    int cc = 17;
    int value = 127;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--list") == 0) {
            list_only = true;
        } else if (strcmp(argv[i], "--match") == 0 && i + 1 < argc) {
            match = argv[++i];
        } else if (strcmp(argv[i], "--channel") == 0 && i + 1 < argc) {
            channel = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--cc") == 0 && i + 1 < argc) {
            cc = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--value") == 0 && i + 1 < argc) {
            value = atoi(argv[++i]);
        } else {
            fprintf(stderr, "Usage: %s [--list] [--match NAME] [--channel 1-16] [--cc 0-127] [--value 0-127]\n", argv[0]);
            return 2;
        }
    }

    if (list_only) {
        return cmd_list();
    }
    return cmd_send_cc(match, channel, cc, value);
}

#pragma clang diagnostic pop
