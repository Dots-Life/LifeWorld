"""Linux process boundary, installed before loading any package code.

Used only by the fresh interpreter bootstrap. The jail has no writable files,
devices, procfs, host mounts or Engine code. The syscall allowlist also applies
to native extensions, and denies network, exec, process creation and tracing.
"""

import ctypes
import errno
import os
import resource


CPU_LIMIT_SECONDS = {"runtime": 15, "build": 60}


def enter(root, channel_fd, *, profile="runtime"):
    if profile not in {"runtime", "build"}:
        raise ValueError("Unknown package execution profile")
    libc = ctypes.CDLL(None, use_errno=True)
    seccomp = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_rule_add.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]

    # Bootstrap starts with only stdio and the one private channel inherited.
    inherited = [int(name) for name in os.listdir("/proc/self/fd")]
    for fd in inherited:
        if fd > 2 and fd != channel_fd:
            try:
                os.close(fd)
            except OSError as exc:
                if exc.errno != errno.EBADF:
                    raise
    os.chroot(root)
    os.chdir("/")
    os.setgroups([])
    os.setgid(65534)
    os.setuid(65534)
    if os.getuid() != 65534 or os.getgid() != 65534:
        raise RuntimeError("Package worker privilege drop failed")
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "no_new_privs")
    if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError(ctypes.get_errno(), "disable process dumps")
    for limit, value in (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_FSIZE, 64 * 1024 * 1024 if profile == "build" else 0),
        (resource.RLIMIT_NOFILE, 64),
        (resource.RLIMIT_NPROC, 0),
        (resource.RLIMIT_AS, 768 * 1024 * 1024),
        # This must not be stricter than IsolatedRuntime.execute()'s normal
        # wall budget, or a transiently slow operation loses its IPC channel
        # without producing a recoverable package error.
        (resource.RLIMIT_CPU, CPU_LIMIT_SECONDS[profile]),
    ):
        resource.setrlimit(limit, (value, value))

    policy = seccomp.seccomp_init(0x00050000 | errno.EPERM)  # SCMP_ACT_ERRNO
    if not policy:
        raise RuntimeError("Cannot initialize package syscall policy")
    try:
        allowed = (
            "read",
            "write",
            "readv",
            "writev",
            "close",
            "fstat",
            "newfstatat",
            "stat",
            "lstat",
            "statx",
            "lseek",
            "pread64",
            "open",
            "openat",
            "getdents64",
            "readlink",
            "readlinkat",
            "access",
            "faccessat",
            "faccessat2",
            "getcwd",
            "mmap",
            "mprotect",
            "munmap",
            "mremap",
            "madvise",
            "brk",
            "futex",
            "rt_sigaction",
            "rt_sigprocmask",
            "rt_sigreturn",
            "sigaltstack",
            "clock_gettime",
            "gettimeofday",
            "time",
            "getrandom",
            "getpid",
            "getppid",
            "gettid",
            "getuid",
            "geteuid",
            "getgid",
            "getegid",
            "uname",
            "sysinfo",
            "getrusage",
            "sched_yield",
            "sched_getaffinity",
            "fcntl",
            "poll",
            "ppoll",
            "select",
            "pselect6",
            "recvfrom",
            "sendto",
            "shutdown",
            "restart_syscall",
            "exit",
            "exit_group",
        )
        if profile == "build":
            # Only /work is writable. No processes, network, devices or mounts.
            allowed += (
                "chdir",
                "fchdir",
                "mkdir",
                "mkdirat",
                "rmdir",
                "unlink",
                "unlinkat",
                "rename",
                "renameat",
                "renameat2",
                "chmod",
                "fchmod",
                "fchmodat",
                "umask",
                "utime",
                "utimes",
                "utimensat",
                "truncate",
                "ftruncate",
                "fsync",
                "fdatasync",
                "dup",
                "dup2",
                "dup3",
                "statfs",
                "fstatfs",
                "getdents",
                "ioctl",
                "listxattr",
                "llistxattr",
                "flistxattr",
                "getxattr",
                "lgetxattr",
                "fgetxattr",
            )
        for name in allowed:
            number = seccomp.seccomp_syscall_resolve_name(name.encode())
            if number < 0 or seccomp.seccomp_rule_add(policy, 0x7FFF0000, number, 0):
                raise RuntimeError(f"Cannot install package syscall rule: {name}")
        if seccomp.seccomp_load(policy):
            raise RuntimeError("Cannot activate package syscall policy")
    finally:
        seccomp.seccomp_release(policy)
