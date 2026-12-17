#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <unistd.h>

#ifndef LW_REAL_BASH
#define LW_REAL_BASH "/usr/local/lib/desktop-helpers/shells/bash"
#endif
#ifndef LW_REAL_DASH
#define LW_REAL_DASH "/usr/local/lib/desktop-helpers/shells/dash"
#endif
#ifndef LW_WORK_CLI
#define LW_WORK_CLI "/sys/fs/cgroup/user.slice/user-1000.slice/vte-spawn-1.scope/cgroup.procs"
#endif
#ifndef LW_TRUSTED_CGROUP
#define LW_TRUSTED_CGROUP "0::/user.slice/user-1000.slice"
#endif
#ifndef LW_TARGET_UID
#define LW_TARGET_UID 1000
#endif

extern char **environ;

static const char *base_name(const char *path)
{
    const char *slash = strrchr(path, '/');
    return slash ? slash + 1 : path;
}

static int private_environment_name(const char *entry)
{
    static const char *const exact[] = {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "DESKTOP_MODEL_API_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITLAB_TOKEN",
        "HF_TOKEN",
        "OPENAI_API_KEY",
        "OPENAI_AUTH_TOKEN",
    };
    /* Platform and service credentials are matched by the suffix rules
     * below. This setuid binary is readable in the guest, so it carries no
     * platform-specific variable names. */
    const char *equals = strchr(entry, '=');
    size_t length = equals ? (size_t)(equals - entry) : strlen(entry);
    size_t index;

    for (index = 0; index < sizeof(exact) / sizeof(exact[0]); index++) {
        if (strlen(exact[index]) == length &&
            strncmp(entry, exact[index], length) == 0)
            return 1;
    }
    /* Codex CLI delayed wakeups run `codex queue --thread "$CODEX_THREAD_ID"`
     * inside bash and need CODEX_HOME to locate the thread rollout store. */
    static const char *const allowed[] = {
        "CODEX_HOME",
        "CODEX_THREAD_ID",
    };
    for (index = 0; index < sizeof(allowed) / sizeof(allowed[0]); index++) {
        if (strlen(allowed[index]) == length &&
            strncmp(entry, allowed[index], length) == 0)
            return 0;
    }
    /* v3.6 F-11: variables that only describe the agent client or the model
     * endpoint, never an ordinary user's shell. Dropping them keeps `env` in
     * a terminal looking like a normal desktop session. */
    static const char *const prefixes[] = {
        "AI_AGENT",
        "CLAUDECODE",
        "CLAUDE_CODE_",
        "CODEX_",
        "OPENCODE",
        "OPENCLAW_",
        "OPENHANDS_",
        "DSH_",
        "ANTHROPIC_",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "LITELLM_",
        "MCP_",
    };
    for (index = 0; index < sizeof(prefixes) / sizeof(prefixes[0]); index++) {
        size_t prefix = strlen(prefixes[index]);
        if (length >= prefix && strncmp(entry, prefixes[index], prefix) == 0)
            return 1;
    }
    return (length >= 8 && strncmp(entry + length - 8, "_API_KEY", 8) == 0) ||
           (length >= 11 &&
            strncmp(entry + length - 11, "_AUTH_TOKEN", 11) == 0) ||
           (length >= 13 &&
            strncmp(entry + length - 13, "_ACCESS_TOKEN", 13) == 0) ||
           (length >= 9 && strncmp(entry + length - 9, "_PASSWORD", 9) == 0) ||
           (length >= 7 && strncmp(entry + length - 7, "_SECRET", 7) == 0);
}

static char **private_environment(void)
{
    size_t count = 0;
    size_t index;
    char **copy;

    while (environ[count])
        count++;
    copy = calloc(count + 1, sizeof(*copy));
    if (!copy)
        return NULL;
    count = 0;
    for (index = 0; environ[index]; index++) {
        if (!private_environment_name(environ[index]))
            copy[count++] = environ[index];
    }
    return copy;
}

#ifndef LW_TEST_MODE
static int in_trusted_controller(void)
{
    char line[256];
    FILE *stream = fopen("/proc/self/cgroup", "r");

    if (!stream)
        return 0;
    while (fgets(line, sizeof(line), stream)) {
        line[strcspn(line, "\r\n")] = '\0';
        if (strcmp(line, LW_TRUSTED_CGROUP) == 0) {
            fclose(stream);
            return 1;
        }
    }
    fclose(stream);
    return 0;
}

static int enter_work_cli(void)
{
    char pid[32];
    int length;
    int fd;
    ssize_t written;

    length = snprintf(pid, sizeof(pid), "%ld\n", (long)getpid());
    if (length <= 0 || (size_t)length >= sizeof(pid))
        return -1;
    fd = open(LW_WORK_CLI, O_WRONLY | O_CLOEXEC);
    if (fd < 0)
        return -1;
    written = write(fd, pid, (size_t)length);
    if (written != (ssize_t)length) {
        int saved = errno;
        close(fd);
        errno = saved;
        return -1;
    }
    return close(fd);
}
#endif

static void fail(const char *message)
{
    fprintf(stderr, "sh: %s: %s\n", message, strerror(errno));
}

int main(int argc, char **argv)
{
    const char *name;
    const char *real;
    char **environment;
    int shell_fd;
    uid_t real_uid = getuid();
#ifndef LW_TEST_MODE
    gid_t real_gid = getgid();
#endif

    (void)argc;
    name = base_name(argv[0]);
    if (strcmp(name, "bash") == 0)
        real = LW_REAL_BASH;
    else if (strcmp(name, "dash") == 0 || strcmp(name, "sh") == 0)
        real = LW_REAL_DASH;
    else {
        errno = EINVAL;
        fail("unexpected program name");
        return 126;
    }

    environment = private_environment();
    if (!environment) {
        errno = ENOMEM;
        fail("cannot prepare the command environment");
        return 126;
    }
    /* Open before dropping privileges. fexecve then keeps the real shell
     * unreachable by direct path while allowing this setuid entrypoint to
     * launch it after entering work_cli and dropping to the user identity. */
    shell_fd = open(real, O_RDONLY | O_CLOEXEC);
    if (shell_fd < 0) {
        fail("cannot open the command interpreter");
        return 126;
    }

    if (real_uid == LW_TARGET_UID) {
#ifndef LW_TEST_MODE
        if (geteuid() != 0) {
            errno = EPERM;
            fail("the sandbox launcher is not setuid root");
            return 126;
        }
        if (!in_trusted_controller() && enter_work_cli() != 0) {
            fail("cannot enter the command cgroup");
            return 126;
        }
        if (setgroups(0, NULL) != 0) {
            fail("cannot clear supplementary groups");
            return 126;
        }
        if (setgid(real_gid) != 0) {
            fail("cannot retain the primary group");
            return 126;
        }
        if (setuid(real_uid) != 0) {
            fail("cannot drop the launcher identity");
            return 126;
        }
#endif
    }

    fexecve(shell_fd, argv, environment);
    fail("cannot start the shell");
    return 126;
}
