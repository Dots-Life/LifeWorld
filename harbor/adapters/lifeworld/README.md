# LifeWorld native CUA

LifeWorld gives the Agent an ordinary Linux desktop inside a UML guest. Harbor
provisions the local Linux host runtime and starts an isolated World Engine
container for that Trial. The Agent can use the desktop, shell and configured
products; World state, control APIs, verifier data and deployment credentials
stay outside its OS.

## Startup and ownership

`LifeWorldCuaEnvironment.start()` prepares the carrier, deploys the pinned native
bundle and Engine, boots the guest, and initializes its products and Persona.
Harbor then validates the preinstalled harness. `before_agent()` checks the final
desktop presentation, including a visible browser start page for website tasks.
The first actual task input receipt completes native bootstrap ownership.

The current runtime uses these boundaries:

```text
Harbor controller
  ├─ Local Linux host runtime
  │    ├─ native host daemon / process and network devices
  │    ├─ private native control and CUA endpoints
  │    └─ UML guest, ordinary UID 1000
  │         ├─ native harness, shell, desktop and MCP clients
  │         └─ isolated network namespace
  │              ├─ product gateway :80
  │              └─ model gateway :8000
  └─ Docker Engine ──> World Engine container
                        ├─ configured product gateway :8082
                        ├─ private native-time gateway :8083
                        └─ Engine public/control listeners, container-internal
```

The namespace has no default route. Its policy permits only explicitly configured
gateway addresses, ports and protocols; management, metadata and other targets
are denied. Product and model relays do not forward World control routes.
The native-time listener has a separate controller token and is never exposed on
the guest gateway. Guest processes cannot change host network policy.

## Images and provisioning

The Linux host provides the trusted runtime's dependencies, including network
namespace and nftables privileges. Its management CUA endpoint is used during
host preparation; Agent commands and file operations use the attached native
guest instead. `NativeCarrier` verifies carrier ownership before lifecycle
commands and resets the carrier state when releasing it.

The repository owns the guest build under `guest/` and the host runtime under
`engine/lifeworld/time_runtime/`. Build inputs, harness versions, source digests
and artifacts are pinned. The native bundle includes portable host Python, host
libraries, kernel, desktop rootfs and both devices. `native_bundle` must provide
its URL and SHA-256. Artifacts and network policy are prepared before binding
the World clock. World provisioning and host preparation run concurrently, and
both must succeed before the guest starts.

The guest image contains Chrome, Xfce/Xvfb, ordinary Linux programs and the fixed
Claude Code, Codex, OpenCode and OpenHands clients. Runtime setup validates their
versions and source identity; a missing dependency fails instead of downloading
or installing one after binding. MCP installation scripts in this directory are
image-build entry points. Their launchers run as ordinary users without setgid
privilege or control credentials.

## Time, processes and files

The native Linux clock and kernel waits share the World timeline through the
kernel/device scheduling protocol. Ordinary `date`, `sleep`, Python and browser
waits remain OS operations. The controller does not infer time authorization from
process listings or model traffic. Evaluation budgets, cloud operations and
recording deadlines use the host monotonic clock.

While the guest is idle and has no external or unknown wait, a discrete jump
stops at the next World event or the next armed `nanosleep`, timerfd, or POSIX
timer. Scheduler ticks and `poll`/`epoll` timeouts are not separate stops; they
expire once when that cut is reached. In-flight model and other external
requests stay on the host clock. Harbor still exposes no wait or advance tool.

The guest process channel owns stdin, output acknowledgement, process identity,
cancellation and exit receipts. The shared `harbor-cua` layer owns native harness
sessions, tools, questions and conversation turns. LifeWorld connects those
interfaces to the user Actor and source World timestamps without adding a
separate Agent job or time-control tool.

Persona uploads and live downloads execute as the guest user through native
channels. After the episode's main process exits, the kernel freezes user
processes and flushes/freezes ext4. Collection then reads the frozen COW disk in a
private host mount namespace without executing or thawing the guest. Exit,
filesystem freeze and host finalization retain their distinct actual timestamps.
Harbor collects artifacts before releasing the carrier.

## Engine and task contract

Engine task files and persistent state remain on the trusted side. The product
gateway exposes only the task's configured application interfaces. Native time
uses the private `/native-time/bind`, `/native-time/state` and
`/native-time/settle` protocol. Verifier collection uses the private controller
channel, including the committed `/persisted-state` snapshot.

Use matching World Engine and Harbor `lifeworld-v2.2` sources, image and bundle.
The World Engine launcher `harbor/scripts/run_cua_demo.sh` renders the current
configuration. The Agent user is `user` (UID 1000); compiled task interfaces must
match the environment's exact desktop/application MCP registrations. Deployment
configuration and credentials must never be copied into the guest or Task.

## Trajectories and validation

The native Claude stream is mirrored to `agent/claude-code.events.jsonl`, with
its source times in `agent/claude-code.events.timing.jsonl`. Canonical observations
and `agent/trajectory.json` retain World timestamps and source identity; host
observation times are separate. Missing source time fails collection instead of
being replaced with the current clock. Only explicit screenshot actions produce
Agent screenshot observations; host desktop recording has its own sampling path.

The current ECS engineering probes cover desktop operation, relay and network
boundaries, native transfer, frozen files/directories and cleanup. Those probes
use explicit fixtures and do not establish a real model Trial. Deployment,
actual Trial evidence and remaining profile/performance coverage are recorded in
the World Engine repository's `doc/v2.2/00_infrastructure_review.md` and its
linked evidence.

Production scoring requires the current declarative evaluation contract and
host-side verifier. It fails closed when evaluation inputs are absent or
malformed; there is no fixed reward or alternate scoring path.
