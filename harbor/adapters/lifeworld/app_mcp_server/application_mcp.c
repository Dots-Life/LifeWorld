#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

/* Ordinary application launcher; only public product hostnames enter the guest. */

#define LW_PRODUCT_CGROUP "/sys/fs/cgroup/user.slice/user-1000.slice/cgroup.procs"
#define LW_TARGET_UID 1000

static int is_app_id(const char *value) {
    if (value == NULL || *value == '\0' || *value < 'a' || *value > 'z') {
        return 0;
    }
    for (const char *cursor = value; *cursor != '\0'; ++cursor) {
        int lower = (*cursor >= 'a' && *cursor <= 'z');
        int digit = (*cursor >= '0' && *cursor <= '9');
        if (!lower && !digit && *cursor != '_' && *cursor != '-') {
            return 0;
        }
    }
    return 1;
}

static int is_hostname(const char *value) {
    size_t length = 0;
    if (value == NULL || *value == '\0' || *value == '.' || *value == '-') {
        return 0;
    }
    for (const char *cursor = value; *cursor != '\0'; ++cursor, ++length) {
        int lower = (*cursor >= 'a' && *cursor <= 'z');
        int digit = (*cursor >= '0' && *cursor <= '9');
        if (!lower && !digit && *cursor != '.' && *cursor != '-') {
            return 0;
        }
        if (*cursor == '.' && cursor[1] == '.') {
            return 0;
        }
    }
    return length <= 253 && value[length - 1] != '.' && value[length - 1] != '-';
}

/* The setuid launcher is the authority for the app-to-host binding.  A caller
 * may name an installed app, but may not redirect that app to an arbitrary
 * host by supplying --host. */
static int host_for_app(const char *app_id, const char *requested, char *host,
                        size_t host_size) {
    int descriptor = open("/etc/app-connector/hosts", O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (descriptor < 0) {
        return -1;
    }
    struct stat metadata;
    if (fstat(descriptor, &metadata) != 0 || !S_ISREG(metadata.st_mode)
        || metadata.st_uid != 0 || (metadata.st_mode & 0022)) {
        close(descriptor);
        errno = EPERM;
        return -1;
    }
    FILE *hosts = fdopen(descriptor, "r");
    if (hosts == NULL) { close(descriptor); return -1; }
    char line[512];
    int found = 0;
    while (fgets(line, sizeof(line), hosts) != NULL) {
        char candidate_id[128];
        char candidate_host[256];
        char extra;
        if (sscanf(line, "%127s %255s %c", candidate_id, candidate_host, &extra) != 2
            || !is_app_id(candidate_id) || !is_hostname(candidate_host)) {
            fclose(hosts);
            errno = EINVAL;
            return -1;
        }
        if (strcmp(candidate_id, app_id) != 0) {
            continue;
        }
        if (requested != NULL && strcmp(requested, candidate_host) != 0) {
            fclose(hosts);
            errno = EPERM;
            return -2;
        }
        if (strlen(candidate_host) >= host_size) {
            fclose(hosts);
            errno = EOVERFLOW;
            return -1;
        }
        strcpy(host, candidate_host);
        found = 1;
        break;
    }
    fclose(hosts);
    if (!found) {
        errno = ENOENT;
        return -1;
    }
    return 0;
}

static int in_product_cgroup(void) {
    char line[256];
    FILE *stream = fopen("/proc/self/cgroup", "r");

    if (stream == NULL) {
        return 0;
    }
    while (fgets(line, sizeof(line), stream) != NULL) {
        line[strcspn(line, "\r\n")] = '\0';
        if (strcmp(line, "0::/user.slice/user-1000.slice") == 0) {
            fclose(stream);
            return 1;
        }
    }
    fclose(stream);
    return 0;
}

static int enter_product_cgroup(void) {
    char pid[32];
    int length;
    int fd;
    ssize_t written;

    length = snprintf(pid, sizeof(pid), "%ld\n", (long)getpid());
    if (length <= 0 || (size_t)length >= sizeof(pid)) {
        return -1;
    }
    fd = open(LW_PRODUCT_CGROUP, O_WRONLY | O_CLOEXEC);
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

static int prepare_product_network(uid_t real_uid) {
    if (real_uid != LW_TARGET_UID || in_product_cgroup()) {
        return 0;
    }
    if (geteuid() != 0) {
        errno = EPERM;
        return -1;
    }
    if (enter_product_cgroup() != 0) {
        return -1;
    }
    return 0;
}

int main(int argc, char **argv) {
    char *app_id = NULL;
    const char *host_argument = NULL;
    int list_tools = 0;
    for (int index = 1; index < argc; ++index) {
        if (strcmp(argv[index], "--list-tools") == 0) {
            list_tools = 1;
        } else if (strcmp(argv[index], "--host") == 0) {
            if (host_argument != NULL || index + 1 >= argc) {
                fputs("application host option requires one value\n", stderr);
                return 64;
            }
            host_argument = argv[++index];
        } else if (app_id == NULL) {
            app_id = argv[index];
        } else {
            fputs("unsupported application launcher argument\n", stderr);
            return 64;
        }
    }
    if (!is_app_id(app_id)
        || (host_argument != NULL && !is_hostname(host_argument))) {
        fputs("usage: app-connector <app_id> [--host <hostname>] [--list-tools]\n", stderr);
        return 64;
    }
    uid_t real_uid = getuid();
    gid_t real_gid = getgid();
    /* Only this fixed binary runs while privileged and in the product cgroup.
     * The protected catalogue is intentionally unreadable from a work cgroup. */
    if (prepare_product_network(real_uid) != 0) {
        perror("application network policy");
        return 126;
    }
    char host[256];
    host[0] = '\0';
    int host_status = host_for_app(app_id, host_argument, host, sizeof(host));
    if (host_status != 0) {
        if (host_status == -2) {
            fputs("application host does not match the sealed app binding\n", stderr);
        } else {
            perror("application host table");
        }
        return 69;
    }

    /* Do not carry attacker-controlled loader hooks, Node preload modules,
     * proxy settings, or search paths across the setuid boundary. */
    if (clearenv() != 0
        || setenv("PATH", "/usr/local/bin:/usr/bin:/bin", 1) != 0
        || setenv("HOME", "/home/user", 1) != 0
        || setenv("LANG", "C.UTF-8", 1) != 0
        || setenv("TMPDIR", "/tmp", 1) != 0
        || setenv("APPLICATION_HOST", host, 1) != 0) {
        return 126;
    }
    if (chdir("/usr/local/libexec/app-connector") != 0) return 126;
    if (geteuid() == 0 && (setgroups(0, NULL) != 0
        || setresgid(real_gid, real_gid, real_gid) != 0
        || setresuid(real_uid, real_uid, real_uid) != 0)) return 126;
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) return 126;

    char *exec_argv[5] = {
        "node",
        "/usr/local/libexec/app-connector/src/index.js",
        app_id,
        NULL,
        NULL,
    };
    if (list_tools) {
        exec_argv[3] = "--list-tools";
    }
    execv("/usr/local/bin/node", exec_argv);
    fprintf(stderr, "cannot start application tools: %s\n", strerror(errno));
    return 126;
}
