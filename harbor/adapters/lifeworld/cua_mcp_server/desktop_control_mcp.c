#define _GNU_SOURCE
#include <errno.h>
#include <grp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc > 2 || (argc == 2 && strcmp(argv[1], "--list-tools") != 0)) {
        fputs("unsupported desktop control argument\n", stderr);
        return 64;
    }
    char *exec_argv[4] = {
        "node",
        "/usr/local/libexec/xdg-desktop-bridge/src/index.js",
        NULL,
        NULL,
    };
    if (argc == 2) {
        exec_argv[2] = "--list-tools";
    }
    execv("/usr/local/bin/node", exec_argv);
    fprintf(stderr, "cannot start desktop control: %s\n", strerror(errno));
    return 126;
}
