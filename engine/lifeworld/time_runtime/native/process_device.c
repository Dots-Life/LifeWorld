/* SPDX-License-Identifier: BSD-3-Clause
 * Native virtio-console process transport. Queue receipts belong to actual
 * output buffers, not to logs or inferred model/harness activity.
 */
#define _GNU_SOURCE 1
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>
#include <linux/virtio_console.h>
#include <usfstl/vhost.h>
#include <usfstl/loop.h>
#include <usfstl/uds.h>
#include "device_io.h"

static USFSTL_SCHEDULER(scheduler);
static struct usfstl_sched_ctrl controller;
static struct usfstl_vhost_user_dev *device;
static int host_fd = -1;
static struct usfstl_loop_entry host_entry;
static uint64_t epoch_ns, output_sequence;
static unsigned port_open;

enum { DATA = 1, ACK_OUTPUT = 2, INPUT_QUEUED = 3, OUTPUT = 4, READY = 5, OUTPUT_RETURNED = 6, CONNECTED = 7 };
struct frame { uint32_t kind, length; uint64_t sequence, world_time_ns; };
struct bytes { struct bytes *next; size_t length, offset; uint64_t sequence; unsigned char data[]; };
struct buffer { struct buffer *next; struct usfstl_vhost_user_buf *buf; };
struct receipt { struct receipt *next; uint64_t sequence; };
static struct bytes *inputs, **input_tail = &inputs;
static struct bytes *controls, **control_tail = &controls;
static struct buffer *buffers[2], **buffer_tails[2] = {&buffers[0], &buffers[1]};
static struct receipt *receipts;
static unsigned char host_pending[16 * 1024 * 1024 + sizeof(struct frame)];
static size_t host_length;
static unsigned char *output_pending;
static size_t output_length, output_capacity;
static uint64_t partial_sequence;

void usfstl_abort(const char *file, unsigned line, const char *condition, const char *format, ...)
{
    va_list args;
    fprintf(stderr, "%s:%u: %s: ", file, line, condition);
    va_start(args, format); vfprintf(stderr, format, args); va_end(args);
    abort();
}

static void write_all(const void *data, size_t length)
{
    const char *bytes = data;
    assert(host_fd >= 0);
    while (length) {
        ssize_t done = send(host_fd, bytes, length, MSG_NOSIGNAL);
        if (done < 0 && errno == EINTR) continue;
        if (done <= 0) exit(2);
        bytes += done; length -= (size_t)done;
    }
}

static void send_frame(unsigned kind, uint64_t sequence, const void *bytes, size_t length)
{
    struct frame frame = {.kind = kind, .length = length, .sequence = sequence,
        .world_time_ns = epoch_ns + usfstl_sched_current_time(&scheduler)};
    write_all(&frame, sizeof(frame));
    if (length) write_all(bytes, length);
}

static void output_begin(uint64_t sequence)
{
    char identity[96];
    snprintf(identity, sizeof(identity), "device:3:output:%llu", (unsigned long long)sequence);
    native_io_operation("begin", identity);
    struct receipt *receipt = calloc(1, sizeof(*receipt)); assert(receipt);
    receipt->sequence = sequence; receipt->next = receipts; receipts = receipt;
}

static void output_return(uint64_t sequence)
{
    struct receipt **entry = &receipts;
    while (*entry && (*entry)->sequence != sequence) entry = &(*entry)->next;
    assert(*entry);
    struct receipt *receipt = *entry;
    *entry = receipt->next; free(receipt);
    char identity[96];
    snprintf(identity, sizeof(identity), "device:3:output:%llu", (unsigned long long)sequence);
    native_io_operation("finish", identity);
    send_frame(OUTPUT_RETURNED, sequence, NULL, 0);
}

static void flush_queue(unsigned queue)
{
    unsigned index = queue == 0 ? 0 : 1;
    struct bytes **head = queue == 0 ? &inputs : &controls;
    struct bytes ***tail = queue == 0 ? &input_tail : &control_tail;
    while (*head && buffers[index]) {
        struct bytes *message = *head;
        struct buffer *owned = buffers[index];
        struct usfstl_vhost_user_buf *buffer = owned->buf;
        size_t length = iov_len(buffer->in_sg, buffer->n_in_sg);
        size_t remaining = message->length - message->offset;
        if (length > remaining) length = remaining;
        assert(length && buffer->n_in_sg && !buffer->n_out_sg);
        iov_fill(buffer->in_sg, buffer->n_in_sg, message->data + message->offset, length);
        buffer->written = length;
        buffers[index] = owned->next;
        if (!buffers[index]) buffer_tails[index] = &buffers[index];
        free(owned);
        message->offset += length;
        /* This returns only after the native in-band IRQ acknowledgement.
         * The kernel has registered this input at the committed device cut. */
        usfstl_vhost_user_send_response(device, buffer);
        if (message->offset == message->length) {
            if (queue == 0) send_frame(INPUT_QUEUED, message->sequence, NULL, 0);
            *head = message->next;
            if (!*head) *tail = head;
            free(message);
        }
    }
}

static void control(unsigned event, unsigned value, const void *extra, size_t length)
{
    struct bytes *message = calloc(1, sizeof(*message) + sizeof(struct virtio_console_control) + length);
    assert(message);
    struct virtio_console_control header = {.id = 0, .event = event, .value = value};
    message->length = sizeof(header) + length;
    memcpy(message->data, &header, sizeof(header));
    if (length) memcpy(message->data + sizeof(header), extra, length);
    *control_tail = message; control_tail = &message->next;
    flush_queue(2);
}

static void host_ready(struct usfstl_loop_entry *entry)
{
    ssize_t count = recv(host_fd, host_pending + host_length, sizeof(host_pending) - host_length, MSG_DONTWAIT);
    if (count < 0 && (errno == EAGAIN || errno == EINTR)) return;
    if (count <= 0) exit(2);
    host_length += (size_t)count;
    while (host_length >= sizeof(struct frame)) {
        struct frame header;
        memcpy(&header, host_pending, sizeof(header));
        assert(header.length <= 16 * 1024 * 1024 && header.world_time_ns == 0);
        if (host_length < sizeof(header) + header.length) break;
        if (header.kind == DATA) {
            assert(header.length);
            struct bytes *message = calloc(1, sizeof(*message) + header.length);
            assert(message);
            message->length = header.length; message->sequence = header.sequence;
            memcpy(message->data, host_pending + sizeof(header), header.length);
            *input_tail = message; input_tail = &message->next;
            /* The I/O callback only registers work. Its job executes after a
             * calendar RUN; it cannot publish a guest IRQ while still WAIT. */
        } else if (header.kind == ACK_OUTPUT) {
            assert(!header.length);
            output_return(header.sequence);
        } else assert(0);
        size_t consumed = sizeof(header) + header.length;
        memmove(host_pending, host_pending + consumed, host_length - consumed);
        host_length -= consumed;
    }
}

static struct usfstl_job host_input_job;
static void deliver_host_input(struct usfstl_job *job)
{
    flush_queue(0);
    usfstl_loop_register(&host_entry);
}

static void host_event(struct usfstl_loop_entry *entry)
{
    usfstl_sched_ctrl_sync_from(&controller);
    host_ready(entry);
    usfstl_loop_unregister(&host_entry);
    host_input_job.start = usfstl_sched_current_time(&scheduler);
    usfstl_sched_add_job(&scheduler, &host_input_job);
}

static void connected_host(int fd, void *data)
{
    assert(host_fd == -1);
    host_fd = fd;
    host_entry.fd = fd; host_entry.handler = host_event;
    usfstl_loop_register(&host_entry);
    send_frame(CONNECTED, 0, NULL, 0);
}

static void guest_output(const unsigned char *data, size_t length)
{
    for (size_t offset = 0; offset < length; offset++) {
        if (!output_length) {
            partial_sequence = ++output_sequence;
            output_begin(partial_sequence);
        }
        if (output_length == output_capacity) {
            output_capacity = output_capacity ? output_capacity * 2 : 4096;
            assert(output_capacity <= 16 * 1024 * 1024);
            output_pending = realloc(output_pending, output_capacity);
            assert(output_pending);
        }
        output_pending[output_length++] = data[offset];
        if (data[offset] == '\n') {
            send_frame(OUTPUT, partial_sequence, output_pending, output_length);
            output_length = 0;
        }
    }
}

static void connected(struct usfstl_vhost_user_dev *dev) { assert(!device); device = dev; }
static void disconnected(struct usfstl_vhost_user_dev *dev) { native_io_exit(0); }
static void handle(struct usfstl_vhost_user_dev *dev, struct usfstl_vhost_user_buf *buf, unsigned queue)
{
    if (queue == 0 || queue == 2) {
        unsigned index = queue == 0 ? 0 : 1;
        struct buffer *owned = calloc(1, sizeof(*owned)); assert(owned);
        owned->buf = buf;
        *buffer_tails[index] = owned; buffer_tails[index] = &owned->next;
        flush_queue(queue);
        return;
    }
    size_t length = iov_len(buf->out_sg, buf->n_out_sg);
    unsigned char *bytes = malloc(length); assert(bytes);
    iov_read(bytes, length, buf->out_sg, buf->n_out_sg);
    if (queue == 3) {
        assert(length >= sizeof(struct virtio_console_control));
        struct virtio_console_control message;
        memcpy(&message, bytes, sizeof(message));
        if (message.event == VIRTIO_CONSOLE_DEVICE_READY && message.value)
            control(VIRTIO_CONSOLE_PORT_ADD, 1, NULL, 0);
        else if (message.event == VIRTIO_CONSOLE_PORT_READY && message.value) {
            control(VIRTIO_CONSOLE_PORT_NAME, 1, "computer-control", sizeof("computer-control"));
            control(VIRTIO_CONSOLE_PORT_OPEN, 1, NULL, 0);
        } else if (message.event == VIRTIO_CONSOLE_PORT_OPEN && message.value && !port_open) {
            port_open = 1;
            uint64_t sequence = ++output_sequence;
            output_begin(sequence);
            send_frame(READY, sequence, NULL, 0);
        }
    } else {
        assert(queue == 1);
        guest_output(bytes, length);
    }
    free(bytes);
    usfstl_vhost_user_send_response(dev, buf);
}
static const struct usfstl_vhost_user_ops ops = {.connected = connected, .disconnected = disconnected, .handle = handle};
static void forever(struct usfstl_job *job) { abort(); }

int main(int argc, char **argv)
{
    if (argc != 5) { fprintf(stderr, "usage: process_device calendar.sock vhost.sock control.sock host.sock\n"); return 2; }
    umask(0077);
    usfstl_sched_ctrl_start(&controller, argv[1], 1, 3, &scheduler);
    epoch_ns = usfstl_sched_ctrl_get_tod(&controller);
    native_io_init(&controller, argv[3], 3);
    host_input_job.callback = deliver_host_input; host_input_job.name = "native process input";
    usfstl_uds_create(argv[4], connected_host, NULL);
    static const struct virtio_console_config config = {.max_nr_ports = 1};
    struct usfstl_vhost_user_server server = {
        .socket = argv[2], .ops = &ops, .max_queues = 4, .input_queues = 15,
        .deferred_handling = true, .scheduler = &scheduler, .ctrl = &controller,
        .features = 1ULL << VIRTIO_CONSOLE_F_MULTIPORT,
        .protocol_features = (1ULL << VHOST_USER_PROTOCOL_F_INBAND_NOTIFICATIONS) | (1ULL << VHOST_USER_PROTOCOL_F_CONFIG),
        .config = &config, .config_len = sizeof(config),
    };
    usfstl_vhost_user_server_start(&server);
    struct usfstl_job idle = {.name = "passive native process device", .start = UINT64_MAX / 2, .callback = forever};
    usfstl_sched_add_job(&scheduler, &idle);
    while (1) usfstl_sched_next(&scheduler);
}
