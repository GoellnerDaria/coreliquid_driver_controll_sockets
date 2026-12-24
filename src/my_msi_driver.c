// Compilation: run make, see the README

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <signal.h>
#include <errno.h>
#include <ctype.h>
#include <time.h>
#include <poll.h>
#include <grp.h>
#include <sys/stat.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <hidapi/hidapi.h>
#include <sensors/sensors.h>
#include <sensors/error.h>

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
// Longest request, including its newline
#define REQUEST_MAX   255
// How long a client may take to send its request. The temperature loop waits
// meanwhile.
#define REQUEST_TIMEOUT_MS 200

// Time between two temperature readings
#ifndef CYCLE_MS
#define CYCLE_MS      2000
#endif

#define AIO_VID       0x0db0
#define AIO_PID       0x6a05
// Shortest time between two attempts to open an AIO that is gone
#ifndef AIO_RETRY_MS
#define AIO_RETRY_MS  10000
#endif
// The AIO can take a moment to come back after the system slept. For this long, it
// is tried again every cycle.
#ifndef WAKE_RETRY_MS
#define WAKE_RETRY_MS 30000
#endif
// The clocks differing by this much more than before means that the system slept.
// They aren't read at the same instant, so a tiny difference means nothing.
#define MIN_SLEEP_MS  500

// Shortest time between two searches for a CPU temperature sensor
#ifndef SENSOR_RETRY_MS
#define SENSOR_RETRY_MS 30000
#endif
// This many failed readings in a row, and the last good one no longer counts
#define SENSOR_MAX_FAILURES 3
// Readings outside of this can't be true. 0 also stands for "none" in the
// status report.
#define MIN_CPU_TEMP  1
#define MAX_CPU_TEMP  150
// What the AIO is told while the CPU temperature is unknown
#define UNKNOWN_CPU_TEMP 100
// How many degrees a custom profile cools down by per cycle, so that the fans
// don't surge with every short temperature spike
#define COOLDOWN_STEP 1

// What must survive a restart
#ifndef STATE_DIR
#define STATE_DIR     "/var/lib/coreliquid"
#endif
#define STATE_FILE    STATE_DIR "/state"
// Room for the longest saved state
#define STATE_SIZE    320

// The version of the driver. The Arch package takes its version from this line, and
// the package of the user interface asks for at least 1.0.0, the first with protocol 4.
#define DRIVER_VERSION "1.0.0"

// Bumped whenever the set of control commands changes
#define PROTOCOL_VERSION 4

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
#define CURVE_POINTS  7
// Room for the longest curve as text: seven "100:100" and what separates them
#define CURVE_TEXT_SIZE (CURVE_POINTS * 8)
#define PROFILE_ID_MAX  36
#define PROFILE_ID_CHARS \
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
// Limits enforced on every curve, whichever client sends it
#define MIN_DUTY_PUMP 60
#define MIN_DUTY_FAN  20
#define MAX_FULL_SPEED_TEMP 85

// Fan modes
typedef enum FanMode {
    SILENT = 0,
    BALANCE = 1,
    GAME = 2,
    CUSTOMIZE = 3,
    DEFAULT = 4,
    SMART = 5
} FanMode;

// What a custom profile sets a curve for. The radiator curve drives all three
// radiator fans.
typedef enum FanGroup {
    RADIATOR = 0,
    WATERBLOCK = 1,
    PUMP = 2,
    GROUP_COUNT = 3
} FanGroup;

const char *const group_names[GROUP_COUNT] = { "radiator", "waterblock", "pump" };
const FanGroup zone_groups[ZONE_COUNT] = { RADIATOR, RADIATOR, RADIATOR, WATERBLOCK, PUMP };

// One temperature to duty curve
typedef struct Curve {
    int temp[CURVE_POINTS];
    int duty[CURVE_POINTS];
} Curve;

// A custom profile. The ID is the client's, and means nothing to the daemon.
typedef struct Profile {
    char id[PROFILE_ID_MAX + 1];    // empty if there is no profile
    Curve curves[GROUP_COUNT];
} Profile;

// Everything the user has chosen, which is also what survives a restart
typedef struct Choice {
    int mode;
    int last_builtin;               // last built-in mode selected, or -1
    Profile profile;                // kept while a built-in mode is active
} Choice;

// Flags set by the signal handlers
volatile sig_atomic_t stop = 0;
volatile sig_atomic_t reload_requested = 0;

// State reported to control clients
Choice current = { .mode = SMART, .last_builtin = -1 };
// The CPU temperature, or 0 while it is unknown. Never send it to the AIO
// directly, that is what cooler_temperature() is for.
int current_temp = 0;
// What the AIO is told, or 0 before the first reading. Only
// update_cooler_temperature() lets it fall slowly.
int cooler_temp = 0;
long next_cooldown = 0;
// Last speeds read from the AIO, in the order of the status report
int rpm_valid = 0;
int rpm_fan1, rpm_fan2, rpm_fan3, rpm_waterblock, rpm_pump;

// The AIO device, or NULL. A handle never works again once the device was
// unplugged, so aio_write() closes it and aio_connect() opens a new one.
hid_device *aio = NULL;
// What clients are told: whether the AIO runs the current choice and takes writes
int aio_connected = 0;
long next_aio_retry = 0;
long quick_retries_until = 0;

// Time the system had spent asleep when the AIO last got the current choice for it
long handled_sleep = 0;

// The CPU temperature sensor, or NULL. Both belong to libsensors, and every
// search replaces them.
const sensors_chip_name *sensor_chip = NULL;
const sensors_subfeature *sensor_input = NULL;
int failed_readings = 0;                // in a row, while current_temp is still used
int sensor_lost = 0;                    // whether the journal says so
long next_sensor_search = 0;

// The state file's content, or empty if it holds nothing usable
char saved_state[STATE_SIZE] = "";
// Whether the journal says that the saved profile can't run in this build
int profile_skipped = 0;
// Whether the control socket has been handed over to the control group
int group_applied = 0;
long next_group_retry = 0;

int set_fan_mode(int fan_mode);
int apply_curves(const Profile *profile);
int push_temperature(int itemp);
int read_fan_speeds(void);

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
 * How long the system has slept since it was started, in milliseconds. Only
 * CLOCK_BOOTTIME goes on during sleep. It is read first: a delay between the two
 * can then only hide a sleep until the next call, not make one up.
 */
long slept_ms(void)
{
    struct timespec ts;
    long since_boot;

    clock_gettime(CLOCK_BOOTTIME, &ts);
    since_boot = ts.tv_sec * 1000L + ts.tv_nsec / 1000000L;
    return since_boot - now_ms();
}

/**
 * \return 1 if the system slept and restore_after_sleep() hasn't run since
 */
int has_slept(void)
{
    return slept_ms() - handled_sleep >= MIN_SLEEP_MS;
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
 * \return 1 if the mode is one the AIO runs by itself
 */
int is_builtin(int mode)
{
    return (mode == SILENT) || (mode == BALANCE) || (mode == GAME) || (mode == DEFAULT) ||
           (mode == SMART);
}

/**
 * Check a curve against the limits every curve must respect.
 *
 * \param group what the curve is for
 * \param curve the curve
 * \return NULL if the curve is acceptable, the reason it isn't otherwise
 */
const char *curve_check(FanGroup group, const Curve *curve)
{
    int i;
    int min_duty = (group == PUMP) ? MIN_DUTY_PUMP : MIN_DUTY_FAN;

    for (i = 0; i < CURVE_POINTS; i++) {
        if ((curve->temp[i] < 0) || (curve->temp[i] > 100))
            return "temperature out of range";
        if ((i > 0) && (curve->temp[i] <= curve->temp[i - 1]))
            return "temperatures not ascending";
        if (curve->duty[i] > 100)
            return "duty above 100";
        if (curve->duty[i] < min_duty)
            return "duty below minimum";
    }
    if ((curve->duty[CURVE_POINTS - 1] != 100) ||
        (curve->temp[CURVE_POINTS - 1] > MAX_FULL_SPEED_TEMP))
        return "last point must be 100 percent at 85 degrees or less";
    return NULL;
}

/**
 * Read a number of one to three digits, which can't overflow. No sign or space
 * is allowed.
 *
 * \param text moved past the number
 * \return the number, or -1 if there is none or it is longer
 */
int parse_number(const char **text)
{
    int digits, value = 0;

    for (digits = 0; isdigit((unsigned char)**text); digits++, (*text)++) {
        if (digits == 3)
            return -1;
        value = value * 10 + (**text - '0');
    }
    return (digits > 0) ? value : -1;
}

/**
 * Parse a curve, seven temp:duty points joined by commas.
 *
 * \param text moved past the curve
 * \param curve receives the points
 * \return 0 on success, -1 if there aren't exactly seven points
 */
int curve_parse(const char **text, Curve *curve)
{
    int i;

    for (i = 0; i < CURVE_POINTS; i++) {
        if ((i > 0) && (*(*text)++ != ','))
            return -1;
        curve->temp[i] = parse_number(text);
        if ((curve->temp[i] < 0) || (*(*text)++ != ':'))
            return -1;
        curve->duty[i] = parse_number(text);
        if (curve->duty[i] < 0)
            return -1;
    }
    return ((**text == ' ') || (**text == '\0')) ? 0 : -1;
}

/**
 * Write a curve the way curve_parse() reads it.
 *
 * \param curve the curve
 * \param out buffer of CURVE_TEXT_SIZE the text is written to
 */
void curve_format(const Curve *curve, char *out)
{
    int i;
    size_t len = 0;

    for (i = 0; i < CURVE_POINTS; i++)
        len += snprintf(out + len, CURVE_TEXT_SIZE - len, "%s%d:%d", (i > 0) ? "," : "",
                        curve->temp[i], curve->duty[i]);
}

/**
 * Parse and check a whole profile: an ID and the three curves, separated by
 * single spaces.
 *
 * \param text the profile
 * \param profile receives it. Only usable on success.
 * \param reason buffer that receives why the profile is refused
 * \param reason_size size of that buffer
 * \return 0 on success, -1 otherwise
 */
int profile_parse(const char *text, Profile *profile, char *reason, size_t reason_size)
{
    const char *problem;
    size_t len = strspn(text, PROFILE_ID_CHARS);
    int group;

    if ((len < 1) || (len > PROFILE_ID_MAX) || ((text[len] != ' ') && (text[len] != '\0'))) {
        snprintf(reason, reason_size, "bad id");
        return -1;
    }
    memset(profile, 0, sizeof(*profile));
    memcpy(profile->id, text, len);
    text += len;
    for (group = 0; group < GROUP_COUNT; group++) {
        if (*text == '\0')
            break;
        text++;
        if (curve_parse(&text, &profile->curves[group]) != 0)
            problem = "expected 7 temp:duty points";
        else
            problem = curve_check(group, &profile->curves[group]);
        if (problem != NULL) {
            snprintf(reason, reason_size, "bad %s curve %s", group_names[group], problem);
            return -1;
        }
    }
    if ((group < GROUP_COUNT) || (*text != '\0')) {
        snprintf(reason, reason_size, "bad profile expected an id and 3 curves");
        return -1;
    }
    return 0;
}

/**
 * Write a choice the way the state file holds it.
 *
 * \param choice the choice
 * \param out buffer of STATE_SIZE the text is written to
 */
void state_format(const Choice *choice, char *out)
{
    char curves[GROUP_COUNT][CURVE_TEXT_SIZE];
    int group, len;

    len = snprintf(out, STATE_SIZE, "mode=%d\nbuiltin=%d\nprofile=", choice->mode,
                   choice->last_builtin);
    if (choice->profile.id[0] != '\0') {
        for (group = 0; group < GROUP_COUNT; group++)
            curve_format(&choice->profile.curves[group], curves[group]);
        len += snprintf(out + len, STATE_SIZE - len, "%s %s %s %s", choice->profile.id,
                        curves[RADIATOR], curves[WATERBLOCK], curves[PUMP]);
    }
    snprintf(out + len, STATE_SIZE - len, "\n");
}

/**
 * Parse the content of the state file. Anything state_format() wouldn't have
 * written makes the whole of it invalid.
 *
 * \param text the content
 * \param choice receives it. Only usable on success.
 * \return 0 on success, -1 otherwise
 */
int state_parse(const char *text, Choice *choice)
{
    char profile[STATE_SIZE], reason[128], expected[STATE_SIZE];
    int used = 0;

    memset(choice, 0, sizeof(*choice));
    if ((sscanf(text, "mode=%1d builtin=%2d profile=%n", &choice->mode, &choice->last_builtin,
                &used) != 2) || (used == 0))
        return -1;
    snprintf(profile, sizeof(profile), "%s", text + used);
    profile[strcspn(profile, "\n")] = '\0';
    if ((profile[0] != '\0') &&
        (profile_parse(profile, &choice->profile, reason, sizeof(reason)) != 0))
        return -1;
    if (!is_builtin(choice->mode) &&
        ((choice->mode != CUSTOMIZE) || (choice->profile.id[0] == '\0')))
        return -1;
    if (!is_builtin(choice->last_builtin) && (choice->last_builtin != -1))
        return -1;
    // Catches a missing end and any junk the steps above let through
    state_format(choice, expected);
    return strcmp(text, expected) ? -1 : 0;
}

/**
 * Load the state file. A damaged file is ignored as a whole, so it can never
 * drive the AIO with half a profile.
 *
 * \param choice receives what was saved. Only usable on success.
 * \param fallback_mode the mode to use if the saved one isn't available
 * \return 0 on success, -1 if nothing usable is saved
 */
int state_load(Choice *choice, int fallback_mode)
{
    char content[STATE_SIZE];
    size_t len;
    FILE *f;

    saved_state[0] = '\0';
    f = fopen(STATE_FILE, "r");
    if (f == NULL) {
        if (errno != ENOENT)
            fprintf(stderr, "Cannot read %s: %s\n", STATE_FILE, strerror(errno));
        return -1;
    }
    len = fread(content, 1, sizeof(content) - 1, f);
    fclose(f);
    content[len] = '\0';
    // A zero byte in the file would hide whatever follows it
    if ((strlen(content) != len) || (state_parse(content, choice) != 0)) {
        fprintf(stderr, "Ignoring damaged %s\n", STATE_FILE);
        return -1;
    }
    strcpy(saved_state, content);
    if ((choice->mode == CUSTOMIZE) && !CURVES_ENABLED) {
        choice->mode = (choice->last_builtin >= 0) ? choice->last_builtin : fallback_mode;
        if (!profile_skipped)
            fprintf(stderr, "Not running the saved custom profile %s: this driver was built "
                            "without custom curves (CURVES=1). Using mode %d instead. The "
                            "profile stays saved\n", choice->profile.id, choice->mode);
        profile_skipped = 1;
    }
    return 0;
}

/**
 * Save the current choice, if it isn't what the state file already holds.
 *
 * \return 0 if it is saved, -1 otherwise
 */
int state_save(void)
{
    char content[STATE_SIZE];

    state_format(&current, content);
    if (!strcmp(content, saved_state))
        return 0;
    if (state_write(STATE_FILE, content) != 0)
        return -1;
    strcpy(saved_state, content);
    return 0;
}

/**
 * Close the AIO device, if it is open.
 */
void aio_close(void)
{
    if (aio != NULL)
        hid_close(aio);
    aio = NULL;
    rpm_valid = 0;
}

/**
 * Send a report to the AIO. All of them go through here: one that isn't taken
 * means the AIO is gone, until aio_connect() gets it back.
 *
 * \param report the 65 bytes to send
 * \return 0 on success, -1 if the AIO is gone
 */
int aio_write(const unsigned char *report)
{
    if (aio == NULL)
        return -1;
    if (hid_write(aio, report, 65) >= 0)
        return 0;
    aio_close();
    if (aio_connected)
        fprintf(stderr, "Lost the AIO device, trying to get it back every %d s\n",
                AIO_RETRY_MS / 1000);
    aio_connected = 0;
    return -1;
}

/**
 * Send a choice to the AIO.
 *
 * \param choice the choice
 * \return 0 on success, -1 if the AIO didn't take all of it
 */
int apply_choice(const Choice *choice)
{
    if (choice->mode == CUSTOMIZE)
        return apply_curves(&choice->profile);
    return set_fan_mode(choice->mode);
}

/**
 * The CPU temperature to act on. Without a known one, assume the worst: too loud
 * is better than too hot.
 */
int assumed_temperature(void)
{
    return (current_temp > 0) ? current_temp : UNKNOWN_CPU_TEMP;
}

/**
 * The temperature to send to the AIO. Asking for it doesn't change it, so it can
 * be sent as often as needed.
 */
int cooler_temperature(void)
{
    return (cooler_temp > 0) ? cooler_temp : assumed_temperature();
}

/**
 * Follow the CPU temperature, once per cycle. A custom profile gets every rise at
 * once but cools down slowly, also from the assumed temperature once a lost sensor
 * is back. Built-in modes always get the real temperature.
 */
void update_cooler_temperature(void)
{
    int target = assumed_temperature();

    if ((current.mode != CUSTOMIZE) || (cooler_temp == 0) || (target >= cooler_temp)) {
        cooler_temp = target;
        return;
    }
    // A reload cuts a cycle short, which must not speed up the cooldown
    if (now_ms() < next_cooldown)
        return;
    next_cooldown = now_ms() + CYCLE_MS;
    cooler_temp -= COOLDOWN_STEP;
    if (cooler_temp < target)
        cooler_temp = target;
}

/**
 * Open the AIO and give it the current choice.
 *
 * \return 0 on success, -1 if it is absent or doesn't take everything
 */
int aio_connect(void)
{
    long now = now_ms();

    next_aio_retry = now + ((now < quick_retries_until) ? CYCLE_MS : AIO_RETRY_MS);
    aio_close();
    aio = hid_open(AIO_VID, AIO_PID, NULL);
    // Try every kind of report the loop sends. An AIO that refuses one of them
    // would otherwise be lost again right after each attempt.
    if ((apply_choice(&current) != 0) || (push_temperature(cooler_temperature()) != 0) ||
        (read_fan_speeds() != 0))
        return -1;
    aio_connected = 1;
    return 0;
}

/**
 * Try to get a lost AIO back, unless that was tried a moment ago.
 */
void aio_retry(void)
{
    if (!aio_connected && (now_ms() >= next_aio_retry) && (aio_connect() == 0))
        fprintf(stderr, "The AIO device is back\n");
}

/**
 * Make a choice the current one, provided the AIO takes it.
 *
 * \param choice the choice, already validated
 * \return 0 on success, -1 if the previous choice stays current
 */
int change_choice(const Choice *choice)
{
    if (!aio_connected)
        return -1;
    if (apply_choice(choice) != 0) {
        // Some of the reports may have got through. New duties at the old
        // temperatures are nobody's choice, so put the previous one back now
        // if the AIO is still there.
        aio_retry();
        return -1;
    }
    current = *choice;
    // A profile chosen before the next cycle must not resume an old cooldown
    if (current.mode != CUSTOMIZE)
        cooler_temp = assumed_temperature();
    return 0;
}

/**
 * Give the AIO the current choice again after the system slept. It may have lost
 * its settings without any write failing, or need to be opened again.
 */
void restore_after_sleep(void)
{
    fprintf(stderr, "The system woke up, applying the current mode again\n");
    quick_retries_until = now_ms() + WAKE_RETRY_MS;
    next_aio_retry = 0;
    if (aio_connected)
        apply_choice(&current);
    // Only does something if the AIO was gone already, or is since that attempt
    aio_retry();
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
 * Switch to another choice and save it, for the commands that do so.
 *
 * \param choice the choice, already validated
 * \param answer buffer the answer is written to
 * \param answer_size size of the answer buffer
 */
void control_change(const Choice *choice, char *answer, size_t answer_size)
{
    if (change_choice(choice) != 0)
        snprintf(answer, answer_size, "ERR cooler not connected\n");
    else if (state_save() != 0)
        snprintf(answer, answer_size, "OK saved=0\n");
    else
        snprintf(answer, answer_size, "OK\n");
}

/**
 * Execute a MODE command.
 *
 * \param args the command, after its keyword
 * \param answer buffer the answer is written to
 * \param answer_size size of the answer buffer
 */
void control_set_mode(const char *args, char *answer, size_t answer_size)
{
    Choice next = current;
    int mode = parse_number(&args);

    if ((mode < 0) || (*args != '\0')) {
        snprintf(answer, answer_size, "ERR bad mode\n");
        return;
    }
    if (!is_builtin(mode)) {
        snprintf(answer, answer_size, "ERR unsupported mode %d\n", mode);
        return;
    }
    next.mode = next.last_builtin = mode;
    control_change(&next, answer, answer_size);
}

/**
 * Execute a PROFILE command.
 *
 * \param args the command, after its keyword
 * \param answer buffer the answer is written to
 * \param answer_size size of the answer buffer
 */
void control_set_profile(const char *args, char *answer, size_t answer_size)
{
    Choice next = current;
    char reason[128];

    if (!CURVES_ENABLED) {
        snprintf(answer, answer_size, "ERR curves unsupported\n");
        return;
    }
    if (profile_parse(args, &next.profile, reason, sizeof(reason)) != 0) {
        snprintf(answer, answer_size, "ERR %s\n", reason);
        return;
    }
    next.mode = CUSTOMIZE;
    control_change(&next, answer, answer_size);
}

/**
 * Answer a GETPROFILE command.
 *
 * \param answer buffer the answer is written to
 * \param answer_size size of the answer buffer
 */
void control_get_profile(char *answer, size_t answer_size)
{
    char curves[GROUP_COUNT][CURVE_TEXT_SIZE];
    int group;

    if (!CURVES_ENABLED) {
        snprintf(answer, answer_size, "ERR curves unsupported\n");
    }
    else if (current.profile.id[0] == '\0') {
        snprintf(answer, answer_size, "ERR no profile configured\n");
    }
    else {
        for (group = 0; group < GROUP_COUNT; group++)
            curve_format(&current.profile.curves[group], curves[group]);
        snprintf(answer, answer_size, "OK id=%s radiator=%s waterblock=%s pump=%s\n",
                 current.profile.id, curves[RADIATOR], curves[WATERBLOCK], curves[PUMP]);
    }
}

/**
 * Execute one control command and build the answer sent back to the client.
 * "cooler not connected" and "curves unsupported" are part of the protocol: clients
 * compare with them, so they can't be reworded. The other reasons can.
 *
 * \param cmd the command line received from the client
 * \param answer buffer the answer is written to
 * \param answer_size size of the answer buffer
 */
void control_execute(const char *cmd, char *answer, size_t answer_size)
{
    size_t len;

    if (!strncmp(cmd, "MODE ", 5))
        control_set_mode(cmd + 5, answer, answer_size);
    else if (!strcmp(cmd, "PROFILE") || !strncmp(cmd, "PROFILE ", 8))
        control_set_profile(cmd + ((cmd[7] == ' ') ? 8 : 7), answer, answer_size);
    else if (!strcmp(cmd, "GETPROFILE"))
        control_get_profile(answer, answer_size);
    else if (!strcmp(cmd, "STATUS")) {
        len = snprintf(answer, answer_size, "OK mode=%d temp=%d aio=%d sensor=%d", current.mode,
                       current_temp, aio_connected, current_temp > 0);
        if (current.mode == CUSTOMIZE)
            len += snprintf(answer + len, answer_size - len, " profile=%s", current.profile.id);
        if (rpm_valid)
            len += snprintf(answer + len, answer_size - len,
                            " pump=%d fan1=%d fan2=%d fan3=%d wbfan=%d", rpm_pump, rpm_fan1,
                            rpm_fan2, rpm_fan3, rpm_waterblock);
        snprintf(answer + len, answer_size - len, "\n");
    }
    else if (!strcmp(cmd, "PING"))
        snprintf(answer, answer_size, "OK\n");
    else if (!strcmp(cmd, "CAPS"))
        snprintf(answer, answer_size, "OK version=%d modes=0,1,2,4,5 persist=1 curves=%d rpm=%d\n",
                 PROTOCOL_VERSION, CURVES_ENABLED, rpm_valid);
    else
        snprintf(answer, answer_size, "ERR unknown command\n");
}

/**
 * Read a client's request, which ends with a newline and may arrive in pieces.
 * One that is cut off or too long is refused rather than taken for whatever
 * shorter request it starts with.
 *
 * \param fd the connection
 * \param cmd buffer of REQUEST_MAX + 1 that receives the line, without its end
 * \return NULL on success, the reason otherwise, empty if nothing was sent
 */
const char *control_read_request(int fd, char *cmd)
{
    struct pollfd pfd = { .fd = fd, .events = POLLIN };
    long deadline = now_ms() + REQUEST_TIMEOUT_MS;
    long remaining;
    size_t len = 0;
    ssize_t n;
    char *end;
    int too_long = 0;

    // One deadline for the whole request: a client that sends it byte by byte
    // must not stall the temperature loop either
    while ((remaining = deadline - now_ms()) > 0) {
        n = poll(&pfd, 1, (int)remaining);
        if (n > 0)
            n = recv(fd, cmd + len, REQUEST_MAX - len, MSG_DONTWAIT);
        else if (n == 0)
            break;
        if (n < 0) {
            if ((errno == EINTR) || (errno == EAGAIN))
                continue;
            return "";
        }
        if (n == 0)
            break;
        end = memchr(cmd + len, '\n', n);
        len += n;
        if ((end != NULL) && !too_long) {
            *end = '\0';
            // A zero byte would hide whatever follows it
            if (strlen(cmd) != (size_t)(end - cmd))
                return "unknown command";
            if ((end > cmd) && (end[-1] == '\r'))
                end[-1] = '\0';
            return NULL;
        }
        if (end != NULL)
            break;
        if (len == REQUEST_MAX) {
            // Take in the rest, so that the client can finish sending and
            // gets to read the answer
            too_long = 1;
            len = 0;
        }
    }
    if (too_long)
        return "request too long";
    return (len > 0) ? "incomplete request" : "";
}

/**
 * Accept one client, answer its command, and hang up.
 *
 * \param listen_fd the listening control socket
 */
void control_serve(int listen_fd)
{
    int fd;
    char cmd[REQUEST_MAX + 1], answer[256] = "";
    const char *problem;
    struct timeval tv;

    fd = accept(listen_fd, NULL, NULL);
    if (fd < 0)
        return;

    // A client that doesn't take its answer must not stall the temperature loop
    tv.tv_sec = 0;
    tv.tv_usec = 200*1000;
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    problem = control_read_request(fd, cmd);
    if (problem == NULL)
        control_execute(cmd, answer, sizeof(answer));
    else if (problem[0] != '\0')
        snprintf(answer, sizeof(answer), "ERR %s\n", problem);
    if (answer[0] != '\0')
        send(fd, answer, strlen(answer), 0);
    close(fd);
}

/**
 * Serve control clients for at most timeout_ms milliseconds. This replaces the
 * plain sleep the temperature loop used to do between two reads.
 *
 * \param listen_fd the listening control socket, or -1 if there is none
 * \param timeout_ms how long to wait before returning
 */
void control_poll(int listen_fd, int timeout_ms)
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
        if (ret > 0) {
            // The AIO comes first after a sleep. The client is served right after,
            // so its request can neither fail on a stale handle nor be overwritten.
            if (has_slept())
                break;
            control_serve(listen_fd);
        }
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
 * Do what the signal handlers have left pending, and the retries that are due.
 *
 * \param listen_fd the listening control socket, or -1 if there is none
 */
void daemon_housekeeping(int listen_fd)
{
    Choice saved;
    char running[STATE_SIZE];
    int had_group = group_applied;
    int reloading = reload_requested;

    if (reloading) {
        reload_requested = 0;
        if (state_load(&saved, current.mode) == 0) {
            state_format(&current, running);
            if (strcmp(running, saved_state) && (change_choice(&saved) != 0))
                fprintf(stderr, "Cannot write the reloaded state to the AIO\n");
        }
    }
    aio_retry();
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
 * \return 0 on success, even without an answer, -1 if the AIO is gone
 */
int read_fan_speeds(void)
{
    unsigned char request[65], reply[65];
    int i;

    if (aio == NULL)
        return -1;
    // Earlier reports must not be mistaken for the answer
    for (i = 0; (i < 32) && (hid_read_timeout(aio, reply, sizeof(reply), 0) > 0); i++)
        ;
    rpm_valid = 0;
    memset(request, 0, sizeof(request));
    request[0] = 0xD0;
    request[1] = 0x31;
    if (aio_write(request) != 0)
        return -1;
    if ((hid_read_timeout(aio, reply, sizeof(reply), 100) < 12) || (reply[1] != 0x31))
        return 0;
    rpm_fan1 = reply[2] | (reply[3] << 8);
    rpm_fan2 = reply[4] | (reply[5] << 8);
    rpm_fan3 = reply[6] | (reply[7] << 8);
    rpm_waterblock = reply[8] | (reply[9] << 8);
    rpm_pump = reply[10] | (reply[11] << 8);
    rpm_valid = 1;
    return 0;
}

// Replace the functions of libsensors that print configuration errors
static void ignore_parse_error(const char *err, int lineno)
{
    (void)err;
    (void)lineno;
}

static void ignore_parse_error_wfn(const char *err, const char *filename, int lineno)
{
    (void)err;
    (void)filename;
    (void)lineno;
}

/**
 * Look for the CPU temperature sensor. libsensors only lists the chips that were
 * there when it was initialized, so it has to start over each time.
 *
 * \return 0 on success, -1 if there is no supported sensor
 */
int sensor_find(void)
{
    const sensors_chip_name *chip;
    const sensors_feature *feature;
    int ret, nf, nr = 0;

    next_sensor_search = now_ms() + SENSOR_RETRY_MS;
    // Frees the chips, so the pointers have to go as well
    sensor_chip = NULL;
    sensor_input = NULL;
    sensors_cleanup();
    ret = sensors_init(NULL);
    if (ret != 0) {
        // Once is enough for this and for what libsensors itself has printed
        if (!sensor_lost)
            fprintf(stderr, "Error while initializing libsensor: %d\n", ret);
        sensors_parse_error = ignore_parse_error;
        sensors_parse_error_wfn = ignore_parse_error_wfn;
        return -1;
    }

    while ((chip = sensors_get_detected_chips(NULL, &nr)) != NULL) {
        // Only these chips give CPU temperatures
        if (strcmp(chip->prefix, "coretemp") && strcmp(chip->prefix, "k10temp"))
            continue;
        nf = 0;
        while ((feature = sensors_get_features(chip, &nf)) != NULL) {
            // This feature is the global core CPU temperature
            if ((feature->type != SENSORS_FEATURE_TEMP) || strcmp(feature->name, "temp1"))
                continue;
            sensor_input = sensors_get_subfeature(chip, feature, SENSORS_SUBFEATURE_TEMP_INPUT);
            if (sensor_input != NULL) {
                sensor_chip = chip;
                return 0;
            }
        }
    }
    return -1;
}

/**
 * Update the CPU temperature. A few failed readings are bridged with the last good
 * one. After that it is unknown until a reading succeeds.
 */
void read_cpu_temperature(void)
{
    double temp;

    // A sensor that stopped working is searched for too: its chip may be back
    // under another path, for instance after its module was reloaded
    if ((current_temp == 0) && (now_ms() >= next_sensor_search))
        sensor_find();

    // NaN fails the comparisons as well
    if ((sensor_chip != NULL) &&
        (sensors_get_value(sensor_chip, sensor_input->number, &temp) == 0) &&
        (temp >= MIN_CPU_TEMP) && (temp <= MAX_CPU_TEMP)) {
        if (sensor_lost)
            fprintf(stderr, "The CPU temperature is readable again\n");
        current_temp = (int)temp;
        failed_readings = 0;
        sensor_lost = 0;
        return;
    }

    if ((current_temp > 0) && (++failed_readings < SENSOR_MAX_FAILURES))
        return;
    current_temp = 0;
    failed_readings = 0;
    if (!sensor_lost)
        fprintf(stderr, "%s. Running the cooler as if the CPU were hot, and looking for a "
                        "sensor every %d s\n",
                (sensor_chip != NULL) ? "Cannot read the CPU temperature"
                                      : "No supported CPU temperature sensor found "
                                        "(need coretemp or k10temp with temp1)",
                SENSOR_RETRY_MS / 1000);
    sensor_lost = 1;
}

/**
 * The daemon's loop: serve control clients, and keep the AIO informed of the CPU
 * temperature. Returns when the daemon is asked to stop. Neither a missing AIO
 * nor a missing sensor ends it.
 *
 * \param listen_fd the listening control socket, or -1 if there is none
 */
void monitor_cpu_temperature(int listen_fd)
{
    int woke_up;

    while (!stop) {
        // Serve control clients until the next reading
        control_poll(listen_fd, CYCLE_MS);
        if (stop)
            break;
        woke_up = has_slept();
        if (woke_up) {
            handled_sleep = slept_ms();
            // The CPU may be far cooler by now, so start from the next reading
            cooler_temp = 0;
        }
        // Before anything is applied, so that it comes with the new temperature
        read_cpu_temperature();
        update_cooler_temperature();
        if (woke_up)
            restore_after_sleep();
        daemon_housekeeping(listen_fd);
        push_temperature(cooler_temperature());
        read_fan_speeds();
    }
}

/**
 * Send the CPU temperature to the AIO (cmd 0x85).
 *
 * \param itemp the temperature, in degrees
 * \return 0 on success, -1 if the AIO didn't take it
 */
int push_temperature(int itemp)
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
    return aio_write(buf);
}

/**
 * Send a profile's curves to the AIO: duties with cmd 0x40, temperatures
 * with cmd 0x41. Each zone takes eight bytes, the mode then seven values.
 *
 * \param profile the profile
 * \return 0 on success, -1 if the AIO didn't take all of it
 */
int apply_curves(const Profile *profile)
{
    unsigned char duties[65], temps[65];
    const Curve *curve;
    int zone, i, offset;

    memset(duties,0,sizeof(duties));
    memset(temps,0,sizeof(temps));
    duties[0] = temps[0] = 0xD0;
    duties[1] = 0x40;
    temps[1] = 0x41;
    for (zone = 0; zone < ZONE_COUNT; zone++) {
        curve = &profile->curves[zone_groups[zone]];
        offset = 2 + zone * 8;
        duties[offset] = temps[offset] = CUSTOMIZE;
        for (i = 0; i < CURVE_POINTS; i++) {
            duties[offset + 1 + i] = curve->duty[i];
            temps[offset + 1 + i] = curve->temp[i];
        }
    }
    if ((aio_write(duties) != 0) || (aio_write(temps) != 0))
        return -1;
    // The AIO only picks a duty when it is given a temperature
    return push_temperature(cooler_temperature());
}


/**
 * Set the fan mode.
 * 
 * \param fan_mode the choosen fan mode
 * \return 0 on success, -1 if the AIO didn't take all of it
 */
int set_fan_mode(int fan_mode) 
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
    if (aio_write(buf) != 0)
        return -1;
    buf[1] = 0x41;
    return aio_write(buf);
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
    Choice saved;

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
        else if (!strcmp(argv[i], "--version")) {
            printf("coreliquid %s (protocol %d)\n", DRIVER_VERSION, PROTOCOL_VERSION);
            exit(0);
        }
    }
    
    // Initialize the hidapi library
    hid_init();
    // For the daemon, -M is only the default: what the user last chose wins
    current.mode = fan_mode;
    if (start_daemon && (state_load(&saved, fan_mode) == 0))
        current = saved;
    if (start_daemon) {
        // Sleep before this doesn't matter, everything is about to be applied
        handled_sleep = slept_ms();
        // Before the AIO, which would otherwise be told that the CPU is hot
        read_cpu_temperature();
        update_cooler_temperature();
        // Clients can only be told what is wrong if the daemon runs regardless
        if (aio_connect() != 0)
            fprintf(stderr, "Cannot reach the AIO device, trying again every %d s. "
                            "Is it plugged in?\n", AIO_RETRY_MS / 1000);
    }
    else {
        aio = hid_open(AIO_VID, AIO_PID, NULL);
        if (aio == NULL) {
            fprintf(stderr, "Cannot open the AIO device. Is it plugged in, and do you have the rights?\n");
            status = -1;
        }
        else if (apply_choice(&current) != 0) {
            fprintf(stderr, "Cannot write to the AIO device\n");
            status = -1;
        }
    }
    // Start daemon if requested
    if (start_daemon) {
        signal(SIGTERM, stopit);
        signal(SIGHUP, reloadit);
        // A client hanging up mid-answer must not kill the daemon
        signal(SIGPIPE, SIG_IGN);
        listen_fd = control_open();
        monitor_cpu_temperature(listen_fd);
        // Custom duties only follow temperatures this daemon pushes, so don't
        // leave them frozen once it is gone
        if (current.mode == CUSTOMIZE)
            set_fan_mode(SMART);
        if (listen_fd >= 0) {
            close(listen_fd);
            unlink(CONTROL_SOCK);
        }
        sensors_cleanup();
    }
    // Close the device
    aio_close();
    // Finalize the hidapi library
    hid_exit();

    exit((status == 0) ? 0 : 1);
}
