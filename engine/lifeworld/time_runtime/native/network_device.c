/* Isolated UML vhost-user networking probe. Not a production network boundary.
 * Reuses USFSTL's in-band IRQ handshake and libslirp's TCP/IP implementation.
 * Kernel wait-source reporting, not socket lifetimes, gates real I/O.
 * Native device readiness is queued before a granted IRQ may be published.
 */
#define _GNU_SOURCE 1
#include <assert.h>
#include <errno.h>
#include <endian.h>
#include <linux/virtio_net.h>
#include <limits.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <usfstl/vhost.h>
#include <usfstl/loop.h>
#include <usfstl/schedctrl.h>
#include <slirp/libslirp.h>
#include "device_io.h"

static USFSTL_SCHEDULER(scheduler);
static struct usfstl_sched_ctrl controller;
static struct usfstl_vhost_user_dev *device;
static Slirp *slirp;
static int poll_fd;
static struct poll_slot { int fd; int revents; } *polls;
static unsigned poll_count, poll_capacity;
static struct poll_slot *previous_polls;
static unsigned previous_count, previous_capacity;
static struct fd_slot { uint64_t seen; uint32_t events; unsigned index; bool registered; } *fd_slots;
static unsigned fd_capacity;
static uint64_t poll_generation;
static struct usfstl_job tcp_timer;
static struct usfstl_job receive_job;
static struct usfstl_loop_entry poll_entry;

void usfstl_abort(const char *file, unsigned line, const char *condition,
                 const char *format, ...)
{
    va_list args;
    fprintf(stderr, "%s:%u: %s: ", file, line, condition);
    va_start(args, format);
    vfprintf(stderr, format, args);
    va_end(args);
    abort();
}

static void update_poll(void);
static int64_t clock_ns(void *opaque) { return usfstl_sched_current_time(&scheduler); }
static int poll_events(int index, void *opaque) { return polls[index].revents; }

static void handle_poll(struct usfstl_loop_entry *entry)
{
    usfstl_sched_ctrl_sync_from(&controller);
    /* Readiness only queues device execution. Transmit/timer jobs may rebuild
     * libslirp's poll indexes before this job is granted, so no index-based
     * revents snapshot may survive this handoff. */
    usfstl_loop_unregister(&poll_entry);
    receive_job.start = clock_ns(NULL);
    usfstl_sched_add_job(&scheduler, &receive_job);
}

static void receive_ready(struct usfstl_job *job)
{
    struct epoll_event events[256];
    int count = epoll_wait(poll_fd, events, 256, 0);
    if (count < 0) { perror("epoll_wait"); exit(2); }
    for (unsigned i = 0; i < poll_count; i++) polls[i].revents = 0;
    for (int j = 0; j < count; j++) {
        int fd = events[j].data.fd;
        if (fd < 0 || (unsigned)fd >= fd_capacity) continue;
        struct fd_slot *slot = &fd_slots[fd];
        if (!slot->registered || slot->seen != poll_generation) continue;
        unsigned i = slot->index;
        assert(i < poll_count && polls[i].fd == fd);
        uint32_t e = events[j].events;
        if (e & EPOLLIN) polls[i].revents |= SLIRP_POLL_IN;
        if (e & EPOLLOUT) polls[i].revents |= SLIRP_POLL_OUT;
        if (e & EPOLLPRI) polls[i].revents |= SLIRP_POLL_PRI;
        if (e & EPOLLERR) polls[i].revents |= SLIRP_POLL_ERR;
        if (e & EPOLLHUP) polls[i].revents |= SLIRP_POLL_HUP;
    }
    /* These events refer to the current poll map, in this granted execution
     * turn. Only now may slirp consume host data and publish guest IRQs. */
    slirp_pollfds_poll(slirp, false, poll_events, NULL);
    update_poll();
    usfstl_loop_register(&poll_entry);
}

static void tcp_tick(struct usfstl_job *job)
{
    for (unsigned i = 0; i < poll_count; i++) polls[i].revents = 0;
    slirp_pollfds_poll(slirp, false, poll_events, NULL);
    update_poll();
}

static int add_poll(int fd, int events, void *opaque)
{
    assert(fd >= 0);
    if ((unsigned)fd >= fd_capacity) {
        unsigned capacity = fd_capacity ? fd_capacity : 64;
        while (capacity <= (unsigned)fd) { assert(capacity <= UINT_MAX / 2); capacity *= 2; }
        void *allocation = realloc(fd_slots, capacity * sizeof(*fd_slots));
        if (!allocation) { perror("slirp fd map"); exit(2); }
        fd_slots = allocation;
        memset(fd_slots + fd_capacity, 0, (capacity - fd_capacity) * sizeof(*fd_slots));
        fd_capacity = capacity;
    }
    if (poll_count == poll_capacity) {
        unsigned capacity = poll_capacity ? poll_capacity * 2 : 64;
        assert(capacity > poll_capacity);
        void *allocation = realloc(polls, capacity * sizeof(*polls));
        if (!allocation) { perror("slirp poll slots"); exit(2); }
        polls = allocation;
        poll_capacity = capacity;
    }
    struct epoll_event event = {.data.fd = fd};
    if (events & SLIRP_POLL_IN) event.events |= EPOLLIN;
    if (events & SLIRP_POLL_OUT) event.events |= EPOLLOUT;
    if (events & SLIRP_POLL_PRI) event.events |= EPOLLPRI;
    struct fd_slot *slot = &fd_slots[fd];
    assert(slot->seen != poll_generation);
    if (!slot->registered || slot->events != event.events) {
        int operation = slot->registered ? EPOLL_CTL_MOD : EPOLL_CTL_ADD;
        if (epoll_ctl(poll_fd, operation, fd, &event)) { perror("epoll update"); exit(2); }
        slot->registered = true;
        slot->events = event.events;
    }
    slot->seen = poll_generation;
    slot->index = poll_count;
    polls[poll_count].fd = fd;
    polls[poll_count].revents = 0;
    return poll_count++;
}

static void begin_poll_update(void)
{
    struct poll_slot *reuse = previous_polls;
    unsigned capacity = previous_capacity;
    previous_polls = polls; previous_capacity = poll_capacity; previous_count = poll_count;
    polls = reuse; poll_capacity = capacity;
    poll_count = 0;
    assert(++poll_generation != 0);
}

static void unregister_poll(int fd)
{
    if (fd < 0 || (unsigned)fd >= fd_capacity || !fd_slots[fd].registered) return;
    if (epoll_ctl(poll_fd, EPOLL_CTL_DEL, fd, NULL) && errno != ENOENT && errno != EBADF) {
        perror("epoll remove"); exit(2);
    }
    fd_slots[fd].registered = false;
    fd_slots[fd].seen = 0;
}

static void end_poll_update(void)
{
    for (unsigned i = 0; i < previous_count; i++) {
        int fd = previous_polls[i].fd;
        if (fd_slots[fd].seen != poll_generation) unregister_poll(fd);
    }
}

static void update_poll(void)
{
    /* libslirp rebuilds its indexes on every packet, but almost all descriptors
     * and interests stay unchanged. Preserve kernel registrations; only update
     * actual additions, interest changes and removals. */
    begin_poll_update();
    uint32_t timeout = UINT32_MAX;
    slirp_pollfds_fill(slirp, &timeout, add_poll, NULL);
    end_poll_update();
    usfstl_sched_del_job(&tcp_timer);
    if (timeout != UINT32_MAX) {
        tcp_timer.start = clock_ns(NULL) + (uint64_t)timeout * 1000000;
        usfstl_sched_add_job(&scheduler, &tcp_timer);
    }
}

struct timer { struct usfstl_job job; SlirpTimerCb callback; void *data; };
static void timer_run(struct usfstl_job *job)
{
    struct timer *timer = container_of(job, struct timer, job);
    timer->callback(timer->data);
    update_poll();
}
static void *timer_new(SlirpTimerCb cb, void *data, void *opaque)
{
    struct timer *timer = calloc(1, sizeof(*timer));
    assert(timer);
    timer->callback = cb; timer->data = data;
    timer->job.callback = timer_run; timer->job.name = "slirp timer";
    return timer;
}
static void timer_free(void *value, void *opaque)
{
    struct timer *timer = value;
    usfstl_sched_del_job(&timer->job); free(timer);
}
static void timer_mod(void *value, int64_t expire_ms, void *opaque)
{
    struct timer *timer = value;
    usfstl_sched_del_job(&timer->job);
    uint64_t deadline = (uint64_t)expire_ms * 1000000;
    timer->job.start = deadline > (uint64_t)clock_ns(NULL) ? deadline : (uint64_t)clock_ns(NULL);
    usfstl_sched_add_job(&scheduler, &timer->job);
}

static ssize_t send_packet(const void *bytes, size_t length, void *opaque)
{
    if (!device) return length;
    uint8_t *virtio = calloc(1, length + 10);
    assert(virtio);
    memcpy(virtio + 10, bytes, length);
    usfstl_vhost_user_dev_notify(device, 0, virtio, length + 10);
    free(virtio);
    return length;
}
static void guest_error(const char *message, void *opaque) { fprintf(stderr, "slirp: %s\n", message); }
static void poll_fd_registered(int fd, void *opaque)
{
    /* libslirp's udp_attach also calls this after socket() fails. Preserve its
     * errno so libslirp can discard that datagram without killing the device. */
    if (fd < 0) return;
    /* Readiness is advisory; a stale UDP notification must return EAGAIN,
     * never block the sole device thread and strand its RUN ownership. */
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0) {
        perror("slirp nonblocking socket");
        exit(2);
    }
}
static void poll_fd_unregistered(int fd, void *opaque)
{
    /* Remove before close/reuse: the same fd number can identify a different
     * socket in the next fill, even when its requested events are identical. */
    unregister_poll(fd);
}
static void notify(void *opaque) {}
static const SlirpCb callbacks = {
    .send_packet = send_packet, .guest_error = guest_error, .clock_get_ns = clock_ns,
    .timer_new = timer_new, .timer_free = timer_free, .timer_mod = timer_mod,
    .register_poll_fd = poll_fd_registered, .unregister_poll_fd = poll_fd_unregistered, .notify = notify,
};
static void connected(struct usfstl_vhost_user_dev *dev) { assert(!device); device = dev; }
static void disconnected(struct usfstl_vhost_user_dev *dev) { native_io_exit(0); }
static void transmit(struct usfstl_vhost_user_dev *dev, struct usfstl_vhost_user_buf *buf, unsigned queue)
{
    size_t length = iov_len(buf->out_sg, buf->n_out_sg);
    assert(length >= 10);
    uint8_t *packet = malloc(length); assert(packet);
    iov_read(packet, length, buf->out_sg, buf->n_out_sg);
    slirp_input(slirp, packet + 10, length - 10);
    free(packet);
    update_poll();
}
static const struct usfstl_vhost_user_ops operations = {
    .connected = connected, .disconnected = disconnected, .handle = transmit,
};
static void idle(struct usfstl_job *job) { abort(); }

int main(int argc, char **argv)
{
    if (argc != 4) { fprintf(stderr, "usage: network_device calendar.sock vhost.sock control.sock\n"); return 2; }
    poll_fd = epoll_create1(EPOLL_CLOEXEC); assert(poll_fd >= 0);
    usfstl_sched_ctrl_start(&controller, argv[1], 1, 2, &scheduler);
    native_io_init(&controller, argv[3], 2);
    poll_entry.fd = poll_fd; poll_entry.handler = handle_poll;
    receive_job.callback = receive_ready; receive_job.name = "host packet readiness";
    usfstl_loop_register(&poll_entry);
    tcp_timer.callback = tcp_tick; tcp_timer.name = "slirp TCP timer";
    /* Guest-to-slirp is a local virtual link. Larger frames amortize the
     * granted device/IRQ handoff without bypassing it. Slirp terminates TCP;
     * the host-facing connection retains its independently negotiated MSS. */
    SlirpConfig config = {.version = 3, .in_enabled = true,
                         .if_mtu = 9000, .if_mru = 9000};
    inet_pton(AF_INET, "192.168.1.0", &config.vnetwork);
    inet_pton(AF_INET, "255.255.255.0", &config.vnetmask);
    inet_pton(AF_INET, "192.168.1.1", &config.vhost);
    inet_pton(AF_INET, "192.168.1.42", &config.vdhcp_start);
    inet_pton(AF_INET, "192.168.1.2", &config.vnameserver);
    slirp = slirp_new(&config, &callbacks, NULL); assert(slirp);
    /* The driver sizes receive buffers when it negotiates features, before
     * ip-link configuration. Advertise the actual MTU so inbound TLS records
     * cannot be truncated into the default 1514-byte receive buffer. */
    struct virtio_net_config net_config = {.mtu = htole16(9000)};
    struct usfstl_vhost_user_server server = {
        .socket = argv[2], .ops = &operations, .max_queues = 2, .input_queues = 1 << 1,
        .scheduler = &scheduler, .ctrl = &controller,
        .features = 1ULL << VIRTIO_NET_F_MTU,
        .config = &net_config, .config_len = sizeof(net_config),
        .protocol_features = (1ULL << VHOST_USER_PROTOCOL_F_INBAND_NOTIFICATIONS) |
                             (1ULL << VHOST_USER_PROTOCOL_F_CONFIG),
    };
    usfstl_vhost_user_server_start(&server);
    struct usfstl_job sentinel = {.name = "idle device", .start = UINT64_MAX / 2, .callback = idle};
    usfstl_sched_add_job(&scheduler, &sentinel);
    while (1) usfstl_sched_next(&scheduler);
}
