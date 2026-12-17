# 可信原生宿主入口

此目录的 controller、World RPC、控制 socket 和证据仅在可信宿主运行。guest 镜像包含私有进程通道、会话冻结和产品安装入口，以及普通桌面/CLI；不安装 World Engine、verifier 或宿主配置。

## 启动顺序

`host_daemon` → `NativeGuestService` → `NativeProvider`：

1. 从私有配置读取当前制品清单；客户端调用 `/start` 时，校验 kernel/rootfs/network/process 四项 SHA-256。
2. 在独立网络 namespace 建立默认拒绝的策略和专用网关。跨 provider 的路由检查/建网由宿主文件锁串行化，避免同时分配同一子网。
3. 调用唯一 World owner 的 `/native-time/bind`，拒绝无 OS checkpoint 的非零切点；再启动 COW guest 和设备。
4. ready 后仍持有初始输入 owner。调用方必须用主进程的真实 `send` 回执调用 `/bootstrap/complete`。
5. 主进程 pidfd 退出后，内核依次冻结用户 cgroup、完成 ext4 `FIFREEZE`，再交接 host finalization 并停止正向授时。各阶段分别记录真实时间；不能把较晚的冻结切点当成退出观测瞬间。
6. `/close` 或宿主寿命到期后回收 guest、设备、控制连接和 namespace。取消的调用必须等待已准入的创建/清理事务结束。

正式 Harbor 环境通过 `NativeCarrier` 接入此入口，普通 exec、文件和 CUA 均使用原生 guest。2026-09-22 已完成 ECS 桌面、固定网关、网络隔离及终态 dirty mmap/rename 工程验收；平台发布和真实模型 Trial 状态以 [00 总纲](../../doc/v2.2/00_infrastructure_review.md) 为准。

## 宿主配置

需要 Linux 网络命名空间/nftables 权限、`ip`、`nft`、`setpriv`、Python 3.11+，以及固定制品对应的宿主动态库。制品清单结构见 [当前组合](../../doc/v2.2/evidence/restart-recovery-20260921/artifact-set.json)；下载和镜像构建必须在绑定 World 前完成。

创建仅宿主 owner 可读写的 JSON 配置，例如：

```json
{
  "run_id": "computer-run-unique-id",
  "directory": "/var/lib/lifeworld/runs/computer-run-unique-id",
  "artifact_manifest": "/var/lib/lifeworld/artifacts/current.json",
  "world_url": "http://127.0.0.1:18001/native-time",
  "world_headers": {},
  "network": {
    "subnet": "192.168.254.0/30",
    "ports": [
      {"protocol": "tcp", "port": 80},
      {"protocol": "tcp", "port": 8000}
    ]
  },
  "gateway_targets": [
    {"port": 80, "surface": "product", "upstream": {"url": "http://10.0.0.10:8082", "host_mode": "preserve", "headers": {}, "forward_product_host": false}},
    {"port": 8000, "surface": "model", "upstream": {"url": "http://10.0.0.11:19968", "host_mode": "upstream", "headers": {}, "forward_product_host": false}}
  ],
  "control_host": "127.0.0.1",
  "memory_mb": 4096,
  "bootstrap_timeout_sec": 600,
  "host_lifetime_sec": 3600
}
```

地址/端口是配置示例，必须替换为该运行实际的私有 World 服务和应用/模型网关。每个运行使用不同且无冲突的 /30 子网；网关地址是第一个 host 地址，设备为第二个。不创建默认路由，也不修改宿主全局 forwarding/NAT。应用和模型服务必须由可信部署层绑定到这个网关的明确端口；guest 的真实产品域名解析也由部署层初始化。

`control_host` 是 Harbor controller 可达的明确私有宿主 IPv4 或 loopback 地址，禁止 wildcard 和 guest 网关子网内地址。网络设备丢弃 Linux capabilities，guest 无法改写宿主规则。World 私有 HTTP 不读取环境代理，不接受重定向。

```bash
chmod 600 /var/lib/lifeworld/run-config.json
python3 -m lifeworld.time_runtime.host_daemon --config /var/lib/lifeworld/run-config.json
```

运行目录创建必须独占，父目录应由可信部署层事先建立。`connection.json` 为 0600，包含不同的 private/CUA URL 和 bearer token；只能由 controller 读取，不能写入 guest 或公开证据。宿主时间限制整个 daemon 寿命，`closed.json` 记录清理结果。内核的业务时间不会影响该期限。

Harbor 承载层负责租用 ECS、部署 World/应用网关、初始化 Persona 和录制。制品包含固定的 portable Python、四项 guest/device 制品，以及 libslirp/glib/pcre 动态库；构建见 `harbor/native_guest/build_runtime_bundle.py`。这些准备工作均先于 World 绑定。

## 产品变更订阅与空闲授时

通用应用协议的 `GET /app-api/{app}/changes?views=…` 使用 SSE 提醒浏览器重新读取公开视图。网关仅对无请求体、来自产品 surface、返回 `200 text/event-stream` 的该协议连接释放等待期间的 `product-http` owner；首次请求、响应头和每次实际传输仍有准入。响应数据到达网关后，先同步登记 operation，再等待 admission，最后才写入 guest socket。普通 HTTP、其他路径的 SSE、模型流、请求体和失败响应保留原来的完整请求 owner；CPU、外部 I/O 和未知来源的内核阻塞条件不变。浏览器断开或网关取消时，关闭上游并归还持有的 owner。

`change` 携带的 opaque revision 是可以合并的视图失效通知，不是业务快照、带时间戳的业务事件或逐事件投递回执。通知会经历正常网络调度，不能把其源端产生时间等同于 guest 收到的切点。浏览器收到后发起的真实查询必须重新通过 fresh-World admission，从当时的公开应用状态读取快照。后续产品应复用这个协议，不增加固定周期轮询，也不能把任意长连接标成空闲以绕过真实工作。

## 终态文件收证

`FrozenFilesystem` 在私有 mount namespace 合并固定 backing image 与冻结的 COW，以 `ro,noload,nosuid,nodev,noexec` 挂载。文件、目录及路径类型查询都验证真实冻结回执和 Persona 权限；不运行或解冻 guest 命令。目录保留空目录，拒绝链接和设备，总文件大小限制为 64 MiB、条目限制为 100000。

并发普通命令得到明确的会话结束错误，不伪造进程退出回执。host 录制使用带 source receipt 的截图和 host ffmpeg，终态不向 guest 执行录制停止命令。

当前 UML 的 mconsole `proc` 诊断请求在 ECS 上触发过内核崩溃；正式入口不使用该接口。无此诊断请求的完整生命周期已独立验收，不能把故障诊断污染的运行作为启动预算结论。
