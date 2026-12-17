#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

/* Managed browser launcher (v3.6 I-18).
 *
 * The guest kernel keeps the browser profile private from terminal cgroups so
 * a shell cannot read its cookies. A browser started from a terminal used to
 * inherit that cgroup, could not read its own profile ("Profile error
 * occurred") and never saw the persona's sign-in. This setuid entrypoint moves
 * such a start into the desktop session cgroup, the same place a desktop
 * shortcut starts Chrome, and drops back to the caller's identity before the
 * vendor launcher runs. Because the started browser can read the profile,
 * terminal starts accept only ordinary window options and web addresses and a
 * fixed environment; the desktop session's own starts are passed through. */

#ifndef LW_DESKTOP_CGROUP
#define LW_DESKTOP_CGROUP "/sys/fs/cgroup/user.slice/user-1000.slice/cgroup.procs"
#endif
#define LW_TRUSTED_CGROUP "0::/user.slice/user-1000.slice"
#define LW_TARGET_UID 1000
#define LW_PROFILE "/var/lib/chromium/profile"
#define LW_MAX_ARGS 64

#define COUNT(values) (sizeof(values) / sizeof((values)[0]))

static const char *const exact_options[] = {
    "--start-maximized",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-translate",
    "--new-window",
    "--new-tab",
    "--start-fullscreen",
    "--version",
    "--product-version",
};

static const char *const forbidden_prefixes[] = {
    "--remote-debugging",
    "--remote-allow-origins",
    "--disable-web-security",
    "--no-sandbox",
    "--user-data-dir",
};

static int has_prefix(const char *value, const char *prefix) {
    return strncmp(value, prefix, strlen(prefix)) == 0;
}

static int web_address(const char *value) {
    if (strcmp(value, "about:blank") == 0) {
        return 1;
    }
    if (!has_prefix(value, "https://") && !has_prefix(value, "http://")) {
        return 0;
    }
    for (const unsigned char *cursor = (const unsigned char *)value; *cursor; ++cursor) {
        if (*cursor <= ' ' || *cursor == 0x7f) {
            return 0;
        }
    }
    return 1;
}

static int digits_pair(const char *value) {
    int digits = 0;
    int commas = 0;
    for (const char *cursor = value; *cursor; ++cursor) {
        if (*cursor >= '0' && *cursor <= '9') {
            ++digits;
        } else if (*cursor == ',' && digits > 0 && commas == 0) {
            ++commas;
        } else {
            return 0;
        }
    }
    return digits > 1 && commas == 1 && value[strlen(value) - 1] != ',';
}

static int language(const char *value) {
    size_t length = strlen(value);
    if (length < 2 || length > 16) {
        return 0;
    }
    for (const char *cursor = value; *cursor; ++cursor) {
        int letter = (*cursor >= 'a' && *cursor <= 'z') || (*cursor >= 'A' && *cursor <= 'Z');
        if (!letter && *cursor != '-' && *cursor != '_') {
            return 0;
        }
    }
    return 1;
}

/* Arguments a terminal may pass to the shared signed-in browser. */
int lw_terminal_argument_allowed(const char *value) {
    for (size_t index = 0; index < COUNT(exact_options); ++index) {
        if (strcmp(value, exact_options[index]) == 0) {
            return 1;
        }
    }
    if (has_prefix(value, "--app=")) {
        return web_address(value + 6);
    }
    if (has_prefix(value, "--window-size=")) {
        return digits_pair(value + 14);
    }
    if (has_prefix(value, "--window-position=")) {
        return digits_pair(value + 18);
    }
    if (has_prefix(value, "--lang=")) {
        return language(value + 7);
    }
    return value[0] != '-' && web_address(value);
}

int lw_forbidden_argument(const char *value) {
    for (size_t index = 0; index < COUNT(forbidden_prefixes); ++index) {
        if (has_prefix(value, forbidden_prefixes[index])) {
            return 1;
        }
    }
    return 0;
}

#ifndef LW_TEST_MODE
static const char *const vendors[] = {
    "/usr/lib/chromium/chromium",
    "/usr/lib/chromium-browser/chromium-browser",
    "/usr/bin/chromium.image-launcher",
    "/usr/bin/chromium-browser.image-launcher",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/opt/google/chrome/google-chrome",
};

static const char *const environment_names[] = {
    "DISPLAY",
    "XAUTHORITY",
    "LANG",
    "LANGUAGE",
    "LC_ALL",
    "TZ",
    "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
    "DBUS_SESSION_BUS_ADDRESS",
};

static int in_desktop_session(void) {
    char line[256];
    FILE *stream = fopen("/proc/self/cgroup", "r");

    if (stream == NULL) {
        return 0;
    }
    while (fgets(line, sizeof(line), stream) != NULL) {
        line[strcspn(line, "\r\n")] = '\0';
        if (strcmp(line, LW_TRUSTED_CGROUP) == 0) {
            fclose(stream);
            return 1;
        }
    }
    fclose(stream);
    return 0;
}

static int enter_desktop_session(void) {
    char pid[32];
    int length = snprintf(pid, sizeof(pid), "%ld\n", (long)getpid());
    int fd;
    ssize_t written;

    if (length <= 0 || (size_t)length >= sizeof(pid)) {
        return -1;
    }
    fd = open(LW_DESKTOP_CGROUP, O_WRONLY | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    written = write(fd, pid, (size_t)length);
    if (written != (ssize_t)length) {
        int saved = errno;
        close(fd);
        errno = saved;
        return -1;
    }
    return close(fd);
}

static int trusted_vendor(const char *path) {
    struct stat metadata;
    int known = 0;
    for (size_t index = 0; index < COUNT(vendors); ++index) {
        known |= strcmp(path, vendors[index]) == 0;
    }
    return known && lstat(path, &metadata) == 0 && S_ISREG(metadata.st_mode)
        && metadata.st_uid == 0 && !(metadata.st_mode & 0022);
}

static char **fixed_environment(void) {
    static char *environment[COUNT(environment_names) + 4];
    size_t count = 0;
    environment[count++] = "PATH=/usr/local/bin:/usr/bin:/bin";
    environment[count++] = "HOME=/home/user";
    environment[count++] = "USER=user";
    for (size_t index = 0; index < COUNT(environment_names); ++index) {
        const char *value = getenv(environment_names[index]);
        size_t size;
        char *entry;
        if (value == NULL) {
            continue;
        }
        size = strlen(environment_names[index]) + strlen(value) + 2;
        entry = malloc(size);
        if (entry == NULL) {
            return NULL;
        }
        snprintf(entry, size, "%s=%s", environment_names[index], value);
        environment[count++] = entry;
    }
    environment[count] = NULL;
    return environment;
}

/* usage: browser-launch <vendor-launcher> [chrome arguments...] */
int main(int argc, char **argv) {
    uid_t real_uid = getuid();
    gid_t real_gid = getgid();
    char *exec_argv[LW_MAX_ARGS + 5];
    char **environment = NULL;
    int terminal = 0;
    int count = 0;

    if (argc < 2 || !trusted_vendor(argv[1])) {
        fputs("browser: the browser installation is incomplete\n", stderr);
        return 127;
    }
    if (argc - 2 > LW_MAX_ARGS) {
        fputs("browser: too many arguments\n", stderr);
        return 64;
    }
    for (int index = 2; index < argc; ++index) {
        if (lw_forbidden_argument(argv[index])) {
            fputs("Managed browser debugging and sandbox overrides are disabled.\n", stderr);
            return 64;
        }
    }
    if (real_uid == LW_TARGET_UID && !in_desktop_session()) {
        terminal = 1;
        for (int index = 2; index < argc; ++index) {
            if (!lw_terminal_argument_allowed(argv[index])) {
                fprintf(stderr, "browser: unsupported option or address: %s\n",
                        argv[index]);
                return 64;
            }
        }
        if (geteuid() != 0 || enter_desktop_session() != 0) {
            perror("browser: cannot open the desktop session");
            return 126;
        }
        environment = fixed_environment();
        if (environment == NULL || chdir("/home/user") != 0) {
            return 126;
        }
    }
    if (geteuid() == 0 && real_uid != 0
        && (setgroups(0, NULL) != 0 || setresgid(real_gid, real_gid, real_gid) != 0
            || setresuid(real_uid, real_uid, real_uid) != 0)) {
        return 126;
    }
    exec_argv[count++] = argv[1];
    exec_argv[count++] = "--disable-background-networking";
    exec_argv[count++] = "--disable-component-update";
    exec_argv[count++] = "--user-data-dir=" LW_PROFILE;
    for (int index = 2; index < argc; ++index) {
        exec_argv[count++] = argv[index];
    }
    exec_argv[count] = NULL;
    if (terminal) {
        execve(argv[1], exec_argv, environment);
    } else {
        execv(argv[1], exec_argv);
    }
    fprintf(stderr, "browser: %s\n", strerror(errno));
    return 126;
}
#endif
