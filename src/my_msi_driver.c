// Compilation: 
// gcc my_msi_driver.c -lhidapi-hidraw -lsensors -o /where/you/want/my_msi_driver

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <signal.h>
#include <errno.h>
#include <time.h>
#include <poll.h>
#include <grp.h>
#include <sys/stat.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <hidapi/hidapi.h>
#include <sensors/sensors.h>

// Where the daemon listens for control commands
#ifndef CONTROL_DIR
#define CONTROL_DIR   "/run/coreliquid"
#endif
#define CONTROL_SOCK  CONTROL_DIR "/control.sock"
// Members of this group may talk to the daemon. If it doesn't exist on the
// system, the socket stays root-only.
#define CONTROL_GROUP "coreliquid"
// How often to look for the control group again when it was missing at startup
#define GROUP_RETRY_MS 30000

// What must survive a restart
#ifndef STATE_DIR
#define STATE_DIR     "/var/lib/coreliquid"
#endif
#define STATE_MODE    STATE_DIR "/mode"
#define STATE_CURVES  STATE_DIR "/curves"

// Bumped whenever the set of control commands changes
#define PROTOCOL_VERSION 3

// Custom curves are only advertised once they are confirmed on the hardware.
// Build with -DENABLE_CURVES to turn them on.
#ifdef ENABLE_CURVES
#define CURVES_ENABLED 1
#else
#define CURVES_ENABLED 0
#endif

// The AIO has five independently driven zones: radiator fans 1 to 3, the
// waterblock fan and the pump
#define ZONE_COUNT    5
#define ZONE_PUMP     4
#define CURVE_POINTS  7
// Limits enforced on every curve, whichever client sends it
#define MIN_DUTY_PUMP 60
#define MIN_DUTY_FAN  20
#define MAX_FULL_SPEED_TEMP 85

// Fan modes, unused
typedef enum FanMode {
    SILENT = 0,
    BALANCE = 1,
    GAME = 2,
    CUSTOMIZE = 3,
    DEFAULT = 4,
    SMART = 5
} FanMode;

// One temperature to duty curve
typedef struct Curve {
    int set;
    int temp[CURVE_POINTS];
    int duty[CURVE_POINTS];
} Curve;

// Flags set by the signal handlers
volatile sig_atomic_t stop = 0;
volatile sig_atomic_t reload_requested = 0;

// State reported to control clients
int current_mode = SMART;
int current_temp = 0;
// Last speeds read from the AIO, in the order of the status report
int rpm_valid = 0;
int rpm_fan1, rpm_fan2, rpm_fan3, rpm_waterblock, rpm_pump;

// Curves of the CUSTOMIZE mode, per zone
Curve curves[ZONE_COUNT];

// The mode the state file holds, or -1 if it holds none
int persisted_mode = -1;
// Whether the control socket has been handed over to the control group
int group_applied = 0;
long next_group_retry = 0;

void set_fan_mode(hid_device *handle, int fan_mode);
void apply_curves(hid_device *handle);
void push_temperature(hid_device *handle, int itemp);

/**
 * Current value of the monotonic clock, in milliseconds.
 */
long now_ms(void)
{
    struct timespec ts;

    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1000L + ts.tv_nsec / 1000000L;
}

/**
 * Atomically replace a state file, so that a power loss can't truncate it.
 *
 * \param path the file to replace
 * \param content its new content
 * \return 0 on success, -1 otherwise
 */
int state_write(const char *path, const char *content)
{
    char tmp[sizeof(STATE_DIR) + 32];
    FILE *f;
    int failed;

    if ((mkdir(STATE_DIR, 0755) != 0) && (errno != EEXIST)) {
        fprintf(stderr, "Cannot create %s: %s\n", STATE_DIR, strerror(errno));
        return -1;
    }
    snprintf(tmp, sizeof(tmp), "%s.tmp", path);
    f = fopen(tmp, "w");
    if (f == NULL) {
        fprintf(stderr, "Cannot write %s: %s\n", tmp, strerror(errno));
        return -1;
    }
    failed = (fputs(content, f) == EOF) || (fflush(f) != 0) || (fsync(fileno(f)) != 0);
    if (fclose(f) != 0)
        failed = 1;
    if (failed || (rename(tmp, path) != 0)) {
        fprintf(stderr, "Cannot update %s: %s\n", path, strerror(errno));
        unlink(tmp);
        return -1;
    }
    return 0;
}

/**
 * Check a curve against the limits every curve must respect.
 *
 * \param zone the zone the curve is for
 * \param temp the temperatures of its points
 * \param duty the duties of its points
 * \return NULL if the curve is acceptable, the reason it isn't otherwise
 */
const char *curve_check(int zone, const int *temp, const int *duty)
{
    int i;
    int min_duty = (zone == ZONE_PUMP) ? MIN_DUTY_PUMP : MIN_DUTY_FAN;

    for (i = 0; i < CURVE_POINTS; i++) {
        if ((temp[i] < 0) || (temp[i] > 100))
            return "temperature out of range";
        if ((i > 0) && (temp[i] <= temp[i - 1]))
            return "temperatures not ascending";
        if (duty[i] > 100)
            return "duty above 100";
        if (duty[i] < min_duty)
            return "duty below minimum";
    }
    if ((duty[CURVE_POINTS - 1] != 100) || (temp[CURVE_POINTS - 1] > MAX_FULL_SPEED_TEMP))
        return "last point must be 100 percent at 85 degrees or less";
    return NULL;
}

/**
 * Parse the seven temp:duty points of a curve.
 *
 * \param text the points, separated by whitespace
 * \param temp receives the temperatures
 * \param duty receives the duties
 * \return 0 on success, -1 if the text doesn't hold exactly seven points
 */
int curve_parse(const char *text, int *temp, int *duty)
{
    int i, used;

    for (i = 0; i < CURVE_POINTS; i++) {
        if (sscanf(text, " %d:%d%n", &temp[i], &duty[i], &used) != 2)
            return -1;
        text += used;
    }
    return (text[strspn(text, " \t")] == '\0') ? 0 : -1;
}

/**
 * Write a zone's curve as temp:duty points.
 *
 * \param zone the zone
 * \param separator what goes between two points
 * \param out buffer the text is written to
 * \param size size of the buffer
 */
void curve_format(int zone, char separator, char *out, size_t size)
{
    int i;
    size_t len = 0;

    out[0] = '\0';
    for (i = 0; i < CURVE_POINTS; i++) {
        if (i > 0)
            out[len++] = separator;
        len += snprintf(out + len, size - len, "%d:%d", curves[zone].temp[i], curves[zone].duty[i]);
    }
}

/**
 * \return 1 if every zone has a curve, which CUSTOMIZE requires
 */
int curves_ready(void)
{
    int zone;

    if (!CURVES_ENABLED)
        return 0;
    for (zone = 0; zone < ZONE_COUNT; zone++)
        if (!curves[zone].set)
            return 0;
    return 1;
}

/**
 * Save all the configured curves. Each line is a zone followed by its points.
 */
void state_save_curves(void)
{
    char content[ZONE_COUNT * 80] = "", points[72];
    size_t len = 0;
    int zone;

    for (zone = 0; zone < ZONE_COUNT; zone++) {
        if (curves[zone].set) {
            curve_format(zone, ' ', points, sizeof(points));
            len += snprintf(content + len, sizeof(content) - len, "%d %s\n", zone, points);
        }
    }
    state_write(STATE_CURVES, content);
}

/**
 * Load the saved curves. The whole file is ignored if any line of it is bad,
 * so a damaged file can never drive a zone with a partial curve.
 */
void state_load_curves(void)
{
    FILE *f;
    char line[128];
    Curve loaded[ZONE_COUNT];
    int zone, used;

    f = fopen(STATE_CURVES, "r");
    if (f == NULL)
        return;
    memset(loaded, 0, sizeof(loaded));
    while (fgets(line, sizeof(line), f) != NULL) {
        line[strcspn(line, "\r\n")] = '\0';
        if ((sscanf(line, "%d%n", &zone, &used) != 1) || (zone < 0) || (zone >= ZONE_COUNT) ||
            (curve_parse(line + used, loaded[zone].temp, loaded[zone].duty) != 0) ||
            (curve_check(zone, loaded[zone].temp, loaded[zone].duty) != NULL)) {
            fprintf(stderr, "Ignoring invalid %s\n", STATE_CURVES);
            fclose(f);
            return;
        }
        loaded[zone].set = 1;
    }
    fclose(f);
    memcpy(curves, loaded, sizeof(curves));
}

/**
 * \return 1 if the mode may be restored from the state file
 */
int mode_restorable(long mode)
{
    if (mode == CUSTOMIZE)
        return curves_ready();
    return (mode == SILENT) || (mode == BALANCE) || (mode == GAME) || (mode == DEFAULT) ||
           (mode == SMART);
}

/**
 * Read the persisted mode. Anything but a valid mode counts as no state file.
 *
 * \return the mode, or -1 if there is none
 */
int state_read_mode(void)
{
    FILE *f;
    char line[16], *end;
    long mode;

    f = fopen(STATE_MODE, "r");
    if (f == NULL)
        return -1;
    if (fgets(line, sizeof(line), f) == NULL) {
        fclose(f);
        return -1;
    }
    fclose(f);
    mode = strtol(line, &end, 10);
    if ((end == line) || ((*end != '\n') && (*end != '\0')) || !mode_restorable(mode))
        return -1;
    return (int)mode;
}

/**
 * Persist the mode, if it isn't what the state file already holds.
 */
void state_save_mode(int mode)
{
    char content[16];

    if (mode == persisted_mode)
        return;
    snprintf(content, sizeof(content), "%d\n", mode);
    if (state_write(STATE_MODE, content) == 0)
        persisted_mode = mode;
}

/**
 * Apply a firmware mode, or the configured curves for CUSTOMIZE.
 */
void apply_mode(hid_device *handle, int mode)
{
    if (mode == CUSTOMIZE)
        apply_curves(handle);
    else
        set_fan_mode(handle, mode);
}

/**
 * Hand the control socket over to the control group, so that the interface
 * doesn't have to run as root.
 *
 * \return 0 if the socket is now group-owned, -1 if the group is still absent
 */
int control_apply_group(void)
{
    struct group *grp;

    grp = getgrnam(CONTROL_GROUP);
    if ((grp == NULL) || (chown(CONTROL_DIR, 0, grp->gr_gid) != 0) ||
        (chown(CONTROL_SOCK, 0, grp->gr_gid) != 0))
        return -1;
    group_applied = 1;
    return 0;
}

/**
 * Create the control socket the user interface connects to.
 *
 * \return the listening socket, or -1 if it could not be created
 */
int control_open(void)
{
    int fd;
    struct sockaddr_un addr;

    if ((mkdir(CONTROL_DIR, 0750) != 0) && (errno != EEXIST)) {
        fprintf(stderr, "Cannot create %s: %s\n", CONTROL_DIR, strerror(errno));
        return -1;
    }
    // A socket left behind by a previous run would make bind() fail
    unlink(CONTROL_SOCK);

    fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        fprintf(stderr, "Cannot create control socket: %s\n", strerror(errno));
        return -1;
    }
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strncpy(addr.sun_path, CONTROL_SOCK, sizeof(addr.sun_path) - 1);
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        fprintf(stderr, "Cannot bind %s: %s\n", CONTROL_SOCK, strerror(errno));
        close(fd);
        return -1;
    }
    if (listen(fd, 4) != 0) {
        fprintf(stderr, "Cannot listen on %s: %s\n", CONTROL_SOCK, strerror(errno));
        close(fd);
        unlink(CONTROL_SOCK);
        return -1;
    }

    if (control_apply_group() != 0)
        fprintf(stderr, "No %s group, control socket restricted to root\n", CONTROL_GROUP);
    next_group_retry = now_ms() + GROUP_RETRY_MS;
    chmod(CONTROL_DIR, 0750);
    chmod(CONTROL_SOCK, 0660);

    return fd;
}

/**
 * Store the curve of a CURVE command. It takes effect on the next MODE 3.
 *
 * \param args the command, after the CURVE keyword
 * \param answer buffer the answer is written to
 * \param answer_size size of the answer buffer
 */
void control_set_curve(const char *args, char *answer, size_t answer_size)
{
    int zone, used, temp[CURVE_POINTS], duty[CURVE_POINTS];
    const char *reason;

    if (!CURVES_ENABLED) {
        snprintf(answer, answer_size, "ERR curves unsupported\n");
        return;
    }
    if (sscanf(args, "%d%n", &zone, &used) != 1) {
        snprintf(answer, answer_size, "ERR bad zone\n");
        return;
    }
    if ((zone < 0) || (zone >= ZONE_COUNT)) {
        snprintf(answer, answer_size, "ERR bad zone %d\n", zone);
        return;
    }
    if (curve_parse(args + used, temp, duty) != 0) {
        snprintf(answer, answer_size, "ERR bad curve expected 7 temp:duty points\n");
        return;
    }
    reason = curve_check(zone, temp, duty);
    if (reason != NULL) {
        snprintf(answer, answer_size, "ERR bad curve %s\n", reason);
        return;
    }
    memcpy(curves[zone].temp, temp, sizeof(temp));
    memcpy(curves[zone].duty, duty, sizeof(duty));
    curves[zone].set = 1;
    state_save_curves();
    snprintf(answer, answer_size, "OK\n");
}

/**
 * Answer a GETCURVE command.
 *
 * \param zone the zone asked for
 * \param answer buffer the answer is written to
 * \param answer_size size of the answer buffer
 */
void control_get_curve(int zone, char *answer, size_t answer_size)
{
    char points[72];

    if (!CURVES_ENABLED) {
        snprintf(answer, answer_size, "ERR curves unsupported\n");
    }
    else if ((zone < 0) || (zone >= ZONE_COUNT)) {
        snprintf(answer, answer_size, "ERR bad zone %d\n", zone);
    }
    else if (!curves[zone].set) {
        snprintf(answer, answer_size, "ERR no curve configured\n");
    }
    else {
        curve_format(zone, ',', points, sizeof(points));
        snprintf(answer, answer_size, "OK zone=%d curve=%s\n", zone, points);
    }
}

/**
 * Execute one control command and build the answer sent back to the client.
 *
 * \param handle handle on the AIO device
 * \param cmd the command line received from the client
 * \param answer buffer the answer is written to
 * \param answer_size size of the answer buffer
 */
void control_execute(hid_device *handle, const char *cmd, char *answer, size_t answer_size)
{
    int mode, zone;
    size_t len;

    if (sscanf(cmd, "MODE %d", &mode) == 1) {
        if ((mode < 0) || (mode > 5) || ((mode == CUSTOMIZE) && !CURVES_ENABLED)) {
            snprintf(answer, answer_size, "ERR unsupported mode %d\n", mode);
            return;
        }
        // Entering CUSTOMIZE without curve data would run every zone at zero
        if ((mode == CUSTOMIZE) && !curves_ready()) {
            snprintf(answer, answer_size, "ERR no curve configured\n");
            return;
        }
        apply_mode(handle, mode);
        current_mode = mode;
        state_save_mode(mode);
        snprintf(answer, answer_size, "OK\n");
    }
    else if (!strcmp(cmd, "STATUS")) {
        len = snprintf(answer, answer_size, "OK mode=%d temp=%d", current_mode, current_temp);
        if (rpm_valid)
            len += snprintf(answer + len, answer_size - len,
                            " pump=%d fan1=%d fan2=%d fan3=%d wbfan=%d", rpm_pump, rpm_fan1,
                            rpm_fan2, rpm_fan3, rpm_waterblock);
        snprintf(answer + len, answer_size - len, "\n");
    }
    else if (!strcmp(cmd, "PING"))
        snprintf(answer, answer_size, "OK\n");
    else if (!strcmp(cmd, "CAPS"))
        snprintf(answer, answer_size, "OK version=%d modes=%s persist=1 curves=%d rpm=%d\n",
                 PROTOCOL_VERSION, CURVES_ENABLED ? "0,1,2,3,4,5" : "0,1,2,4,5", CURVES_ENABLED,
                 rpm_valid);
    else if (!strncmp(cmd, "CURVE ", 6))
        control_set_curve(cmd + 6, answer, answer_size);
    else if (sscanf(cmd, "GETCURVE %d", &zone) == 1)
        control_get_curve(zone, answer, answer_size);
    else
        snprintf(answer, answer_size, "ERR unknown command\n");
}

/**
 * Accept one client, answer its command, and hang up.
 *
 * \param listen_fd the listening control socket
 * \param handle handle on the AIO device
 */
void control_serve(int listen_fd, hid_device *handle)
{
    int fd;
    ssize_t n;
    char cmd[256], answer[256];
    struct timeval tv;

    fd = accept(listen_fd, NULL, NULL);
    if (fd < 0)
        return;

    // A client that connects and says nothing must not stall the temperature loop
    tv.tv_sec = 0;
    tv.tv_usec = 200*1000;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    n = recv(fd, cmd, sizeof(cmd) - 1, 0);
    if (n > 0) {
        cmd[n] = '\0';
        cmd[strcspn(cmd, "\r\n")] = '\0';
        control_execute(handle, cmd, answer, sizeof(answer));
        send(fd, answer, strlen(answer), 0);
    }
    close(fd);
}

/**
 * Serve control clients for at most timeout_ms milliseconds. This replaces the
 * plain sleep the temperature loop used to do between two reads.
 *
 * \param listen_fd the listening control socket, or -1 if there is none
 * \param handle handle on the AIO device
 * \param timeout_ms how long to wait before returning
 */
void control_poll(int listen_fd, hid_device *handle, int timeout_ms)
{
    struct pollfd pfd;
    long deadline = now_ms() + timeout_ms;
    long remaining;
    int ret;

    while (!stop && !reload_requested) {
        remaining = deadline - now_ms();
        if (remaining <= 0)
            break;
        if (listen_fd < 0) {
            // No control socket, just wait out the rest of the period
            usleep(remaining * 1000);
            break;
        }
        pfd.fd = listen_fd;
        pfd.events = POLLIN;
        ret = poll(&pfd, 1, (int)remaining);
        if (ret > 0)
            control_serve(listen_fd, handle);
        else if (ret == 0)
            break;
        else if (errno != EINTR) {
            // Don't spin on a broken poll
            fprintf(stderr, "poll failed: %s\n", strerror(errno));
            usleep(remaining * 1000);
            break;
        }
        // EINTR: the flags are checked on the next turn
    }
}

/**
 * Do what the signal handlers and the group retry have left pending.
 *
 * \param handle handle on the AIO device
 * \param listen_fd the listening control socket, or -1 if there is none
 */
void daemon_housekeeping(hid_device *handle, int listen_fd)
{
    int mode, had_group = group_applied;
    int reloading = reload_requested;

    if (reloading) {
        reload_requested = 0;
        if (CURVES_ENABLED)
            state_load_curves();
        mode = state_read_mode();
        persisted_mode = mode;
        if ((mode >= 0) && (mode != current_mode)) {
            apply_mode(handle, mode);
            current_mode = mode;
        }
    }
    if ((listen_fd >= 0) && (reloading || (!group_applied && (now_ms() >= next_group_retry)))) {
        next_group_retry = now_ms() + GROUP_RETRY_MS;
        if ((control_apply_group() == 0) && !had_group)
            fprintf(stderr, "%s group appeared, control socket is now group-accessible\n",
                    CONTROL_GROUP);
    }
}

/**
 * Read the fan and pump speeds back from the AIO. The speeds are forgotten when
 * the device doesn't answer, so that a stale reading is never reported.
 *
 * \param handle handle on the AIO device
 */
void read_fan_speeds(hid_device *handle)
{
    unsigned char request[65], reply[65];
    int i;

    // Earlier reports must not be mistaken for the answer
    for (i = 0; (i < 32) && (hid_read_timeout(handle, reply, sizeof(reply), 0) > 0); i++)
        ;
    rpm_valid = 0;
    memset(request, 0, sizeof(request));
    request[0] = 0xD0;
    request[1] = 0x31;
    if (hid_write(handle, request, sizeof(request)) < 0)
        return;
    if ((hid_read_timeout(handle, reply, sizeof(reply), 100) < 12) || (reply[1] != 0x31))
        return;
    rpm_fan1 = reply[2] | (reply[3] << 8);
    rpm_fan2 = reply[4] | (reply[5] << 8);
    rpm_fan3 = reply[6] | (reply[7] << 8);
    rpm_waterblock = reply[8] | (reply[9] << 8);
    rpm_pump = reply[10] | (reply[11] << 8);
    rpm_valid = 1;
}

/**
 * Monitor the CPU temperature and send it to the AIO.
 *
 * \param handle handle on the AIO device
 * \param listen_fd the listening control socket, or -1 if there is none
 * \return 0 if the daemon was asked to stop, -1 if it could not monitor anything
 */
int monitor_cpu_temperature(hid_device *handle, int listen_fd)
{
    int nr, ret;
    int sensor_found = 0;
    const sensors_chip_name *chip;
    const sensors_feature *feature;
    const sensors_subfeature *subfeature;
    int itemp;
    double temp;

    // Initialize the libsensor library
    ret = sensors_init(NULL);
    if (ret != 0) {
        fprintf(stderr, "Error while initializing libsensor: %d\n", ret);
        return -1;
    }

    // Loop on chips
    nr = 0;
    while (!stop && ((chip = sensors_get_detected_chips(NULL, &nr)) != NULL)) {
        if (!strcmp(chip->prefix, "coretemp") || !strcmp(chip->prefix, "k10temp")) { // This chip gives CPU temperatures
            // Loop on features for this chip
            int nf = 0;
            while (!stop && ((feature = sensors_get_features(chip, &nf)) != NULL)) {
                if (feature->type == SENSORS_FEATURE_TEMP) {
                    if (!strcmp(feature->name, "temp1")) { // This feature is the global core CPU temperature
                        // Loop on subfeatures for this chip feature
                        int ns = 0;
                        while (!stop && ((subfeature = sensors_get_all_subfeatures(chip, feature, &ns)) != NULL)) {
                            if (subfeature->type == SENSORS_SUBFEATURE_TEMP_INPUT) {
                                // Temperature subfeature found, initialize the hidapi library
                                sensor_found = 1;
                                hid_init();
                                // Listen to temperature in an infinite loop
                                while (!stop) {
                                    ret = sensors_get_value(chip, subfeature->number, &temp);
                                    if (ret == 0) {
                                        itemp = (int)temp;
                                        current_temp = itemp;
                                        push_temperature(handle, itemp);
                                    }
                                    read_fan_speeds(handle);
                                    // Wait 2s, serving control clients meanwhile
                                    control_poll(listen_fd, handle, 2000);
                                    daemon_housekeeping(handle, listen_fd);
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    
    // Free resources
    sensors_cleanup();

    if (!sensor_found && !stop) {
        fprintf(stderr, "No supported CPU temperature sensor found "
                        "(need coretemp or k10temp with temp1)\n");
        return -1;
    }
    return 0;
}

/**
 * Send the CPU temperature to the AIO (cmd 0x85).
 *
 * \param handle handle on the AIO device
 * \param itemp the temperature, in degrees
 */
void push_temperature(hid_device *handle, int itemp)
{
    unsigned char buf[65];
    // The AIO doesn't care about CPU frequency to adapt fan speed. Set it to a dummy value.
    int ifreq = 3000;

    memset(buf,0,sizeof(buf));
    buf[0] = 0xD0;
    buf[1] = 0x85;
    buf[2] = ifreq & 0xFF;
    buf[3] = (ifreq >> 8) & 0xFF;
    buf[4] = itemp & 0xFF;
    buf[5] = (itemp >> 8) & 0xFF;
    hid_write(handle, buf, 65);
}

/**
 * Send the configured curves to the AIO: duties with cmd 0x40, temperatures
 * with cmd 0x41. Each zone takes eight bytes, the mode then seven values.
 *
 * \param handle handle on the AIO device
 */
void apply_curves(hid_device *handle)
{
    unsigned char duties[65], temps[65];
    int zone, i, offset;

    memset(duties,0,sizeof(duties));
    memset(temps,0,sizeof(temps));
    duties[0] = temps[0] = 0xD0;
    duties[1] = 0x40;
    temps[1] = 0x41;
    for (zone = 0; zone < ZONE_COUNT; zone++) {
        offset = 2 + zone * 8;
        duties[offset] = temps[offset] = CUSTOMIZE;
        for (i = 0; i < CURVE_POINTS; i++) {
            duties[offset + 1 + i] = curves[zone].duty[i];
            temps[offset + 1 + i] = curves[zone].temp[i];
        }
    }
    hid_write(handle, duties, 65);
    hid_write(handle, temps, 65);
    // The AIO only picks a duty when it is given a temperature. Without a
    // reading yet, assume the worst rather than leave the zones idle.
    push_temperature(handle, (current_temp > 0) ? current_temp : 100);
}


/**
 * Set the fan mode.
 * 
 * \param handle handle on the AIO device
 * \param fan_mode the choosen fan mode
 */
void set_fan_mode(hid_device *handle, int fan_mode) 
{
    unsigned char buf[65];    

    memset(buf,0,sizeof(buf));
    buf[0] = 0xD0;
    buf[1] = 0x40;
    buf[2] = fan_mode;
    buf[10] = fan_mode;
    buf[18] = fan_mode;
    buf[26] = fan_mode;
    buf[34] = fan_mode;
    hid_write(handle, buf, 65);
    buf[1] = 0x41;
    hid_write(handle, buf, 65);  
}

/**
 * Signal handler to stop the daemon.
 * Can take up to 2s to stop (sleeping time between temperature reads).
 */
void stopit(int dummy)
{
    (void)dummy;
    stop = 1;
}

/**
 * Signal handler to reload the persisted state.
 */
void reloadit(int dummy)
{
    (void)dummy;
    reload_requested = 1;
}

/**
 * Main program
 */
int main(int argc, char *argv[]) 
{
    int i, fan_mode = SMART;
    int start_daemon = 0;
    int listen_fd = -1;
    int status = 0;
    hid_device *handle = NULL;

    // Check options
    for (i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "-M")) {
            // Without a value, fall through to the list of allowed modes
            fan_mode = (++i < argc) ? atoi(argv[i]) : -1;
            if ((fan_mode < 0) || (fan_mode > 5) || (fan_mode == 3)) {
                printf("Allowed modes:\n");
                printf("0 : silent\n");
                printf("1 : balance\n"),
                printf("2 : game\n");
                printf("4 : default (constant)\n");
                printf("5 : smart\n");
                exit(0);
            }
        }
        else if (!strcmp(argv[i], "startd"))
            start_daemon = 1;
    }
    
    // Initialize the hidapi library
    hid_init();
    // Open the device using the VID, PID
    handle = hid_open(0x0db0, 0x6a05, NULL);
    if (handle == NULL) {
        fprintf(stderr, "Cannot open the AIO device. Is it plugged in, and do you have the rights?\n");
        hid_exit();
        exit(1);
    }
    // For the daemon, -M is only the default: the mode the user last chose wins
    if (start_daemon) {
        if (CURVES_ENABLED)
            state_load_curves();
        persisted_mode = state_read_mode();
        if (persisted_mode >= 0)
            fan_mode = persisted_mode;
    }
    apply_mode(handle, fan_mode);
    current_mode = fan_mode;
    // Start daemon if requested
    if (start_daemon) {
        signal(SIGTERM, stopit);
        signal(SIGHUP, reloadit);
        // A client hanging up mid-answer must not kill the daemon
        signal(SIGPIPE, SIG_IGN);
        listen_fd = control_open();
        status = monitor_cpu_temperature(handle, listen_fd);
        // Custom duties only follow temperatures this daemon pushes, so don't
        // leave them frozen once it is gone
        if (current_mode == CUSTOMIZE)
            set_fan_mode(handle, SMART);
        if (listen_fd >= 0) {
            close(listen_fd);
            unlink(CONTROL_SOCK);
        }
    }
    // Close the device
    hid_close(handle);
    // Finalize the hidapi library
    hid_exit();

    exit((status == 0) ? 0 : 1);
}
