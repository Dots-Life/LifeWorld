/* A terminal world cut stops UID 1000 while root can reap and seal ext4. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static void fail(const char *operation)
{
	perror(operation);
	puts("DEADLINE_FENCE_EXIT=1");
	fflush(stdout);
	reboot(RB_POWER_OFF);
	_exit(1);
}

static void marker(const char *name)
{
	int fd = open(name, O_CREAT | O_WRONLY, 0644);
	if (fd < 0 || write(fd, "saved", 5) != 5 || fsync(fd) || close(fd))
		fail("marker");
}

static void stopped(pid_t child)
{
	int status;
	if (waitpid(child, &status, WUNTRACED) != child ||
	    !WIFSTOPPED(status) || WSTOPSIG(status) != SIGSTOP)
		fail("terminal SIGSTOP");
}

static void kill_reap(pid_t child)
{
	int status;
	if (kill(child, SIGKILL) || waitpid(child, &status, 0) != child ||
	    !WIFSIGNALED(status) || WTERMSIG(status) != SIGKILL)
		fail("terminal reap");
}

int main(void)
{
	setbuf(stdout, NULL);
	if (mknod("/dev/ubda", S_IFBLK | 0600, makedev(98, 0)) ||
	    mkdir("/data", 0777) || mount("/dev/ubda", "/data", "ext4", 0, NULL) ||
	    chmod("/data", 0777)) fail("disk");
	pid_t children[2];
	for (int i = 0; i < 2; i++) {
		children[i] = fork();
		if (children[i] < 0) fail("fork");
		if (!children[i]) {
			if (i && setsid() < 0) fail("setsid");
			if (setuid(1000)) fail("setuid");
			marker(i ? "/data/detached-before" : "/data/primary-before");
			struct timespec delay = {.tv_sec = 1200};
			while (nanosleep(&delay, &delay)) {}
			marker(i ? "/data/detached-after" : "/data/primary-after");
			_exit(0);
		}
	}
	for (int i = 0; i < 2; i++) stopped(children[i]);
	for (int i = 0; i < 2; i++) kill_reap(children[i]);
	pid_t late = fork();
	if (late < 0) fail("late fork");
	if (!late) {
		if (setuid(1000)) fail("late setuid");
		marker("/data/late-user-after");
		_exit(0);
	}
	stopped(late);
	kill_reap(late);
	sync();
	if (umount("/data")) fail("umount");
	puts("DEADLINE_FENCE_EXIT=0");
	if (reboot(RB_POWER_OFF)) fail("poweroff");
	return 0;
}
