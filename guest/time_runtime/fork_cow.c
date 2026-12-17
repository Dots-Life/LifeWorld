/* Ordinary fork/COW and sleeping-child smoke test; no fault injection. */
#define _GNU_SOURCE
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/reboot.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static void fail(const char *operation)
{
	perror(operation);
	puts("FORK_COW_EXIT=1");
	fflush(stdout);
	reboot(RB_POWER_OFF);
	_exit(1);
}

static uint64_t monotonic_ns(void)
{
	struct timespec now;
	if (clock_gettime(CLOCK_MONOTONIC, &now))
		fail("clock_gettime");
	return (uint64_t)now.tv_sec * 1000000000ULL + now.tv_nsec;
}

static void wait_ok(pid_t child)
{
	int status;
	if (waitpid(child, &status, 0) != child || !WIFEXITED(status) ||
	    WEXITSTATUS(status))
		fail("waitpid child status");
}

int main(void)
{
	const size_t page = (size_t)sysconf(_SC_PAGESIZE);
	const size_t length = 32 * page;
	unsigned char *memory = mmap(NULL, length, PROT_READ | PROT_WRITE,
				    MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	setbuf(stdout, NULL);
	if (memory == MAP_FAILED)
		fail("mmap");
	for (size_t offset = 0; offset < length; offset += page)
		memory[offset] = 0x35;
	for (int iteration = 0; iteration < 32; iteration++) {
		pid_t child = fork();
		if (child < 0)
			fail("fork");
		if (!child) {
			for (size_t offset = 0; offset < length; offset += page) {
				if (memory[offset] != 0x35)
					_exit(2);
				memory[offset] = 0x72;
			}
			_exit(0);
		}
		wait_ok(child);
		for (size_t offset = 0; offset < length; offset += page)
			if (memory[offset] != 0x35)
				fail("parent COW isolation");
	}
	puts("PROBE {\"case\":\"fork_cow\",\"children\":32,\"pages_per_child\":32,\"passed\":true}");
	uint64_t start = monotonic_ns();
	pid_t child = fork();
	if (child < 0)
		fail("sleeping child fork");
	if (!child) {
		struct timespec delay = {.tv_sec = 600, .tv_nsec = 0};
		while (nanosleep(&delay, &delay)) {
			if (errno != EINTR)
				_exit(3);
		}
		_exit(0);
	}
	wait_ok(child);
	printf("PROBE {\"case\":\"background_child_sleep\",\"elapsed_ns\":%llu,\"passed\":true}\n",
	       (unsigned long long)(monotonic_ns() - start));
	if (munmap(memory, length))
		fail("munmap");
	puts("FORK_COW_EXIT=0");
	if (reboot(RB_POWER_OFF))
		fail("reboot");
	return 0;
}
