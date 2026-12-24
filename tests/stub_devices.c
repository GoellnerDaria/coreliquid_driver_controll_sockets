// Stands in for hidapi, libsensors and the clock that counts sleep, so that the real daemon source can run
// without a cooler. Linked instead of both libraries, never next to them.
//
// Everything is driven through small files in the "stub" directory under the
// daemon's working directory, read again on every call. tests/daemon_harness.py
// writes them; it documents what each one does.

#include <errno.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/syscall.h>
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

// Takes the place of the C library's. CLOCK_BOOTTIME also counts the time the
// system slept, which here is whatever the test says.
int clock_gettime(clockid_t clock, struct timespec *now)
{
    long slept = 0;
    int ret = (int)syscall(SYS_clock_gettime, clock, now);
    int saved_errno = errno;

    if ((ret == 0) && (clock == CLOCK_BOOTTIME)) {
        read_file(STUB("slept"), "%ld", &slept);
        now->tv_sec += slept / 1000;
        now->tv_nsec += slept % 1000 * 1000000L;
        if (now->tv_nsec >= 1000000000L) {
            now->tv_sec++;
            now->tv_nsec -= 1000000000L;
        }
        errno = saved_errno;    // the real one doesn't touch it either
    }
    return ret;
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

// One initialisation of libsensors. The chips it detected belong to it: its
// pointers die with sensors_cleanup(), and like real sysfs paths they don't
// follow a chip that goes away and comes back.
#define MAX_CHIPS 4
struct detection {
    int order, count;
    char prefixes[MAX_CHIPS][32];
    sensors_chip_name chips[MAX_CHIPS];
};
static struct detection *detected = NULL;

void (*sensors_parse_error)(const char *err, int lineno) = NULL;
void (*sensors_parse_error_wfn)(const char *err, const char *filename, int lineno) = NULL;

// Which time the chips were set, or 0 if there are none
static int chips_order(void)
{
    int order = 0;

    read_file(STUB("chips"), "%d", &order);
    return order;
}

int sensors_init(FILE *input)
{
    struct detection *d;
    int i, broken = 0;

    (void)input;
    if (detected != NULL) {
        fprintf(stderr, "stub: sensors_init() without sensors_cleanup() leaks\n");
        abort();
    }
    log_event(STUB("searches"), "init");
    if ((read_file(STUB("libsensors"), "%d", &broken) == 1) && broken) {
        if (sensors_parse_error_wfn != NULL)
            sensors_parse_error_wfn("syntax error", "sensors3.conf", 1);
        else
            fprintf(stderr, "stub: syntax error in sensors3.conf\n");
        return -SENSORS_ERR_PARSE;
    }
    d = calloc(1, sizeof(*d));
    if (d == NULL)
        return -SENSORS_ERR_KERNEL;
    d->count = read_file(STUB("chips"), "%d %31s %31s %31s %31s", &d->order, d->prefixes[0],
                         d->prefixes[1], d->prefixes[2], d->prefixes[3]) - 1;
    for (i = 0; i < d->count; i++)
        d->chips[i].prefix = d->prefixes[i];
    detected = d;
    return 0;
}

void sensors_cleanup(void)
{
    free(detected);
    detected = NULL;
}

const sensors_chip_name *sensors_get_detected_chips(const sensors_chip_name *match, int *nr)
{
    (void)match;
    if ((detected == NULL) || (*nr >= detected->count))
        return NULL;
    return &detected->chips[(*nr)++];
}

// Every chip has two temperatures, and the one to use isn't the first
const sensors_feature *sensors_get_features(const sensors_chip_name *name, int *nr)
{
    static char other[] = "temp2", wanted[] = "temp1";
    static const sensors_feature features[] = {
        { .name = other, .number = 0, .type = SENSORS_FEATURE_TEMP },
        { .name = wanted, .number = 1, .type = SENSORS_FEATURE_TEMP },
    };

    (void)name;
    return (*nr >= 2) ? NULL : &features[(*nr)++];
}

const sensors_subfeature *sensors_get_subfeature(const sensors_chip_name *name,
                                                 const sensors_feature *feature,
                                                 sensors_subfeature_type type)
{
    static const sensors_subfeature inputs[] = {
        { .number = 0, .type = SENSORS_SUBFEATURE_TEMP_INPUT },
        { .number = 1, .type = SENSORS_SUBFEATURE_TEMP_INPUT },
    };

    (void)name;
    return (type == SENSORS_SUBFEATURE_TEMP_INPUT) ? &inputs[feature->number] : NULL;
}

int sensors_get_value(const sensors_chip_name *name, int subfeat_nr, double *value)
{
    int i = 0;

    while ((detected != NULL) && (i < detected->count) && (name != &detected->chips[i]))
        i++;
    if ((detected == NULL) || (i == detected->count)) {
        fprintf(stderr, "stub: chip used after sensors_cleanup()\n");
        abort();
    }
    log_line(STUB("readings"), "read");
    if (detected->order != chips_order())
        return -SENSORS_ERR_KERNEL;
    // What a reading from the wrong chip or temperature looks like
    if ((subfeat_nr != 1) || (strcmp(name->prefix, "coretemp") && strcmp(name->prefix, "k10temp"))) {
        *value = 13;
        return 0;
    }
    return (read_file(STUB("temperature"), "%lf", value) == 1) ? 0 : -SENSORS_ERR_KERNEL;
}
