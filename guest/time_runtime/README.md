# 原生 guest 时间与执行授权验证

这是显式调用的开发验收入口，不启动正式 Trial、不连接线上平台、不修改 host 日期。维护的协调器代码位于 [`lifeworld/time_runtime`](../../lifeworld/time_runtime)，没有第二份实验实现或旧 sleep fallback。

- `linux-6.16-object-open-waits.patch` 补齐连接和管道建立阶段的等待来源：`accept` 使用监听 socket 自身的分类，FIFO 的 `wait_for_partner` 标记为 guest 内部等待。标注只覆盖实际阻塞调用，返回和中断后恢复原来源，不按进程名或等待时长放行。`run_object_open_wait_probe.py` 在真实 UML 中覆盖 Unix socket accept、TCP accept4、FIFO 两个方向的 open、信号中断、CPU 计算及仍须保守等待的文件锁；非阻塞 accept 报错后再等待文件锁，检查来源没有泄漏。测试使用普通系统调用和独立 initramfs，不改变正式任务或 Calendar 授权规则。
- `linux-6.16-signal-wait-sources.patch` 为 `pause`、`sigsuspend` 和 `sigtimedwait` 的实际等待点使用 guest 信号来源，与 `signalfd` 一致；阻塞、唤醒、信号屏蔽和返回值仍由 Linux 负责，返回后恢复原等待来源。`run_signal_wait_probe.py` 的 15 个真实 UML 用例覆盖 alarm、子进程发送信号、定时等待到期、CPU 计算、信号屏蔽恢复、报错与阻塞返回后再次等待未知文件锁。它不会按进程名识别 `timeout`，也不改动普通未知锁、ptrace stop 或 Calendar 的保守判断。
- `linux-6.16-job-stop-wait-source.patch` 只标记 `do_signal_stop` 中未被 ptrace 跟踪的普通作业停止等待点；SIGCONT/SIGKILL 的 Linux 语义和返回后的原等待来源保持不变。否则后台终端读取触发 SIGTTIN 后，一个停止的子进程会让其他进程的普通 sleep 按宿主时间耗尽。`run_job_stop_wait_probe.py` 覆盖 SIGSTOP 恢复、直接 SIGKILL、阻塞 read 中停止、反复停止、真实 PTY 的 SIGTTIN，以及恢复后的 CPU、未知文件锁和仍保守的 ptrace stop。`run_job_stop_deadline_probe.py` 通过独立 ext4 镜像检查截止时前后台用户进程停止、root 回收、新进程降为用户身份后也被停止，以及截止前文件存在、截止后文件未写入。

- `linux-6.16-sync-deadlines.patch`：空闲且没有 external/unknown 等待时，下一次外部停点只取已标记的 `nanosleep`、timerfd、POSIX 定时器，或只登记 guest-owned 文件的 `poll`/`select`/`epoll` 超时。等待网络模型/真实外部来源时仍禁止离散跳过；受控 fd 的监听超时可直接作为全局切点。调度 tick 和到期事件在该切点一次结算，不逐次向 Calendar 请求。所有等待长度走同一 deadline 路径，没有 24 小时上下分界。
- Calendar 的 paced native grant 不再逐 guest 秒调用 World settlement/native barrier；`may_jump=false` 时原生 timer 仍可 RUN，World 仅暂存到业务 boundary 或宿主操作需要，`world-idle.jsonl` 记录实际倍率、阻断 owner 和最近决策。真实 external/unknown 仍 fail-closed。
- `linux-6.16-alarm-source.patch`：分别保存真实 CPU alarm 与已授权虚拟 tick 的来源；延迟信号没有 mcontext，不代表它是虚拟 tick。pending 位原子交换，真实 alarm 等待 World 时仍允许交付已授权 tick，避免重复 IRQ 与过期定时器的 1 ns 重设循环。`check_alarm_source.py` 从实际补丁源码提取函数，验证 8 个延迟与嵌套交错。
- `linux-6.16-external-irq.patch`：UBD 磁盘完成接入现有 time-travel IRQ 通道，不等待无关的下一个 guest timer；deadline 在临界区按当前授权时间登记。嵌套 IRQ RPC 收到 RUN 后，外层等待用运行许可序号识别同一次交付；`ppoll` 原子打开信号窗口，避免嵌套读取后丢失唤醒。`check_external_irq_poll.py` 用真实 pipe、fork 和 SIGIO 验证该轮询实现，构建时执行。Calendar 将提交期间到达的 deadline 停车到实际提交点；已停车 owner 或未确认 RUN 与已知观测时间之间的交错可在当前时间到期，UPDATE 与确认后的过期请求仍严格拒绝。
- `linux-6.16-event-queue.patch`：事件的 pending 状态、入队、删除和向待投递 IRQ 队列的转移共同阻止 time-aware SIGIO 重入；仅关闭逻辑 IRQ 不足以保护这些指针。事件回调与 RUN 等待在短队列临界区之外执行，RPC 配对保留原有独立保护。解锁后的队列请求在发布时重选当前队首，避免覆盖嵌套 IRQ 的更早请求；同步 deadline 的长跳仍使用原始目标，UNKNOWN/external 门控不变。`check_event_queue.py` 从实际 C 源码提取队列函数，以真实 SIGIO 遍历插入、删除、转移和出队的指针写入边界，另覆盖同时间栈事件顺序、长跳、UNKNOWN 门控和 WAIT 期间的 IRQ 接入；这是确定性交错测试，实际 UBD/ext4 压力测试单独运行。
- `linux-6.16-controlled-gateway.patch`：产品 socket 只允许可信桌面/浏览器 cgroup 使用；`work`、`work_cli` 和用户 cron 不能连接产品、控制模型或本地 WebKit bridge。客户端运行配置位于 root 管理的 `/etc/app-connector/clients`，Chrome profile 位于 root 管理父目录下的 `/var/lib/lifeworld-browser/profile`；shell 对私有路径的 `open`、硬链接和 rename/exchange 均在 VFS 边界拒绝，不能靠搬走文件绕过。
- `build_kernel.py` / `kernel-source.json` 顺序应用清单中的 CPU、等待来源、连续页表复制和 seccomp 上下文等补丁，从新目录构建固定 Linux 6.16。页表补丁修复原 UML `set_ptes()` 按剩余批长度跳过物理页的问题；seccomp 补丁恢复系统调用号并从用户寄存器取 SIGSYS 指令地址。真实 io_uring + fork/exec、seccomp trap/return/errno 和完整桌面负责回归。内核保留自身进程、运行队列与等待队列；来源由实际阻塞对象声明，不扫描 ps/proc、wchan、LLM 流量或轨迹。
- `linux-6.16-partial-dup-tlb.patch`：`dup_mmap()` 失败时用 `XA_ZERO_ENTRY` 标记未复制区间；UML 的 `flush_tlb_mm()` 必须在该标记处停止，不能解引用标记，也不能继续访问后续仍属于源进程的 VMA。该修复依据两次已保存的原生崩溃及对应构建源码。`run_fork_cow_probe.py` 在真实 UML guest 上验证 32 次普通 fork 的页写入隔离与后台子进程 sleep 600 秒；它不注入故障、不调整资源限制，不能作为部分复制失败路径已动态覆盖的证明。
- `linux-6.16-wait-diagnostics.patch`：`ttdiag=1` 启用私有宿主 `kernel.log` 中的 `LWTTDIAG`，不写 guest printk/tty。只观察已有 UNKNOWN 阻塞与唤醒，等待分类、计数、WAIT flags 和授时条件不变。每 60 个宿主秒重新提供 32 条 transition、32 条 signal/lock detail、8 条 block stack 的预算，并记录本窗口抑制数量；没有终生条数上限。独立的 held 快照在已有 idle WAIT 机会处按 10 秒节流，无 UNKNOWN 时按 60 秒记录心跳，不为日志制造定时器或唤醒。每次扫描全部 owner、记录真实总数，选取 8 个最久未观察者，明确 emitted/omitted/complete；新阻塞者按本次阻塞时间进入排序，不会用零时间戳抢占旧等待者。枚举任务只供诊断，不参与快进判定。
- 诊断记录包括 PID/TGID/创建时间、syscall、source/计数、阻塞宿主时间、信号等待种类和请求 mask、文件锁对象。信号与锁上下文独立于明细预算保存，返回和 fork 时清除；任务名使用安全单行文本和精确 hex。每条 stack 保留最多 20 个完整地址及有界符号文本，符号文本截断时显式标记，可用同一 SHA 的 ELF 还原。每条记录最多 1536 字节，按所有预算与 8 owner 持续满载保守估计，24 小时诊断流不超过 400,484,352 字节；宿主日志本身须完整归档，尾部预览不能替代原始流。窗口和快照写入在单 CPU UML 上通过 IRQ 临界区串行化，记录宿主写失败和重入抑制计数。
- `check_wait_diagnostics.py` 从实际补丁后的 C 代码编译测试：确定性的宿主时钟推进超过 25 小时，覆盖预算续期、活跃/安静快照、64 个持久 owner 与持续新 owner 的公平性，以及预算耗尽后的信号/锁上下文和 fork 清理。它验证长期策略，不能冒充已经实跑 25 小时；真实 guest 的普通等待、跨分钟续写及大于 8 owner 对照另行保留运行收据。
- `run_probe.py` / `timers.c` 覆盖600/600、600/700、小数、poll、epoll/timerfd、futex、Python、Node、取消、CPU/mtime和前台计算。只使用当前 `ext-cpu` 运行模式。
- `run_disk_irq_probe.py` / `disk_irq.c` 使用私有 ext4 镜像启动真实 UML：4 个进程进行 1200 轮写入、读回验证、truncate、目录遍历与文件创建删除，共 2400 次 fsync，同时每个进程使用 2 ms SIGALRM 定时器。磁盘工作结束后验证普通 120 秒 sleep 的世界时间，并要求该等待的宿主耗时小于 10 秒。该有限压力回归不能替代 24 小时长跑。
- `world_calendar.py` 是实际 World/Communication 所有者的独立夹具，邮件在180秒投递。World-only切点不提前唤醒sleep。
- `build_network_device.py` / `network-source.json` 固定干净 USFSTL revision 和 libslirp，构建维护模块 `lifeworld/time_runtime/native` 的 network/process 两个设备。设备job只在获得原生授时后交付IRQ，不以连接存活或TCP包特征授权时间。
- `network_waits.py` 是普通guest程序：每60秒查邮件；sleep600再查；子进程240秒查邮件并写pipe唤醒父epoll；真实host计算响应后保留空闲连接再sleep600。邮箱没有新增推送或语义监听接口。
- `run_pty_wait_probe.py` 使用固定制品的真实桌面 guest，覆盖 pipe、PTY poll/read、OpenHands 同型的后台 select + 前台轮询，以及 PTY 子进程 CPU/外网反例。`linux-6.16-pty-wait-source.patch` 只标记由 guest 任务产生输入输出的 PTY；物理终端仍为 UNKNOWN，子进程的外部等待与 runnable 状态仍参与全局快进判定。启动期间桌面仍在工作时，普通 sleep 保持 paced。
- `run_task_wait_probe.py` 装配真实 Task、隔离 Engine Pod 与 native 桌面，通过普通应用 API 提交材料、打开三个业务页并按指定间隔查询。输出保留任务、工作负载、输入 profile、镜像和 guest bundle 身份；前后对照须核对这些身份。每 10 主机秒采样同时检查正式 Actor/World 健康，健康故障中断等待并保留失败，不把 Calendar 可推进当作业务健康。`setup_host_sec` 与 `wait_host_sec` 分开，当前工作负载的等待窗口仍包含三页首次加载，不能直接外推稳态吞吐。Calendar 独占阶段可求和，其 World 请求耗时包含 Engine lifecycle，二者不能重复累计。此作者负载不是 harness 或模型能力 trial；长跨度保留全部真实 Actor 事件和业务时间。
- `Calendar.operation()` 与私有 `ControlServer` 管理实际native host工作准入和返回，不启动作业、不替Agent创建轮询。新工作在World提交中真正停车，失联owner不能静默移除。

```bash
python experiments/unified_time/build_kernel.py --destination /tmp/lw-kernel-new --jobs 8
PYTHONPATH=. python experiments/unified_time/run_object_open_wait_probe.py \
  --kernel /tmp/lw-kernel-new/linux-6.16/linux --output /tmp/lw-object-open.json
PYTHONPATH=. python experiments/unified_time/run_fork_cow_probe.py \
  --kernel /tmp/lw-kernel-new/linux-6.16/linux --output /tmp/lw-fork-cow.json
PYTHONPATH=. python experiments/unified_time/run_disk_irq_probe.py \
  --kernel /tmp/lw-kernel-new/linux-6.16/linux --output /tmp/lw-disk-irq.json
python experiments/unified_time/build_network_device.py \
  --source /tmp/lifeworld-v22-usfstl --program network --output /tmp/lw-network-device
python experiments/unified_time/build_network_device.py \
  --source /tmp/lifeworld-v22-usfstl --program process --output /tmp/lw-process-device
PYTHONPATH=. python experiments/unified_time/run_probe.py \
  --kernel /tmp/lw-kernel-new/linux-6.16/linux \
  --mode ext-cpu --cpu-check --output /tmp/lw-timers.json
PYTHONPATH=. python experiments/unified_time/run_network_probe.py \
  --kernel /tmp/lw-kernel-new/linux-6.16/linux --device /tmp/lw-network-device \
  --scenario pipe --output /tmp/lw-pipe.json
PYTHONPATH=. python -m pytest -q tests/test_execution_time_authority.py \
  tests/test_native_time_calendar.py tests/test_native_time_control.py tests/test_native_process_service.py
PYTHONPATH=. python experiments/unified_time/run_process_probe.py \
  --kernel /tmp/lw-kernel-new/linux-6.16/linux --device /tmp/lw-process-device \
  --output /tmp/lw-process.json
```

网络场景参数为 `polling`、`sleep`、`pipe`、`external`。构建/运行缺少依赖时明确失败；需要host BusyBox、C工具链、cpio、Python3.10、Node及动态库。当前initramfs用于隔离测试，不是正式桌面rootfs。

`run_process_probe.py` 验证实际virtio-console、非特权子进程、输入回执、sleep600、输出/EOF/exit来源时间与私有启动参数边界。`run_guest_process_probe.py` 进一步使用显式指定并校验SHA的rootfs、私有COW与 `NativeGuest`／`ProcessService`，不装配任务或启动Trial；该 probe 覆盖单次 `sleep`、条件 shell 轮询、后台监听、真实 `crontab` 触发、hosts/模型别名、产品配置读取和 product gateway 网络负向边界。`run_shell_boundary_probe.py` 另验证 agent 的原生 shell 工具进入 `work_cli`、模型/服务凭据从子进程环境消失、其他进程的 `environ` 不可读、模型端口不可达，以及对真实解释器路径的直接启动被拒绝。cron 合同使用 shell 内建命令写入 marker；真实 crontab 中的 `%` 是“命令结束/标准输入数据”的保留字符，时间命令必须写成 `date +\\%s`，不能把未转义 `%` 导致的 marker 缺失误判为快进失败。两个C设备都需要私有calendar/control socket；process设备还需要host数据socket。其host接口见 [12 原生进程合同](../../doc/v2.2/12_native_process_contract.md)。

USFSTL来源 `https://github.com/linux-test-project/usfstl.git`，commit `58ac4fd434872244c1153441a9d0d37c52603b95`；libslirp 4.6.1。网络设备/guest运行不等于网络允许面已验收；HOSTFS关闭也不等于完整结构隔离通过。

[09 当前结果与剩余门槛](../../doc/v2.2/09_native_time_runtime_progress.md)明确区分真实kernel接入、原生CLI/GUI性能和正式provider部署。不能把选择这些实验脚本当作正式发布。
