/* Real guest socket/FIFO establishment waits and fail-closed counterexamples. */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <net/if.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/reboot.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static void fail(const char *operation)
{
	perror(operation);
	puts("OBJECT_OPEN_EXIT=1");
	fflush(stdout);
	reboot(RB_POWER_OFF);
	_exit(1);
}

static uint64_t now_ns(clockid_t clock)
{
	struct timespec now;
	if (clock_gettime(clock, &now)) fail("clock_gettime");
	return (uint64_t)now.tv_sec * 1000000000ULL + now.tv_nsec;
}

static void delay(int cpu)
{
	if (cpu) {
		uint64_t start = now_ns(CLOCK_PROCESS_CPUTIME_ID);
		while (now_ns(CLOCK_PROCESS_CPUTIME_ID) - start < 250000000ULL) {}
	} else {
		struct timespec wait = {.tv_sec = 600};
		while (nanosleep(&wait, &wait))
			if (errno != EINTR) fail("nanosleep");
	}
}

static void wait_ok(pid_t child)
{
	int status;
	if (waitpid(child, &status, 0) != child || !WIFEXITED(status) || WEXITSTATUS(status))
		fail("waitpid");
}

static void caught(int signal_number) { (void)signal_number; }

static int listener(struct sockaddr_un *address)
{
	int fd = socket(AF_UNIX, SOCK_STREAM, 0);
	if (fd < 0 || bind(fd, (struct sockaddr *)address, sizeof(*address)) || listen(fd, 1))
		fail("listen");
	return fd;
}

static void configure_loopback(void)
{
	int fd = socket(AF_INET, SOCK_DGRAM, 0);
	struct ifreq request = {.ifr_name = "lo"};
	struct sockaddr_in *address = (struct sockaddr_in *)&request.ifr_addr;
	address->sin_family = AF_INET;
	address->sin_addr.s_addr = htonl(INADDR_LOOPBACK);
	if (fd < 0 || ioctl(fd, SIOCSIFADDR, &request)) fail("loopback address");
	address->sin_addr.s_addr = htonl(0xff000000U);
	if (ioctl(fd, SIOCSIFNETMASK, &request) || ioctl(fd, SIOCGIFFLAGS, &request))
		fail("loopback configuration");
	request.ifr_flags |= IFF_UP;
	if (ioctl(fd, SIOCSIFFLAGS, &request)) fail("loopback up");
	close(fd);
}

static void unknown_lock(int prior_accept_error)
{
	int ready[2];
	if (pipe(ready)) fail("pipe");
	pid_t child = fork();
	if (child < 0) fail("fork");
	if (!child) {
		close(ready[0]);
		int fd = open("/dev/lock", O_CREAT | O_RDWR, 0600);
		if (fd < 0 || flock(fd, LOCK_EX) || write(ready[1], "R", 1) != 1) _exit(2);
		struct timespec wait = {.tv_nsec = 250000000};
		if (nanosleep(&wait, NULL) || flock(fd, LOCK_UN)) _exit(3);
		close(fd);
		_exit(0);
	}
	close(ready[1]);
	char byte;
	if (read(ready[0], &byte, 1) != 1) fail("ready");
	close(ready[0]);
	if (prior_accept_error) {
		struct sockaddr_un address = {.sun_family = AF_UNIX, .sun_path = "/dev/empty.sock"};
		int fd = listener(&address);
		if (fcntl(fd, F_SETFL, O_NONBLOCK) || accept(fd, NULL, NULL) != -1 || errno != EAGAIN)
			fail("nonblocking accept");
		close(fd);
	}
	int fd = open("/dev/lock", O_RDWR);
	if (fd < 0 || flock(fd, LOCK_EX)) fail("flock");
	close(fd);
	wait_ok(child);
}

int main(void)
{
	const char *mode = getenv("PROBE_CASE");
	setbuf(stdout, NULL);
	if (!mode) fail("PROBE_CASE missing");
	int cpu = strstr(mode, "cpu") != NULL;
	int interrupted = strstr(mode, "interrupt") != NULL;
	struct sigaction action = {.sa_handler = caught};
	sigemptyset(&action.sa_mask);
	if (sigaction(SIGUSR1, &action, NULL)) fail("sigaction");
	printf("PROBE {\"case\":\"%s\",\"phase\":\"start\"}\n", mode);
	uint64_t start = now_ns(CLOCK_MONOTONIC);
	if (strstr(mode, "unknown")) {
		unknown_lock(strcmp(mode, "accept_error_unknown") == 0);
	} else if (strncmp(mode, "tcp_accept", 10) == 0) {
		configure_loopback();
		struct sockaddr_in address = {.sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
		socklen_t size = sizeof(address);
		int fd = socket(AF_INET, SOCK_STREAM, 0);
		if (fd < 0 || bind(fd, (struct sockaddr *)&address, size) || listen(fd, 1)
		    || getsockname(fd, (struct sockaddr *)&address, &size)) fail("TCP listen");
		pid_t child = fork();
		if (child < 0) fail("fork");
		if (!child) {
			close(fd);
			delay(cpu);
			int peer = socket(AF_INET, SOCK_STREAM, 0);
			if (peer < 0 || connect(peer, (struct sockaddr *)&address, size)
			    || write(peer, "R", 1) != 1) _exit(2);
			close(peer);
			_exit(0);
		}
		int peer = accept4(fd, NULL, NULL, SOCK_CLOEXEC);
		char byte;
		if (peer < 0 || read(peer, &byte, 1) != 1 || byte != 'R') fail("TCP accept4/read");
		close(peer);
		close(fd);
		wait_ok(child);
	} else if (strncmp(mode, "accept", 6) == 0) {
		struct sockaddr_un address = {.sun_family = AF_UNIX, .sun_path = "/dev/listener.sock"};
		int fd = listener(&address);
		pid_t child = fork();
		if (child < 0) fail("fork");
		if (!child) {
			close(fd);
			delay(cpu);
			if (interrupted) {
				if (kill(getppid(), SIGUSR1)) _exit(2);
			} else {
				int peer = socket(AF_UNIX, SOCK_STREAM, 0);
				if (peer < 0 || connect(peer, (struct sockaddr *)&address, sizeof(address))) _exit(2);
				if (write(peer, "R", 1) != 1) _exit(3);
				close(peer);
			}
			_exit(0);
		}
		int peer = accept(fd, NULL, NULL);
		if (interrupted) {
			if (peer != -1 || errno != EINTR) fail("accept EINTR");
		} else {
			char byte;
			if (peer < 0 || read(peer, &byte, 1) != 1 || byte != 'R') fail("accept/read");
			close(peer);
		}
		close(fd);
		wait_ok(child);
	} else if (strncmp(mode, "fifo", 4) == 0) {
		int writing = strcmp(mode, "fifo_write") == 0;
		if (mkfifo("/dev/fifo", 0600)) fail("mkfifo");
		pid_t child = fork();
		if (child < 0) fail("fork");
		if (!child) {
			delay(cpu);
			if (interrupted) {
				if (kill(getppid(), SIGUSR1)) _exit(2);
			} else {
				int fd = open("/dev/fifo", writing ? O_RDONLY : O_WRONLY);
				char byte = 'R';
				if (fd < 0 || (writing ? read(fd, &byte, 1) : write(fd, &byte, 1)) != 1) _exit(3);
				close(fd);
			}
			_exit(0);
		}
		int fd = open("/dev/fifo", writing ? O_WRONLY : O_RDONLY);
		if (interrupted) {
			if (fd != -1 || errno != EINTR) fail("fifo EINTR");
		} else {
			char byte = 'R';
			if (fd < 0 || (writing ? write(fd, &byte, 1) : read(fd, &byte, 1)) != 1) fail("fifo I/O");
			close(fd);
		}
		wait_ok(child);
	} else {
		fail("unknown case");
	}
	printf("PROBE {\"case\":\"%s\",\"phase\":\"end\",\"elapsed_ns\":%llu,\"passed\":true}\n",
	       mode, (unsigned long long)(now_ns(CLOCK_MONOTONIC) - start));
	puts("OBJECT_OPEN_EXIT=0");
	if (reboot(RB_POWER_OFF)) fail("poweroff");
	return 0;
}
