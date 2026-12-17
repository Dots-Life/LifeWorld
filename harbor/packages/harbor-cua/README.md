# Harbor CUA runtime

`harbor-cua` 提供 benchmark 无关的 CUA 运行层，复用统一的环境生命周期、Agent 适配器
以及 driver/profile 接口；task 转换、环境 setup 和评分语义仍由各 adapter 负责。

CUA 的 OSWorld/ALE 执行入口默认设置 `HARBOR_EXEC_THREADS=512`，这是按需创建的
线程数上限。直接调用 Harbor Python API 或 `harbor run --config` 时，CUA 环境类
同样声明 512 的默认上限，调用方可用该变量覆盖。普通环境未设置时保留 Python
默认线程池，已经由调用方配置的池也不会被替换。
Job builder 同时设置 `retry.retry_scored_errors=false`，保留 CUA 已评分 attempt
不自动重试的行为；通用 Harbor 默认为 `true`，继续按显式异常重试规则处理。

## 当前合同与原生持久会话

Job 声明的 `harness_profile_revision` 必须与当前 profile 源码一致；不接受旧
revision 别名。Driver 必须由 `benchmark_driver_import_path` 显式指定，缺失时报错。

`CuaClaudeSDK` 使用固定 Claude Agent SDK 0.2.157 与 profile 固定的原生 CLI。
SDK 在 Harbor 控制进程中运行，`RemoteStdioTransport` 经 provider 的可信 exec
通道转发原生 stdin/stdout；远端只运行 CLI 和私有字节流转发器。一个原生 CLI
贯穿整个 CUA episode，单个 result 不会销毁后台子进程；真正终态或取消才关闭
会话。显式 AskUserQuestion 和自然用户回合连接同一环境用户端口。

OpenHands 的 AskUserQuestion 在 SDK action schema 中明确声明问题和选项：
问题文本必须非空且互不重复，选项使用带 `label` 和可选 `description` 的对象，
省略选项时允许自由回答。格式错误由 SDK 返回工具校验结果，agent 修正后可继续；
只有通过校验的问题才进入环境用户端口。

原生主动消息通过 `pending_user_messages` / `acknowledge_native_user_message`
接入。SDK 写入不是交付凭据：固定 CLI 回显同一 UUID 和相同内容之后，才产生
`native_accepted` 回执。运行中输入可合并进当前原生回合，不能假定每条消息都会
产生单独 result。来源暂时为空不会结束 episode。传输、消息和结果均不授权时间
快进，授时必须由 guest 内核与运行层的受控执行边界共同决定。

`CuaCodexAppServer` 在用户的 `CODEX_HOME` 中启动原生 Unix socket server，
将 JSONL 透明转为本地 WebSocket 文本帧，使普通 `codex queue` 命令能够提交给
正在运行的同一个 server。`CodexHarnessProfile.transport_python` 必须提供
`websockets.sync.client.unix_connect`；初始化会检查该依赖。适配器仅管理 server
和连接的生命周期，不选择延迟、不生成请求、不自动唤醒 Agent；socket 由原生
Codex 限为当前用户访问。端点已存在时拒绝复用，关闭时回收自己的 server。

Codex 的延迟工作应保留 `exec_command` 的根命令，例如
`sleep 120; TERM=xterm codex queue --thread "$CODEX_THREAD_ID" --message '继续跟进'`，
用较短 `yield_time_ms` 返回原生 session ID。根 shell 退出时，原生 Codex 会
SIGKILL 同进程组的后台子进程，`nohup ... &` 和打印出的 Unix PID 不能保证存活。
原生 session 可跨 turn，但关闭 server 或达到 64 个 session 的软上限时仍可能
被清理。相关说明只加入 Codex 的 developer 指令，不改变其它 harness 的工具约定。

## 运行拓扑

```text
Claude Code
  -> dots-litellm :18080
  -> cc-tito      :18901
  -> model backend
```

Codex 的直连模式不经过上述 gateway：

```text
CuaCodex -> Responses API endpoint
CUA MCP  -> desktop control :5000
```

`CuaNexEnvironment` 设置 `model_gateway_enabled=false` 时不挂载 gateway
ImageVolume、不暴露或探测 `:18080/:18901`，但仍等待 benchmark desktop runtime
就绪。OSS 挂载独立于此开关：runtime profile 允许 default storage 时，继续使用
主线提供的只读挂载，包括 agent 安装缓存。

两个 gateway profile 使用相同的端口和 Claude 入口，但 cc-tito 的行为不同：

| Profile | cc-tito 行为 | Backend API | 训练数据 |
| --- | --- | --- | --- |
| `rollout` | transparent bypass，不进行训练 token 化 | OpenAI-compatible `/v1/chat/completions` | 文本级 JSONL |
| `rl` | tokenizer、multimodal encoding、token-in/token-out 处理 | SGLang `/generate` | 内存中的 Slime Sample，可选 JSONL/Parquet |

OSWorld rollout 另有显式 `--no-tito` 拓扑：dots-litellm 以
`DOTS_GATEWAY_MODE=opus-direct` 连接 native Anthropic/Vertex endpoint，只等待 18080；
它不产生 cc-tito trajectory，且不能用于 `rl`。这是 launcher 的 opt-in 选择，不改变
上述两个默认 profile 的语义。

Job 中的 `environment.kwargs.model_gateway_profile` 是 profile 的权威值。
`NexSandboxEnvironment` 会自动把它注入 gateway 环境变量
`MODEL_GATEWAY_PROFILE`；调用方不需要在 `model_gateway_env` 中重复配置。如果显式
配置了同名环境变量，其值必须与权威值一致，大小写归一化后仍有冲突则在 sandbox
创建前直接失败。该约束避免 Harbor 选择 `rl`、而镜像 entrypoint 实际按 `rollout`
启动的分裂状态。

dots-litellm 在请求进入 cc-tito 前应用截图历史策略。因此
`DOTS_CUA_IMAGE_KEEP_MIN` 和 `DOTS_CUA_IMAGE_KEEP_MAX` 对两个 profile 的
effective request 具有相同语义；cc-tito 不维护第二套 context policy。

## Gateway 启动模式

### 预构建 ImageVolume

NEX 在创建 sandbox 时挂载 `model_gateway_image`。为避免 ImageVolume entrypoint 早于
OSS、日志 bind 和 command plane 就绪，extension 只执行
`/run/proxy/usr/bin/true`；`CuaNexEnvironment._post_create_setup()` 随后执行配置中的
`model_gateway_entrypoint`，记录 PID 和启动日志，并等待两个网关端口。该镜像必须同时
包含兼容版本的 dots-litellm、cc-tito 及其 Python 依赖。`rollout` 和 `rl` 都能使用
这种启动方式；当前 `rl` 只支持这种方式。

`rl` 还需要向 gateway 传入 tokenizer、VE 和多模 encoder 配置。当前 CUA Job 使用
的主要字段为：

- `local_model_path`
- `ve_server_addr`
- `ve_model_name`
- `mm_encoder_server_idl_path`
- `multimodal_image_payload_format`
- `RETURN_LOGPROB=true`

这些路径必须能从 sandbox 内访问。缺少字段、镜像中的两仓版本不兼容，或者镜像
entrypoint 未按 `MODEL_GATEWAY_PROFILE=rl` 启动 cc-tito，都会在 gateway 启动或首个
模型请求时失败。

### 动态双仓源码 bundle

动态源码用于 rollout 开发和评测。ImageVolume 只提供固定 Python/依赖层；sandbox
command plane 可用后，Harbor 上传源码 bundle，并执行 cc-tito 提供的
`.harbor-cc-tito/integrations/cua/mounted-launcher.sh` 启动两个进程。
启动脚本自动加载同目录的 `litellm.yaml`。截图窗口的 `DOTS_CUA_IMAGE_KEEP_MIN/MAX`
和审计目录继续放在 `model_gateway_env`，由 cc-tito 执行；LiteLLM 不再加载截图 callback。

bundle 必须由 dots-litellm 和 cc-tito 两个 checkout 构建，且各自的 tracked tree
必须与 HEAD 一致。
`package_gateway_bundle()` 会：

1. 从两个 checkout 的 HEAD 生成单个 tar.gz；
2. 把 cc-tito 放在 `.harbor-cc-tito/`；
3. 写入 `.harbor-revision` 和 `.harbor-cc-tito-revision`；
4. 在 sandbox 解压前校验 archive SHA-256、路径安全、必需文件和两个 revision。

因此该 archive 是 self-describing bundle。tracked 文件存在未提交修改时会被拒绝，
避免 archive 内容与记录的 HEAD 不一致；untracked 文件不会进入 `git archive`，也
不会进入 bundle。

当前动态源码有以下限制：

- `GatewaySource` 只接受 `model_gateway_profile=rollout`；`rl` 会被拒绝。
- 动态 Git source 会被拒绝。单个 Git URL 无法同时提供 dots-litellm 和 cc-tito，
  即使兼容参数仍保留在接口中也不会进入 fetch 流程。
- 推荐通过 OSWorld/ALE job builder 的两个 `--*-source-checkout` 参数构建 bundle，
  不手工拼装单仓 archive。

动态模式会把 ImageVolume entrypoint 替换为 `/run/proxy/usr/bin/true`，防止镜像内旧
gateway 与源码 launcher 同时监听端口。源码启动完成后，环境按 Job 声明的端口集合等待：
默认为 `18080/18901`，no-Tito 为 `18080`。

## Trajectory 与 artifact

CUA 链路包含用途不同的三类输出：

| 输出 | 产生方式 | Guest 位置或接口 | Harbor/训练侧消费方式 |
| --- | --- | --- | --- |
| rollout 文本轨迹 | cc-tito bypass 每次响应写 JSONL | `/logs/sidecar/*.jsonl` | `CuaNexEnvironment._pre_stop_hook()` 下载到 trial 的 `sidecar/`，用于评测留档和调试 |
| RL token trajectory | cc-tito 内存 trajectory store | `GET :18901/v1/trajectory/sample` | dots-agent 在 `BEFORE_CLEANUP` hook 中读取，写入 `agent/trajectory_sample.json`，并返回 Slime |
| gateway 诊断 artifact | dots-litellm context audit；启用文件保存时的 cc-tito JSONL/Parquet | `/logs/artifacts/dots-context`、`/logs/artifacts/cc-tito` | Harbor 的通用 artifact 下载器回收到 trial 的 `artifacts/` |

RL 的训练样本以 live API 为准，磁盘文件不是 Harbor 返回训练 trajectory 的接口。
`BEFORE_CLEANUP` 在 `environment.stop()` 之前执行，因此该 hook 运行时 sandbox 和
`:18901` 仍然存活。Harbor 本身不调用 `/v1/trajectory/sample`；这个调用属于
dots-agent 的训练集成层。

environment 启动后，Trial 会把 `runtime_metadata()` 返回的字段写入该 attempt 的
result config 副本，同时保持可复用的 Job config 不变。CUA metadata 包含可用的
`sandbox_id`、benchmark、runtime revision、gateway profile/image/entrypoint，以及
动态 bundle 的两仓 revision。`AGENT_START` 和 `BEFORE_CLEANUP` hook 读取的是这个
attempt-local enriched config，因此 dots-agent 能在清理前取得准确的 `sandbox_id`
并访问对应的 `:18901`。metadata 获取失败或字段不可用时不会凭空生成标识。

`/logs/sidecar` 的回收是 best-effort，且独立于 benchmark driver teardown。driver
关闭失败不会阻止 Harbor 尝试下载 sidecar，也不会阻止后续 sandbox 清理。

## Benchmark 支持边界

| Benchmark | Task 形式 | 当前 Harbor 入口 | Gateway profile |
| --- | --- | --- | --- |
| OSWorld V1 | exported path task、inline JSON task | `adapters/osworld/` | `rollout`、`rl` |
| OSWorld V2 | exported path task | `adapters/osworld/` | `rollout`、`rl`；没有 inline schema |
| ALE | exported Linux path task | ALE job builder 与 CuaCodex config | `rollout`、`rl`，或绕过 gateway 的 Codex direct |

OSWorld V2 的“主链路可运行”不代表正式全量评测已完成。V2 仍需要满足其 ABI 的
桌面镜像、完整资产快照，以及部分 task 所需的 evaluator 或 user-simulator 凭据。
ALE 当前维护 Linux 上的 Claude Code gateway 路径和 CuaCodex direct 路径；
其他平台和 agent 不在该 adapter 的维护边界内。

## Host 评分结果校验

Job 的 `environment.kwargs.host_result_validation_mode` 支持两种模式，
dots-agent 训练配置中对应 `env_kwargs.host_result_validation_mode`：

- `task_tests`（默认）：保持原行为。声明 host-result validator schema 的 path task
  在 host evaluator 完成后继续运行 guest tests，并校验分数一致；inline 或未声明
  schema 的任务仍沿用已有 host 直接提交路径。
- `host_only`：仍调用真实 benchmark evaluator，校验 score 为有限的 `[0, 1]` 数值，
  然后由 Harbor 既有 `_verify_on_host()` 在 host 写入 `reward.json` 和评测 stdout。
  不再为结果校验上传 `/tests`、运行 guest `test.sh` 或下载 verifier 目录。

该开关仅从 Job kwargs 读取；task metadata 不能自行关闭校验。未知模式或 path task
未知 validator schema 会报错。evaluator 异常和非法 score 仍然失败，不会返回成功分数。

runtime metadata 同时记录配置的 `host_result_validation_mode` 和实际路径
`host_result_validation_effective_mode`，后者也能区分默认模式下的 inline/legacy 行为。

训练 recipe 可显式设置：

```yaml
env_kwargs:
  host_result_validation_mode: host_only
```

正式评测不设置该字段即可保留默认行为。该选项只去掉 evaluator 之后的 guest
结果校验；evaluator 自身访问 sandbox、agent 日志回收、artifact 下载和清理仍会运行。

## 运行超时

- `before_agent_timeout_sec` 限制 `environment.before_agent()`，其中包括 runtime
  provision、benchmark setup 和 agent runtime preparation。Job 未设置时读取
  `HARBOR_BEFORE_AGENT_TIMEOUT_SEC`，两者都未设置时默认 `1800` 秒。该值必须为正数；
  超时后 Trial 仍进入 `BEFORE_CLEANUP` 和 environment stop。

## Trial 生命周期

与 trajectory 相关的顺序为：

```text
sandbox create
  -> prebuilt gateway entrypoint 或 dynamic bundle launcher
  -> wait :18080 and :18901
  -> benchmark setup（before_agent timeout）
  -> agent run
  -> host verification
  -> download /logs/artifacts
  -> BEFORE_CLEANUP hooks（dots-agent 读取 RL sample）
  -> environment pre-stop（下载 /logs/sidecar，关闭 driver）
  -> delete or retain sandbox
```

该顺序保证 RL sample 在 proxy 退出前读取，也保证 rollout sidecar 在 sandbox 删除前
回收。agent timeout、非零退出或 verifier 异常会记录在 trial result 中；最终清理仍
进入同一个 `BEFORE_CLEANUP` 和 environment stop 路径。

## rollout 模型请求参数

`harbor_cua.gateway_request` 提供 ALE / OSWorld 启动器共用的
`--reasoning-effort` 与 `--user-id`。只将显式值编码到 cc-tito 的启动环境
`EXTRA_BODY`，省略时不添加字段，不写入 Claude Code CLI effort。
NEX 将它放入 `environment.kwargs.model_gateway_env`；ALE ECS 在启动 host
sidecar 前设置环境，并将请求设置纳入共享 sidecar 的复用检查。

这些入口只覆盖 cc-tito bypass rollout/eval，RL、OSWorld `--no-tito` 和 ALE
私有 Codex Responses 路径不接受它们。ECS 资源身份独立使用 `--ecs-user-id`，
持久 Job 字段仍为 `environment.kwargs.user_id`。已有 Job 的 agent effort 读取
逻辑保持兼容。

cc-tito 默认过滤入站 `reasoning_effort`，再用 `EXTRA_BODY` 补齐最终请求缺失的
顶层字段；若另行配置 bypass 入站字段放行名单，已保留的入站值优先。对于手写
NEX Job，`model_gateway_secret_env.EXTRA_BODY` 仍按原规则覆盖同名普通环境变量，
因此不要同时用该机制覆盖启动器生成的模型参数。
