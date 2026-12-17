/* Ordinary job-control signal ownership; traced stops remain conservative. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/ptrace.h>
#include <sys/reboot.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static void fail(const char *operation)
{
	perror(operation);
	puts("JOB_STOP_WAIT_EXIT=1");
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

static void delay(long seconds, long nanoseconds)
{
	struct timespec duration = {.tv_sec = seconds, .tv_nsec = nanoseconds};
	while (nanosleep(&duration, &duration))
		if (errno != EINTR) fail("nanosleep");
}

static void wait_stopped(pid_t child, int number)
{
	int status;
	if (waitpid(child, &status, WUNTRACED) != child ||
	    !WIFSTOPPED(status) || WSTOPSIG(status) != number)
		fail("wait stopped");
}

static void wait_exited(pid_t child, int killed)
{
	int status;
	if (waitpid(child, &status, 0) != child) fail("wait exited");
	if (killed ? (!WIFSIGNALED(status) || WTERMSIG(status) != SIGKILL)
	           : (!WIFEXITED(status) || WEXITSTATUS(status)))
		fail("exit status");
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
		delay(0, 250000000);
		if (flock(fd, LOCK_UN)) _exit(3);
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
	wait_exited(child, 0);
}

static void finish(const char *mode, uint64_t start)
{
	printf("PROBE {\"case\":\"%s\",\"phase\":\"end\",\"elapsed_ns\":%llu,\"passed\":true}\n",
	       mode, (unsigned long long)(now_ns(CLOCK_MONOTONIC) - start));
}

static uint64_t begin(const char *mode)
{
	printf("PROBE {\"case\":\"%s\",\"phase\":\"start\"}\n", mode);
	return now_ns(CLOCK_MONOTONIC);
}

static void terminal_stop(const char *mode)
{
	if (mkdir("/dev/pts", 0755) ||
	    mount("devpts", "/dev/pts", "devpts", 0, NULL) ||
	    mknod("/dev/ptmx", S_IFCHR | 0600, makedev(5, 2)))
		fail("devpts");
	pid_t session = fork();
	if (session < 0) fail("fork session");
	if (!session) {
		if (setsid() < 0) fail("setsid");
		int master = posix_openpt(O_RDWR | O_NOCTTY);
		if (master < 0 || grantpt(master) || unlockpt(master)) fail("ptmx");
		int slave = open(ptsname(master), O_RDWR);
		if (slave < 0 || ioctl(slave, TIOCSCTTY, 0) || tcsetpgrp(slave, getpgrp()))
			fail("controlling tty");
		pid_t child = fork();
		if (child < 0) fail("fork reader");
		if (!child) {
			if (setpgid(0, 0)) _exit(2);
			char byte;
			if (read(slave, &byte, 1) != 1 || byte != 'R') _exit(3);
			_exit(0);
		}
		wait_stopped(child, SIGTTIN);
		uint64_t start = begin(mode);
		delay(600, 0);
		if (tcsetpgrp(slave, child) || kill(child, SIGCONT) ||
		    write(master, "R\n", 2) != 2) fail("resume foreground reader");
		wait_exited(child, 0);
		finish(mode, start);
		_exit(0);
	}
	wait_exited(session, 0);
}

int main(void)
{
	const char *mode = getenv("PROBE_CASE");
	if (!mode) fail("PROBE_CASE");
	setbuf(stdout, NULL);
	if (!strcmp(mode, "job_stop_sigttin")) {
		terminal_stop(mode);
	} else {
		int traced = !strcmp(mode, "ptrace_unknown");
		int cpu = !strcmp(mode, "job_stop_cpu");
		int unknown = !strcmp(mode, "job_stop_restore_unknown");
		int reading = !strcmp(mode, "job_stop_read");
		int killed = !strcmp(mode, "job_stop_kill");
		int repeats = !strcmp(mode, "job_stop_repeated") ? 3 : 1;
		int input[2];
		if (pipe(input)) fail("pipe input");
		pid_t child = fork();
		if (child < 0) fail("fork");
		if (!child) {
			close(input[1]);
			if (traced && ptrace(PTRACE_TRACEME, 0, 0, 0)) _exit(2);
			if (reading) {
				char byte;
				if (read(input[0], &byte, 1) != 1 || byte != 'R') _exit(3);
			} else {
				for (int i = 0; i < repeats; i++)
					if (raise(SIGSTOP)) _exit(4);
			}
			if (cpu) {
				uint64_t start = now_ns(CLOCK_PROCESS_CPUTIME_ID);
				while (now_ns(CLOCK_PROCESS_CPUTIME_ID) - start < 250000000ULL) {}
			}
			if (unknown) unknown_lock();
			_exit(0);
		}
		close(input[0]);
		if (reading) {
			delay(0, 1000000);
			if (kill(child, SIGSTOP)) fail("stop reader");
		}
		wait_stopped(child, SIGSTOP);
		uint64_t start = begin(mode);
		if (traced) {
			delay(0, 250000000);
			if (ptrace(PTRACE_CONT, child, 0, 0)) fail("ptrace continue");
		} else {
			for (int i = 0; i < repeats; i++) {
				if (!cpu && !unknown) delay(600 / repeats, 0);
				if (kill(child, killed ? SIGKILL : SIGCONT)) fail("resume");
				if (i + 1 < repeats) wait_stopped(child, SIGSTOP);
			}
			if (reading && write(input[1], "R", 1) != 1) fail("input");
		}
		close(input[1]);
		wait_exited(child, killed);
		finish(mode, start);
	}
	puts("JOB_STOP_WAIT_EXIT=0");
	if (reboot(RB_POWER_OFF)) fail("poweroff");
	return 0;
}
