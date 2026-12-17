/* Real guest signal waits; CPU and unknown-object waits remain conservative. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/reboot.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t deliveries;
static void caught(int number) { (void)number; deliveries++; }

static void fail(const char *operation)
{
	perror(operation);
	puts("SIGNAL_WAIT_EXIT=1");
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

static void wait_ok(pid_t child)
{
	int status;
	if (waitpid(child, &status, 0) != child || !WIFEXITED(status) || WEXITSTATUS(status))
		fail("waitpid");
}

static void unknown_lock(void)
{
	int ready[2];
	if (pipe(ready)) fail("pipe");
	pid_t child = fork();
	if (child < 0) fail("fork");
	if (!child) {
		close(ready[0]);
		int fd = open("/dev/lock", O_CREAT | O_RDWR, 0600);
		if (fd < 0 || flock(fd, LOCK_EX) || write(ready[1], "R", 1) != 1) _exit(2);
		struct timespec delay = {.tv_nsec = 250000000};
		if (nanosleep(&delay, NULL) || flock(fd, LOCK_UN)) _exit(3);
		close(fd);
		_exit(0);
	}
	close(ready[1]);
	char byte;
	if (read(ready[0], &byte, 1) != 1) fail("ready");
	close(ready[0]);
	int fd = open("/dev/lock", O_RDWR);
	if (fd < 0 || flock(fd, LOCK_EX)) fail("flock");
	close(fd);
	wait_ok(child);
}

static uint64_t start_phase(const char *mode)
{
	printf("PROBE {\"case\":\"%s\",\"phase\":\"start\"}\n", mode);
	return now_ns(CLOCK_MONOTONIC);
}

int main(void)
{
	const char *mode = getenv("PROBE_CASE");
	if (!mode) fail("PROBE_CASE");
	setbuf(stdout, NULL);
	int suspend = strncmp(mode, "sigsuspend", 10) == 0;
	int paused = strncmp(mode, "pause", 5) == 0;
	int timed = strcmp(mode, "sigtimedwait_timeout") == 0;
	int error = strstr(mode, "error") != NULL;
	int unknown = strstr(mode, "unknown") != NULL;
	int cpu = strstr(mode, "cpu") != NULL;
	int child_signal = cpu || strstr(mode, "child") != NULL;
	struct sigaction action = {.sa_handler = caught};
	sigemptyset(&action.sa_mask);
	if (sigaction(SIGALRM, &action, NULL)) fail("sigaction");
	sigset_t set, empty, after;
	sigemptyset(&set);
	sigaddset(&set, SIGALRM);
	sigemptyset(&empty);
	if (!paused && sigprocmask(SIG_BLOCK, &set, NULL)) fail("sigprocmask");
	uint64_t start = unknown ? 0 : start_phase(mode);
	pid_t child = -1;
	if (child_signal) {
		child = fork();
		if (child < 0) fail("fork");
		if (!child) {
			if (cpu) {
				uint64_t began = now_ns(CLOCK_PROCESS_CPUTIME_ID);
				while (now_ns(CLOCK_PROCESS_CPUTIME_ID) - began < 250000000ULL) {}
			} else {
				struct timespec delay = {.tv_sec = 600};
				if (nanosleep(&delay, NULL)) _exit(2);
			}
			if (kill(getppid(), SIGALRM)) _exit(3);
			_exit(0);
		}
	} else if (!timed && !error) {
		alarm(600);
	}
	if (error) {
		struct timespec invalid = {.tv_sec = -1};
		long result = suspend ? syscall(SYS_rt_sigsuspend, &empty, 0)
			: sigtimedwait(&set, NULL, &invalid);
		if (result != -1 || errno != EINVAL) fail("signal wait EINVAL");
	} else if (suspend) {
		if (sigsuspend(&empty) != -1 || errno != EINTR) fail("sigsuspend");
	} else if (paused) {
		if (pause() != -1 || errno != EINTR) fail("pause");
	} else if (timed) {
		struct timespec delay = {.tv_sec = 600};
		if (sigtimedwait(&set, NULL, &delay) != -1 || errno != EAGAIN) fail("sigtimedwait timeout");
	} else {
		siginfo_t info;
		if (sigwaitinfo(&set, &info) != SIGALRM || info.si_signo != SIGALRM) fail("sigwaitinfo");
	}
	if (sigprocmask(SIG_SETMASK, NULL, &after) || sigismember(&after, SIGALRM) != !paused)
		fail("signal mask restore");
	if (deliveries != ((!error && (suspend || paused)) ? 1 : 0)) fail("signal delivery count");
	if (child >= 0) wait_ok(child);
	if (unknown) {
		start = start_phase(mode);
		unknown_lock();
	}
	printf("PROBE {\"case\":\"%s\",\"phase\":\"end\",\"elapsed_ns\":%llu,\"passed\":true}\n",
	       mode, (unsigned long long)(now_ns(CLOCK_MONOTONIC) - start));
	puts("SIGNAL_WAIT_EXIT=0");
	if (reboot(RB_POWER_OFF)) fail("poweroff");
	return 0;
}
