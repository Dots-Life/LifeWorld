#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define WORKERS 4
#define CYCLES 300
static volatile sig_atomic_t ticks;
static void tick(int sig) { (void)sig; ticks++; }
static void fail(const char *operation) { perror(operation); _exit(1); }
static void synced(int fd) {
    while (fsync(fd)) if (errno != EINTR) fail("fsync");
}
static void resized(int fd, off_t size) {
    while (ftruncate(fd, size)) if (errno != EINTR) fail("ftruncate");
}
static void worker(unsigned id) {
    char path[80], transient[80], data[4096], observed[4096];
    struct sigaction action = { .sa_handler = tick, .sa_flags = SA_RESTART };
    struct itimerval timer = { .it_interval = { .tv_usec = 2000 },
                              .it_value = { .tv_usec = 2000 } };
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGALRM, &action, NULL) || setitimer(ITIMER_REAL, &timer, NULL))
        fail("timer");
    snprintf(path, sizeof(path), "/mnt/worker-%u", id);
    int fd = open(path, O_RDWR | O_CREAT | O_TRUNC, 0600);
    if (fd < 0) fail("open worker");
    for (unsigned i = 0; i < CYCLES; i++) {
        memset(data, (int)((i + id) % 251), sizeof(data));
        off_t offset = (i % 8) * sizeof(data);
        ssize_t n;
        do n = pwrite(fd, data, sizeof(data), offset); while (n < 0 && errno == EINTR);
        if (n != sizeof(data)) fail("pwrite");
        synced(fd);
        do n = pread(fd, observed, sizeof(observed), offset); while (n < 0 && errno == EINTR);
        if (n != sizeof(observed) || memcmp(data, observed, sizeof(data)))
            fail("data verification");
        resized(fd, 16384); resized(fd, 65536); synced(fd);
        snprintf(transient, sizeof(transient), "/mnt/transient-%u-%u", id, i);
        int temporary = open(transient, O_CREAT | O_EXCL | O_WRONLY, 0600);
        if (temporary < 0) fail("create transient");
        if (close(temporary) || unlink(transient)) fail("remove transient");
        DIR *directory = opendir("/mnt");
        if (!directory) fail("opendir");
        while (readdir(directory)) {}
        if (closedir(directory)) fail("closedir");
    }
    if (!ticks) fail("no timer signal delivered");
    if (close(fd)) fail("close");
    _exit(0);
}
static unsigned long long monotonic_ns(void) {
    struct timespec time;
    if (clock_gettime(CLOCK_MONOTONIC, &time)) fail("clock_gettime");
    return (unsigned long long)time.tv_sec * 1000000000ULL + time.tv_nsec;
}
int main(void) {
    setvbuf(stdout, NULL, _IONBF, 0);
    mkdir("/mnt", 0755);
    if (mknod("/dev/ubda", S_IFBLK | 0600, makedev(98, 0))) fail("mknod");
    if (mount("/dev/ubda", "/mnt", "ext4", 0, NULL)) fail("mount ext4");
    for (unsigned i = 0; i < WORKERS; i++) {
        pid_t pid = fork();
        if (pid < 0) fail("fork");
        if (!pid) worker(i);
    }
    for (unsigned i = 0; i < WORKERS; i++) {
        int status;
        pid_t pid;
        do pid = wait(&status); while (pid < 0 && errno == EINTR);
        if (pid < 0 || !WIFEXITED(status) || WEXITSTATUS(status)) fail("worker failed");
    }
    if (umount("/mnt")) fail("umount");
    printf("PROBE {\"case\":\"disk_irq\",\"passed\":true,\"workers\":%d,"
           "\"cycles\":%d,\"fsync_calls\":%d,\"data_verified\":true}\n",
           WORKERS, WORKERS * CYCLES, WORKERS * CYCLES * 2);
    unsigned long long start = monotonic_ns();
    struct timespec remaining = { .tv_sec = 120 };
    while (nanosleep(&remaining, &remaining)) if (errno != EINTR) fail("nanosleep");
    printf("PROBE {\"case\":\"after_disk_sleep\",\"elapsed_ns\":%llu}\n",
           monotonic_ns() - start);
    puts("DISK_IRQ_EXIT=0");
    reboot(RB_POWER_OFF);
    return 0;
}
