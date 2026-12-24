// Stands in for hidapi and libsensors, so that the real daemon source can run
// without a cooler. Linked instead of both libraries, never next to them.
//
// Everything is driven through small files in the "stub" directory under the
// daemon's working directory, read again on every call. tests/daemon_harness.py
// writes them; it documents what each one does.

#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <hidapi/hidapi.h>
#include <sensors/sensors.h>
#include <sensors/error.h>

#define STUB(name) "stub/" name

struct hid_device_ {
    int plugged;
};

static char speeds_reply[65];
static int speeds_pending = 0;

// Adds a line to a file the harness reads
static void log_line(const char *path, const char *text)
{
    FILE *f = fopen(path, "a");

    if (f != NULL) {
        fprintf(f, "%s\n", text);
        fclose(f);
    }
}

// The same, starting with the time
static void log_event(const char *path, const char *text)
{
    char line[256];
    struct timespec now;

    clock_gettime(CLOCK_MONOTONIC, &now);
    snprintf(line, sizeof(line), "%ld %s", now.tv_sec * 1000L + now.tv_nsec / 1000000L, text);
    log_line(path, line);
}

// Returns the number of fields read, or 0 if the file is missing
static int read_file(const char *path, const char *format, ...)
{
    va_list args;
    FILE *f = fopen(path, "r");
    int n;

    if (f == NULL)
        return 0;
    va_start(args, format);
    n = vfscanf(f, format, args);
    va_end(args);
    fclose(f);
    return (n < 0) ? 0 : n;
}

// Which time the cooler is plugged in, counted from 1, or 0 while it's absent
static int plugged(void)
{
    int n = 0;

    read_file(STUB("plugged"), "%d", &n);
    return n;
}

// As with a real hidraw device, a handle doesn't survive being unplugged
static int alive(const hid_device *dev)
{
    return (dev != NULL) && (dev->plugged == plugged());
}

// Whether the test wants this write to fail
static int must_fail(int report)
{
    static int current_order = 0, seen = 0;
    int order, wanted, skip, count, index;

    if (read_file(STUB("fail"), "%d %x %d %d", &order, (unsigned int *)&wanted, &skip, &count) != 4)
        return 0;
    if (order != current_order) {
        current_order = order;
        seen = 0;
    }
    if ((wanted != 0) && (wanted != report))
        return 0;
    index = seen++;
    return (index >= skip) && ((count < 0) || (index < skip + count));
}

int HID_API_EXPORT hid_init(void)
{
    return 0;
}

int HID_API_EXPORT hid_exit(void)
{
    return 0;
}

HID_API_EXPORT hid_device *HID_API_CALL hid_open(unsigned short vendor_id,
                                                unsigned short product_id,
                                                const wchar_t *serial_number)
{
    hid_device *dev;

    (void)serial_number;
    if ((vendor_id != 0x0db0) || (product_id != 0x6a05) || (plugged() == 0)) {
        log_event(STUB("handles"), "absent");
        return NULL;
    }
    dev = malloc(sizeof(*dev));
    if (dev != NULL)
        dev->plugged = plugged();
    speeds_pending = 0;
    log_event(STUB("handles"), "open");
    return dev;
}

void HID_API_EXPORT hid_close(hid_device *dev)
{
    log_event(STUB("handles"), "close");
    free(dev);
}

int HID_API_EXPORT hid_write(hid_device *dev, const unsigned char *data, size_t length)
{
    char line[200];
    int rpm[5], i, len;
    int ok = alive(dev) && !must_fail(data[1]);

    len = snprintf(line, sizeof(line), "%s ", ok ? "ok" : "failed");
    for (i = 0; i < (int)length; i++)
        len += snprintf(line + len, sizeof(line) - len, "%02x", data[i]);
    log_event(STUB("reports"), line);
    if (!ok)
        return -1;

    if ((data[1] == 0x31) && (read_file(STUB("speeds"), "%d %d %d %d %d", &rpm[0], &rpm[1],
                                        &rpm[2], &rpm[3], &rpm[4]) == 5)) {
        memset(speeds_reply, 0, sizeof(speeds_reply));
        speeds_reply[0] = (char)0xD0;
        speeds_reply[1] = 0x31;
        for (i = 0; i < 5; i++) {
            speeds_reply[2 + i * 2] = (char)(rpm[i] & 0xFF);
            speeds_reply[3 + i * 2] = (char)((rpm[i] >> 8) & 0xFF);
        }
        speeds_pending = 1;
    }
    return (int)length;
}

int HID_API_EXPORT hid_read_timeout(hid_device *dev, unsigned char *data, size_t length,
                                    int milliseconds)
{
    (void)milliseconds;
    if (!alive(dev))
        return -1;
    if (!speeds_pending)
        return 0;
    speeds_pending = 0;
    if (length > sizeof(speeds_reply))
        length = sizeof(speeds_reply);
    memcpy(data, speeds_reply, length);
    return (int)length;
}

int sensors_init(FILE *input)
{
    (void)input;
    return 0;
}

void sensors_cleanup(void)
{
}

const sensors_chip_name *sensors_get_detected_chips(const sensors_chip_name *match, int *nr)
{
    static char prefix[32];
    static sensors_chip_name chip = { .prefix = prefix };

    (void)match;
    if (((*nr)++ > 0) || (read_file(STUB("chip"), "%31s", prefix) != 1))
        return NULL;
    return &chip;
}

const sensors_feature *sensors_get_features(const sensors_chip_name *name, int *nr)
{
    static char label[] = "temp1";
    static const sensors_feature feature = { .name = label, .type = SENSORS_FEATURE_TEMP };

    (void)name;
    return ((*nr)++ > 0) ? NULL : &feature;
}

const sensors_subfeature *sensors_get_all_subfeatures(const sensors_chip_name *name,
                                                      const sensors_feature *feature, int *nr)
{
    static char label[] = "temp1_input";
    static const sensors_subfeature input = { .name = label, .type = SENSORS_SUBFEATURE_TEMP_INPUT };

    (void)name;
    (void)feature;
    return ((*nr)++ > 0) ? NULL : &input;
}

int sensors_get_value(const sensors_chip_name *name, int subfeat_nr, double *value)
{
    (void)name;
    (void)subfeat_nr;
    log_line(STUB("readings"), "read");
    return (read_file(STUB("temperature"), "%lf", value) == 1) ? 0 : -SENSORS_ERR_KERNEL;
}
