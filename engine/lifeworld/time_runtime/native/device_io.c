/* SPDX-License-Identifier: BSD-3-Clause
 * Actual reactor callback admission, never packet or connection classification.
 */
#define _GNU_SOURCE 1
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <usfstl/loop.h>
#include "device_io.h"

static struct usfstl_sched_ctrl *clock_controller;
static int control_fd = -1;
static unsigned device_identity;
static unsigned long long serial;
static char operations[64][96];
static unsigned depth;

static void die(const char *message)
{
    fprintf(stderr, "native device admission: %s\n", message);
    exit(2);
}

static void write_all(int fd, const void *buffer, size_t length)
{
    const char *data = buffer;
    while (length) {
        ssize_t count = write(fd, data, length);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) die("private control connection failed");
        data += count;
        length -= (size_t)count;
    }
}

void native_io_operation(const char *operation, const char *identity)
{
    char request[384], reply[1024];
    size_t length = 0;
    /* Reactor callbacks and output receipts own native byte transport, never
     * World observations. Product HTTP has its own full request admission.
     * Retain runnable/atomic fences here without parking transport behind the
     * World consumer that needs this callback to finish before it can enter. */
    const char *freshness =
        !strcmp(operation, "begin") || !strcmp(operation, "begin_io")
        ? ",\"fresh_world\":false" : "";
    int count = snprintf(request, sizeof(request), "{\"operation\":\"%s\",\"identity\":\"%s\"%s}\n", operation, identity, freshness);
    if (count < 0 || count >= (int)sizeof(request)) die("control identity exceeds its bound");
    write_all(control_fd, request, (size_t)count);
    while (length + 1 < sizeof(reply)) {
        struct pollfd fds[2] = {
            {.fd = control_fd, .events = POLLIN},
            {.fd = clock_controller->fd, .events = POLLIN},
        };
        int result = poll(fds, 2, -1);
        if (result < 0 && errno == EINTR) continue;
        if (result < 0) die("control admission poll failed");
        /* Admission may be parked behind a World commit. Keep only the
         * scheduler protocol alive so its post-commit fence can complete;
         * no unrelated reactor callback runs before admission is granted. */
        if (fds[1].revents) {
            struct usfstl_loop_entry *entry;
            usfstl_loop_for_each_entry(entry) {
                if (entry->fd == clock_controller->fd) {
                    entry->handler(entry);
                    break;
                }
            }
        }
        if (fds[0].revents) {
            ssize_t got = read(control_fd, reply + length, 1);
            if (got <= 0) die("native owner lost its admission channel");
            if (reply[length++] == '\n') break;
        }
    }
    reply[length] = 0;
    unsigned long long at_ns;
    int end = 0;
    if (sscanf(reply, "{\"ok\": true, \"at_ns\": %llu}%n", &at_ns, &end) != 1 ||
        !end || strcmp(reply + end, "\n"))
        die("native operation was not admitted");
}

static void enter_io(int fd)
{
    if (fd == clock_controller->fd) return;
    if (depth == 64) die("recursive device callback limit reached");
    snprintf(operations[depth], sizeof(operations[depth]), "device:%u:io:%llu", device_identity, ++serial);
    native_io_operation("begin_io", operations[depth]);
    depth++;
}

static void leave_io(int fd)
{
    if (fd == clock_controller->fd) return;
    if (!depth) die("device callback has no admission");
    depth--;
    native_io_operation("finish", operations[depth]);
}

void native_io_exit(int status)
{
    /* A normal native disconnect is also an execution return. Exiting from
     * inside a reactor callback must return its admission before closing the
     * control socket; otherwise it is indistinguishable from an owner crash. */
    while (depth) {
        depth--;
        native_io_operation("finish", operations[depth]);
    }
    exit(status);
}

void native_io_init(struct usfstl_sched_ctrl *controller, const char *path, unsigned identity)
{
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    if (strlen(path) >= sizeof(address.sun_path)) die("private control path is too long");
    memcpy(address.sun_path, path, strlen(path) + 1);
    clock_controller = controller;
    device_identity = identity;
    signal(SIGPIPE, SIG_IGN);
    control_fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (control_fd < 0 || connect(control_fd, (struct sockaddr *)&address, sizeof(address)))
        die("cannot connect to the native controller");
    g_usfstl_loop_handler_enter_fn = enter_io;
    g_usfstl_loop_handler_leave_fn = leave_io;
}
