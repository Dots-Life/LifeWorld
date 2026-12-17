"""Exercise the actual UML polling helper with a signal-owned socket reader.

The signal handler represents the nested time-aware IRQ RPC that can consume
RUN while the outer idle loop is asleep. No World timestamps are invented.
"""

import argparse
from pathlib import Path
import subprocess
import tempfile

from check_alarm_source import function


def check(source):
    text = source.read_text()
    helper = function(text, "os_read_after_poll")
    prefix = r"""
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <sys/wait.h>
#include <unistd.h>
static unsigned long long sequence;
static int input;
static int os_read_file(int fd, void *data, int size) {
    int result = read(fd, data, size);
    return result < 0 ? -errno : result;
}
static void nested_rpc(int signal) {
    char value;
    (void)signal;
    assert(read(input, &value, 1) == 1 && value == 'R');
    sequence++;
}
"""
    suffix = r"""
int main(void) {
    int descriptors[2], status;
    char value;
    struct sigaction action = { .sa_handler = nested_rpc, .sa_flags = SA_RESTART };
    sigset_t mask;
    assert(!pipe(descriptors));
    input = descriptors[0];
    sigemptyset(&action.sa_mask);
    assert(!sigaction(SIGIO, &action, NULL));
    alarm(5); /* A missed wakeup fails the fixture instead of hanging builds. */

    sequence = 1;
    assert(os_read_after_poll(input, &value, 1, &sequence, 0) == -EINTR);
    assert(write(descriptors[1], "D", 1) == 1);
    assert(os_read_after_poll(input, &value, 1, &sequence, 1) == 1 && value == 'D');

    for (int i = 0; i < 16; i++) {
        unsigned long long before = sequence;
        pid_t child = fork();
        assert(child >= 0);
        if (!child) {
            usleep(1000);
            assert(!kill(getppid(), SIGIO));
            usleep(1000);
            assert(write(descriptors[1], "R", 1) == 1);
            _exit(0);
        }
        assert(os_read_after_poll(input, &value, 1, &sequence, before) == -EINTR);
        assert(sequence == before + 1);
        assert(waitpid(child, &status, 0) == child && status == 0);
        assert(!sigprocmask(SIG_SETMASK, NULL, &mask));
        assert(!sigismember(&mask, SIGIO) && !sigismember(&mask, SIGALRM));
    }
    close(descriptors[0]); close(descriptors[1]);
    puts("18 actual socket/signal polling cases passed");
}
"""
    with tempfile.TemporaryDirectory(prefix="lw-external-irq-") as temporary:
        root = Path(temporary)
        program = root / "probe.c"
        program.write_text(prefix + helper + suffix)
        binary = root / "probe"
        subprocess.run(
            ["cc", "-O2", "-Wall", "-Wextra", str(program), "-o", str(binary)],
            check=True,
        )
        subprocess.run([str(binary)], check=True, timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    check(parser.parse_args().source)
