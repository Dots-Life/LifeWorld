# Native guest desktop image

This is the single guest image path for the native time provider. A Linux host machine
is its trusted host; the Agent desktop and processes live inside the UML guest.
The image contains no World service, provider credential, Harbor budget monitor,
sleep wrapper, wall-clock daemon or persistent external VNC control connection.

The primary harness keeps its run-scoped model credential so its own model client
can work, but `/usr/bin/bash`, `/usr/bin/dash` and `/usr/bin/sh` are fixed setuid
launchers. For UID 1000 they enter `user-1000.slice/vte-spawn-1.scope`, remove model and
service credentials from the child environment, drop root, and execute the
original shell stored outside the harness-visible path. The guest kernel denies
`work_cli` access to `/proc/*/environ` and `/proc/*/mem`, so tool children cannot
recover the parent harness credential through procfs. Direct execution of the
stored shell from the primary `work` cgroup is also denied.

The root-owned `app-connector` launcher is setuid only to move itself from a
shell-created `work_cli` process into the trusted `computer-session` cgroup
before dropping back to UID 1000 and starting Node. This keeps ordinary shell
traffic outside product routes while allowing harness-owned MCP children,
including OpenHands SDK subprocesses, to reach the sealed application gateway.

`sources.json` pins Ubuntu 22.04 packages, archive trust keys, Chrome, Node,
all harness archives, the SDK requirements lock and the native CUA client sources.
OpenClaw 2026.4.15 and DSH 0.1.0-rc.7 are installed from the complete npm locks
in `node_harnesses/`, with lifecycle scripts disabled. The pinned OpenClaw
Cron correction and protected observation/contact clients are included in the
installation receipt. See [the v3.1 adaptation record](../../doc/v3.1/03_openclaw_dsh_adaptation.md).

Unavailable or changed dependencies fail the build. Use a dedicated root build
process with debootstrap, the pinned Ubuntu keyring, GPG, tar and mkfs.ext4:

Desktop SVG icons require both pinned `librsvg2-2` and `librsvg2-common` packages.
`assemble_image.py` now decodes an SVG with GdkPixbuf before sealing the image;
Chrome rendering an icon is insufficient to prove that Xfce can render it.
Prepared roots made before these dependencies were added must be rebuilt with
the current lock. Harbor also decodes every installed website icon and writes
its absolute file path into both desktop and application-menu launchers.

```sh
python bootstrap.py --output /build/desktop/rootfs \
  --keyring /usr/share/keyrings/ubuntu-archive-keyring.gpg \
  --debootstrap /usr/sbin/debootstrap \
  --download-cache /persistent/desktop/downloads
python install_harnesses.py --prepared-root /build/desktop/rootfs \
  --harbor-root /source/dots-harbor \
  --download-cache /build/desktop/downloads/harnesses
# Optional real CPU software; selects exact recipes, before image sealing.
python install_software.py --prepared-root /build/desktop/rootfs \
  --package /source/world-engine/packages/native-software/ffmpeg/ubuntu22.04-4.4.2 \
  --package /source/world-engine/packages/native-software/blender/ubuntu22.04-3.0.1 \
  --download-cache /persistent/desktop/native-software
python assemble_image.py --prepared-root /build/desktop/rootfs \
  --harbor-root /source/dots-harbor \
  --guest-server /source/world-engine/lifeworld/time_runtime/guest_process.py \
  --output /build/desktop/artifacts
```

The artifact is an 8 GiB sparse ext4 image plus `rootfs.json`, including byte
digest, source digests and installed package versions. The provider must verify
the digest and create its own writable copy/COW before boot. Never put a Task or
an author account into the shared base image.

The unpacked build tree requires a local filesystem supporting device nodes;
CPFS is suitable for the final image and download cache. Package downloads use
the exact SHA-256 and size from APT's verified signed indexes, with eight bounded
download workers. All archives are retained in the external cache with
`package-artifacts.json`; installation uses `--no-download`. Cached inputs are
verified again before reuse. Archive downloads are published only after digest
verification, so an interrupted download cannot become a valid build input.

The current image ABI is x86_64, UID/GID 1000, `/home/user`, Python 3.10, Tk 8.6,
GTK 3 / WebKit2 4.1, Xvfb 1280×720 and Xfce. `init.py` starts local X11 and D-Bus,
then the root-protected `harbor-control` virtio process endpoint. All evaluated
processes run as the ordinary user. Standard OS programs remain unwrapped.

Host CUA screenshot/input uses this process endpoint to execute ordinary desktop
programs. Recording cadence and evaluation deadlines stay on the host. Device
failure stops the guest; init never silently recreates a lost conversation.

The local desktop CLI prewarms separate persistent X11 workers for observation
and input. Xlib is initialized for the clipboard thread. Pointer input uses
XTest on the established connection and queues complete press/release pairs;
it does not launch xdotool and sleep between button transitions. Server grabs
do not block this XTest input client. Ordinary subprocess limits and a
90-second guest-clock deadline remain; cancellation joins owned work and never
replays input. Read-only observations may recover only after the old worker is
reaped, using a new explicit request and a bounded failure count.

Background recording is disabled by default. Optional capture and encoding
failures do not invalidate a Trial; native kernel/clock failures still do.
No cached frame or replacement desktop is reported as a fresh observation.

Boot and GUI verification are separate from sealing an image. A successful build
is not proof of provider isolation, native time admission or a successful Trial.

The desktop MCP returns a 1280×720 PNG from the 1280×720 display. Its resize path
requires ImageMagick; `sources.json` pins its complete package closure. Sealing
executes the actual JavaScript resize implementation against a generated PNG
and verifies the output dimensions. Provider acceptance must additionally call
the real MCP screenshot tool against the running X11 desktop.

On an owned ECS carrier, the trusted host daemon prepares `vm.max_map_count`
before binding the World. The required limit is the larger of 1,048,576 and one
mapping per configured 4 KiB guest page plus 65,536 mappings. Existing higher
limits are preserved. An unapplied or forbidden change fails startup explicitly;
the before/required/after values are recorded in `host-resources.json`. UML can
exhaust a distribution's approximately 65,530 mappings while host RAM remains
available. The carrier is marked dirty and reset when released. This host
capacity setting does not participate in guest time admission.

## Preinstalled native harnesses

`install_harnesses.py` runs before the guest is bound to any Trial. It downloads
only pinned build inputs, verifies SHA-256 before extraction, and never installs
from the host's Python environment, npm configuration, account or credential
files. Child processes receive only the declared PATH and LANG. The download
cache is outside the image; temporary uv and requirements staging is removed.

The current image contains:

| Command / path | Fixed version |
| --- | --- |
| `/usr/local/bin/claude` | 2.1.170, pinned official Linux x64 input plus the build-time native correction below |
| `/usr/local/bin/codex` | 0.153.4, official wrapper and Linux x64 resources |
| `/usr/local/bin/opencode` | 1.18.31, official Linux x64 native package |
| `/opt/openhands-sdk-venv/bin/python` | Python 3.13.7; SDK and tools 1.49.2 |

OpenHands uses its own interpreter at
`/opt/harbor-sdk-python/cpython-3.13.7-linux-x86_64-gnu`. The venv is created inside
the guest chroot, so its interpreter links and script shebangs use guest paths.
The desktop retains `/usr/bin/python3` and its Python 3.10 GTK/Tk packages. The
180 SDK dependencies are installed with the exact hashed requirements using
`uv pip sync --require-hashes`; `uv pip check` and SDK/tool imports must pass.
The pinned uv executable is build-only and is removed from the guest afterward.

`/usr/local/lib/harbor/cua/{openhands_sdk_client.py,opencode_http_client.py}` and
`openhands-requirements.txt` are root-owned mode 0444. The image builder validates
their source hashes; `/usr/local/share/harbor/harnesses.json` records the installed
versions and input digests. The OpenHands adapter uploads its current managed
client and helper files into a run-scoped directory before starting the session,
and checks the preinstalled SDK version. Changes to that client require matching
host and guest protocol code, but do not require replacing the SDK or rootfs.
The adapter does not install missing SDK dependencies after binding.

The installer validates the native CLI archive hashes and package metadata.
Claude's `claude-background-patch.json` corrects the upstream headless turn drain:
while streaming input stays open, a background Bash job no longer keeps an
already delivered turn busy and prevents native Cron from firing. Native task
notifications and agent/workflow waits remain intact. If input closes after a
delivered turn, the original drain owner still grants its five-second Bash grace
before cleanup. No controller sends a substitute timer prompt or interrupt.
The same pinned correction keeps ordinary shell `grep` on the image's GNU grep.
Claude's embedded ugrep 7.5.0 repeatedly retries permanent read errors such as
`EPERM` from `/proc/*/timerslack_ns`; a recursive search can therefore leave a
busy background process that prevents idle fast-forward. The shell snapshot
clears the captured grep function instead of replacing system grep. Patterns,
paths, permission checks, exit codes and background ownership remain ordinary
shell behavior; native find and rg keep their existing implementations. No
process is killed to make time advance and no CPU owner is ignored.
`claude_background_patch.py` accepts only the locked upstream/output binary
hashes, checks exact source matches and preserves executable length. The source
lock pins both correction files, and `harnesses.json.native_patches.claude`
records the upstream and corrected binary hashes. Changes to the upstream
executable require a new reviewed correction and real native probes.

OpenCode's standard `run --attach http://127.0.0.1:18431 -s SESSION MESSAGE`
can resume the current desktop conversation from an ordinary background shell.
The local session gateway forwards text continuations to the authenticated
native server and streams its events. Its scope is the conversation registered
by the trusted client; configuration reads expose only the disabled sharing
setting. Administrative configuration, authentication, terminal creation,
other conversations and permission grants are unavailable through this entry.
The native server administrator password and model/platform credentials remain
private and are still removed from shell environments. The gateway never
creates a timer or supplies a continuation prompt on the agent's behalf.

Claude and OpenCode use Bun standalone executables and require a real
`/proc/self/exe`, so a plain chroot without procfs is not a CLI boot test. The
native UML boot probe must run all three `--version` commands before sealing;
the builder must not fabricate procfs or borrow the host's procfs to pass this
check. The installed SDK and system-Python probes do run inside the chroot.
Repeating the installer restores the same pinned harness trees and synchronizes
the SDK environment; it never seals the rootfs or starts a Trial.

For a pinned Claude native repair or a locked client-source update, an existing
verified, unbound image can be maintained offline with `update_harness_image.py`.
Provide the previous `sources.json`, exact base image SHA-256 and an explicit
`--download-cache` outside the guest. The builder verifies the old Claude bytes
against that base lock and its installation receipt, then extracts the locked
upstream archive and applies the same complete current correction as the full
installer. Previously corrected binaries are never additional accepted inputs
to the current correction. The builder verifies the new file hashes, preserves
the base image, updates only declared files and the protected harness receipt,
and checks the resulting ext4 filesystem.
Its `image-update.json` lists every changed file and requires a native boot
probe. This is not a full distro or SDK rebuild: package changes, other harness
changes, upstream Claude upgrades, and removal of locked client files are
rejected and require the full assembly path above.
New hash-locked client modules may be added only when their declared paths are
absent in the verified base. They receive the same protected ownership, mode,
timestamp normalization and installation receipt as existing clients.

```sh
python update_harness_image.py --base-image /build/previous/rootfs.ext4 \
  --base-sha256 VERIFIED_BASE_IMAGE_SHA256 \
  --base-sources /build/previous/sources.json \
  --download-cache /build/desktop/downloads/harnesses \
  --harbor-root /source/dots-harbor --output /build/updated-harness-image
```

## Common desktop applications

The signed Ubuntu base now contains nine additional GUI entry points: LibreOffice
Writer, Calc, Impress and Draw, Evince, Mousepad, Ristretto, Xarchiver and Galculator.
Chrome, Thunar and the terminal remain available. The four office modes are counted
separately; the office start center and settings dialogs are not extra products.
These are ordinary programs over the user's files, with no required online login.

`sources.json` pins all 655 distro packages. This adds 114 packages, including
the ordinary `cron` daemon used for persistent scheduled jobs, and explicitly
updates the two Poppler packages to 22.02.0-2ubuntu0.14 for Evince's matched library
ABI. Every other previous package version stays pinned. The GUI programs are part
of the common image, not declarations in the existing CLI-only native-software
recipe interface.

`desktop_products.py` retains the distro launch commands, installs Chinese desktop
labels and decoded absolute icon paths, and selects 23 ordinary file associations.
The builder validates these as UID 1000, including the actual GdkPixbuf decoder,
`xdg-mime`, Chinese translation catalogs and CJK font selection. The image has no
mail account/backend, so Xfce's unconfigured generic mail selector is hidden.
The sealed image retains a root-private installation receipt; no build test files
or benchmark controls are added to the user's documents.

`tests/probes/native_desktop_products.mjs` is a separate bounded GUI acceptance
fixture for an owned native guest. It exercises actual document conversions,
GUI text/spreadsheet writes, screenshots, archive extraction and a calculator
result. A plain chroot lacks a real process filesystem and is not a valid
LibreOffice GUI boot test. Do not borrow the host's procfs to claim acceptance.

## PDF tools

The package lock includes Poppler (`pdfinfo`, `pdftotext`, `pdftoppm`, and CJK
character maps) and Tesseract with `eng`, `chi_sim`, and orientation data. These
are ordinary desktop tools available to every harness. Text extraction does not
silently OCR scans; the agent can render selected pages and explicitly OCR or
inspect their images. The Claude PDF PreToolUse hook is installed alongside the
other pinned native helpers and runs as the desktop user with system Python.
Only connections whose native PDF capability failed or was not declared use the
hook; verified Anthropic native PDF input remains available.

Real software selection, private inventory and startup acceptance are documented
in [native software packages](../../packages/native-software/README.md).

The image builder applies the pinned Xvfb `EnqueueEvent` correction before
sealing. Xserver 21.1.4 copies the full `InternalEvent` union from an AccessX
stack `DeviceEvent`; upstream commit `2ef5ef57bd37a8bec2ac454053b283c6f87c3b40`
fixes this over-read by copying the event's declared byte length. The build-time
backport preserves the locked Ubuntu ELF and its other distro fixes, checks the
complete input/output SHA-256 and exact instructions, and installs a root-owned
read-only provenance receipt. It changes neither XTest semantics nor the native
scheduler. `update_xvfb_image.py` can produce a separately hashed copy of an
unbound image; neither path patches an active Guest or accepts an unknown ELF.

`update_boot_image.py` replaces only the protected boot programs
(`/usr/sbin/init` and `/usr/local/lib/desktop-helpers/private/*.py`) in an
offline copy of a verified image. Every replaced file must still hold the bytes
recorded in the base `rootfs.json`; the output carries an updated `rootfs.json`
and `image-update.json`. Package, harness or other file changes require full
assembly. It was used for native-r198 (FamilyWild X11 cookie, public product
addresses) together with a rebuilt kernel.

## Guest identity and product network (v3.6 F-11, F-1)

- The X11 cookie is registered in FamilyWild form (`xauth nmerge`, family
  `ffff`, empty address), so renaming the machine to the owner's hostname at
  product setup does not lock out X clients.
- Product websites resolve to one or two stable, distinct addresses per domain
  in 104.24.0.0/16, 52.84.0.0/16, and 151.101.0.0/16 (`guest_setup.product_addresses`). The
  trusted host's run-local namespace routes those blocks over the gateway link
  and DNATs TCP 80/443 to the gateway; the filter still admits only gateway
  ports. If the carrier cannot install the NAT table the guest falls back to
  the gateway address. `*.home.arpa` LAN names keep the gateway address.
- Shell processes reach product websites over HTTP(S) like the browser; the
  product CA is in the system bundle (`/etc/ssl/certs/ca-certificates.crt`),
  so curl, wget, OpenSSL and Python verify it. The guest kernel still denies
  shells the installed-client bridge ports (19000-19999), the model port for
  tool children, and the product private files (client sessions, browser
  profile, connector catalogue, resolver table).

For a dependency-preserving Engine source build, set `ENGINE_BASE_IMAGE` to an
existing immutable `image@sha256:<64 hex>` reference when invoking
`harbor/scripts/build_engine_image.sh`. The base digest participates in the
content tag. With no override, the current upstream dependency build is retained.
An override inherits the chosen base's dependencies and must be validated against
the task's compiled wheel/ABI locks before use.
