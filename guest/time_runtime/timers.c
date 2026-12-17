#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/epoll.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <linux/futex.h>
#include <linux/netlink.h>
#include <fcntl.h>
#include <sys/socket.h>
#include <sys/timerfd.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static int64_t ns(clockid_t clock) {
    struct timespec ts;
    if (clock_gettime(clock, &ts)) { perror("clock_gettime"); exit(2); }
    return (int64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}
static void report(const char *name, int64_t start, int64_t cpu) {
    printf("PROBE {\"case\":\"%s\",\"elapsed_ns\":%lld,\"cpu_ns\":%lld,\"realtime_ns\":%lld}\n",
           name, (long long)(ns(CLOCK_MONOTONIC)-start),
           (long long)(ns(CLOCK_PROCESS_CPUTIME_ID)-cpu), (long long)ns(CLOCK_REALTIME));
    fflush(stdout);
}
static void wait_ns(int64_t value) {
    struct timespec ts={value/1000000000,value%1000000000};
    while (nanosleep(&ts,&ts) && errno==EINTR) {}
}
static void wait_until(int64_t deadline) {
    struct timespec ts={deadline/1000000000,deadline%1000000000};
    int error;
    while ((error=clock_nanosleep(CLOCK_MONOTONIC,TIMER_ABSTIME,&ts,NULL))==EINTR) {}
    if(error) { errno=error; perror("clock_nanosleep"); exit(2); }
}
#ifdef CPU_CHECK
static volatile sig_atomic_t alarm_fired;
static void alarm_handler(int value) { (void)value; alarm_fired=1; }
#endif
int main(void) {
    setbuf(stdout,NULL);
    int64_t start=ns(CLOCK_MONOTONIC),cpu=ns(CLOCK_PROCESS_CPUTIME_ID);
    pid_t first=fork();
    if (first==0) { cpu=ns(CLOCK_PROCESS_CPUTIME_ID); wait_until(start+600000000000); report("concurrent_600_a",start,cpu); _exit(0); }
    pid_t second=fork();
    if (second==0) { cpu=ns(CLOCK_PROCESS_CPUTIME_ID); wait_until(start+600000000000); report("concurrent_600_b",start,cpu); _exit(0); }
    waitpid(first,NULL,0); waitpid(second,NULL,0);
    report("concurrent_600_join",start,cpu);
    start=ns(CLOCK_MONOTONIC); cpu=ns(CLOCK_PROCESS_CPUTIME_ID);
    for (int i=0;i<10;i++) wait_ns(100000000);
    report("fractional_10x100ms",start,cpu);
    start=ns(CLOCK_MONOTONIC); cpu=ns(CLOCK_PROCESS_CPUTIME_ID);
    poll(NULL,0,250);
    report("poll_250ms",start,cpu);
    /* Desktop mount and udev observers wait on guest-owned kernel objects. */
    int watches[2] = {
        socket(AF_NETLINK, SOCK_DGRAM | SOCK_CLOEXEC, NETLINK_KOBJECT_UEVENT),
        open("/proc/self/mountinfo", O_RDONLY | O_CLOEXEC),
    };
    struct sockaddr_nl address = {.nl_family=AF_NETLINK, .nl_groups=2};
    if (watches[0] < 0 || watches[1] < 0 ||
        bind(watches[0], (struct sockaddr *)&address, sizeof(address))) {
        perror("local observer setup"); return 2;
    }
    struct pollfd local[2] = {
        {.fd=watches[0], .events=POLLIN},
        {.fd=watches[1], .events=POLLPRI},
    };
    start=ns(CLOCK_MONOTONIC); cpu=ns(CLOCK_PROCESS_CPUTIME_ID);
    if (poll(local, 2, 250) != 0) {perror("local observer poll"); return 2;}
    report("local_kernel_observers_250ms",start,cpu);
    close(watches[0]); close(watches[1]);
    int quiet[2];
    int quiet_ep=epoll_create1(EPOLL_CLOEXEC);
    struct epoll_event quiet_event={.events=EPOLLIN};
    if(pipe2(quiet,O_CLOEXEC) || quiet_ep<0 ||
       epoll_ctl(quiet_ep,EPOLL_CTL_ADD,quiet[0],&quiet_event)) {
        perror("epoll timeout setup"); return 2;
    }
    start=ns(CLOCK_MONOTONIC); cpu=ns(CLOCK_PROCESS_CPUTIME_ID);
    if(epoll_wait(quiet_ep,&quiet_event,1,250)!=0) {perror("epoll timeout"); return 2;}
    report("controlled_epoll_timeout_250ms",start,cpu);
    close(quiet[0]); close(quiet[1]); close(quiet_ep);
    int timer=timerfd_create(CLOCK_MONOTONIC,TFD_CLOEXEC);
    int ep=epoll_create1(EPOLL_CLOEXEC);
    struct epoll_event event={.events=EPOLLIN,.data.fd=timer};
    struct itimerspec duration={.it_value={2,0}};
    if(timer<0 || ep<0 || epoll_ctl(ep,EPOLL_CTL_ADD,timer,&event) || timerfd_settime(timer,0,&duration,NULL)) {perror("timer setup");return 2;}
    start=ns(CLOCK_MONOTONIC); cpu=ns(CLOCK_PROCESS_CPUTIME_ID);
    if(epoll_wait(ep,&event,1,-1)!=1) {perror("epoll_wait");return 2;}
    uint64_t expirations;
    if(read(timer,&expirations,sizeof(expirations))!=sizeof(expirations)) return 2;
    report("timerfd_epoll_2s",start,cpu);
    close(timer);close(ep);
    start=ns(CLOCK_MONOTONIC); cpu=ns(CLOCK_PROCESS_CPUTIME_ID);
    pid_t child=fork();
    if(child==0){wait_ns(86400000000000);_exit(7);}
    wait_ns(100000000);
    kill(child,SIGTERM);
    int status;
    waitpid(child,&status,0);
    if(!WIFSIGNALED(status)||WTERMSIG(status)!=SIGTERM)return 2;
    report("cancel_day_wait",start,cpu);
#ifdef CPU_CHECK
    start=ns(CLOCK_MONOTONIC); cpu=ns(CLOCK_PROCESS_CPUTIME_ID);
    signal(SIGALRM,alarm_handler);
    ualarm(100000,0);
    volatile unsigned long work=0;
    while(!alarm_fired) work++;
    report("busy_cpu_alarm_100ms",start,cpu);
    start=ns(CLOCK_MONOTONIC); cpu=ns(CLOCK_PROCESS_CPUTIME_ID);
    pid_t background=fork();
    if(background==0){wait_ns(600000000000);_exit(0);}
    /* A sleeping child must not fast-forward over a runnable parent. */
    alarm_fired=0;
    ualarm(150000,0);
    while(!alarm_fired) work++;
    if(waitpid(background,&status,WNOHANG)!=0)return 2;
    report("foreground_150ms_background_waiting",start,cpu);
    if(waitpid(background,&status,0)!=background || !WIFEXITED(status) || WEXITSTATUS(status))return 2;
    report("foreground_then_background_600s",start,cpu);
#endif
    start=ns(CLOCK_MONOTONIC); cpu=ns(CLOCK_PROCESS_CPUTIME_ID);
    int value=0;
    struct timespec futex_timeout={0,175000000};
    if (syscall(SYS_futex,&value,FUTEX_WAIT_PRIVATE,0,&futex_timeout,NULL,0)!=-1 || errno!=ETIMEDOUT) return 2;
    report("futex_timeout_175ms",start,cpu);
    start=ns(CLOCK_MONOTONIC); cpu=ns(CLOCK_PROCESS_CPUTIME_ID);
    pid_t stagger_a=fork();
    if(stagger_a==0){wait_ns(600000000000);_exit(0);}
    wait_ns(100000000000);
    pid_t stagger_b=fork();
    if(stagger_b==0){wait_ns(600000000000);_exit(0);}
    waitpid(stagger_a,NULL,0);
    report("stagger_first_600s",start,cpu);
    waitpid(stagger_b,NULL,0);
    report("stagger_join_700s",start,cpu);
    int fd=open("/tmp/mtime-test",O_WRONLY|O_CREAT,0600);
    if(fd<0 || write(fd,"x",1)!=1) return 2;
    close(fd);
    struct stat info;
    if(stat("/tmp/mtime-test",&info)) return 2;
    int64_t mtime=(int64_t)info.st_mtim.tv_sec*1000000000+info.st_mtim.tv_nsec;
    printf("PROBE {\"case\":\"file_realtime\",\"delta_ns\":%lld}\n",(long long)(ns(CLOCK_REALTIME)-mtime));
    puts("PROBE_DONE");
    return 0;
}
