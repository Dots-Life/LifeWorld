<div align="center">

🌐 **English** | [中文](README.zh-CN.md)

<img src="assets/lifeworld-logo-v2.gif" width="380" alt="LifeWorld" />

**An Executable Simulated Living Environment for Personal Agents**

<p align="center">
  <a href="https://dots-life.github.io/LifeWorld/">
    <img src="https://img.shields.io/badge/Website-LifeWorld-0D5C54?style=flat-square&logo=googlechrome&logoColor=white" alt="Project Website" />
  </a>
  <a href="https://dots-life.github.io/LifeWorld/tasks.html">
    <img src="https://img.shields.io/badge/Task%20Gallery-21%20Scenarios-1E6F5C?style=flat-square&logo=gitbook&logoColor=white" alt="Task Gallery" />
  </a>
  <a href="https://huggingface.co/datasets/Dots-Life/LifeWorld">
    <img src="https://img.shields.io/badge/Dataset-Hugging%20Face-FFD21E?style=flat-square&logo=huggingface&logoColor=black" alt="Hugging Face Dataset" />
  </a>
  <a href="https://github.com/Dots-Life/LifeWorld">
    <img src="https://img.shields.io/badge/Code-GitHub-181717?style=flat-square&logo=github&logoColor=white" alt="GitHub Repository" />
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-Apache--2.0-2563EB?style=flat-square&logo=apache&logoColor=white" alt="Apache-2.0 License" />
  </a>
</p>

🌐 [Website](https://dots-life.github.io/LifeWorld/) · 🗂️ [Task Gallery](https://dots-life.github.io/LifeWorld/tasks.html) · 🤗 [Dataset](https://huggingface.co/datasets/Dots-Life/LifeWorld) · 💻 [Source Code](https://github.com/Dots-Life/LifeWorld)

</div>

---

## Introduction

Everyday tasks delegated to a personal agent often extend well beyond isolated computer operations. Complex errands can involve gathering information across multiple applications, coordinating with several parties, waiting on external business processes, and adapting to external state that evolves mid-task. Unlike traditional computer sandboxes, outcomes depend not only on what the agent does on the computer, but also on how people, institutions, and business services outside the computer respond.

**LifeWorld** is an executable simulated living environment for personal agents. It connects a physically isolated Linux desktop sandbox to a continuously running simulated external world. While the agent works through ordinary applications on its computer, the world outside advances independently: virtual time progresses, simulated people and institutions process requests according to their respective roles and permissions, and external events arrive asynchronously through standard application channels. The agent must schedule its own waits and follow-up checks, incorporate newly arriving information, and carry long-running errands through to completion on the user's behalf.

LifeWorld targets long-horizon everyday tasks involving multi-step execution, cross-application coordination, asynchronous external interaction, and evolving world state, providing a controlled and reproducible environment for studying and training personal agents.

## Core Mechanisms

### 1. Asynchrony: Virtual Passing World Time

In LifeWorld, the World Engine runs independently on its own timeline outside the computer rather than waiting synchronously on the agent. Many everyday errands involve unavoidable waiting periods—emails take time to receive replies, packages require transit time, appointments await confirmation, and financial transactions may take hours or days to settle. Even when the agent takes no action, external events continue to unfold over time and update business records across connected applications.

LifeWorld maintains a unified virtual world clock synchronized with the guest operating system clock inside the agent's virtual computer. While the agent is actively working, virtual time advances at a 1:1 ratio with wall-clock time. Once the agent enters a safe idle state, the World Engine automatically fast-forwards virtual time and updates the guest OS clock in lockstep, allowing external events that span hours or days to unfold within a compact evaluation run.

The World Engine never wakes the agent or performs follow-ups on its behalf. The agent must rely on its own scheduled tasks, cron jobs, polling scripts, or wait mechanisms to re-check external state at appropriate times and advance unfinished work.

### 2. Realism: Authentic Business Logic, UIs & Bounded NPCs

On the application side, LifeWorld reproduces faithful everyday user interfaces and stateful cross-application business logic rather than collapsing complex errands into simplified task-specific shortcuts. Each service exposes interfaces aligned with its real-world counterpart—mail, calendar, and office form suites provide both GUI and CLI/MCP access, while consumer and civic websites operate as stateful web GUIs—preserving real operational constraints and cross-app dependencies.

On the human and institutional side, LifeWorld represents external counterparts—such as merchants, clinic receptionists, couriers, colleagues, landlords, and personal contacts—as independent, bounded, and controllable simulated actors (NPCs).

Each simulated actor has an explicit identity, operational responsibility, and permission boundary, and can view or act only on the records and tools authorized for that role. For example, clinic staff can process prescription records, but cannot access a courier's shipment system. Distinct institutions do not share internal state by default; instead, they interact only through authorized business channels.

Replies from simulated actors are delivered asynchronously through ordinary email, messaging, or business web portals, and are never injected directly into the agent's context. The agent must actively check the relevant applications to retrieve and interpret updates.

### 3. Scalability: Modular Assembly & Consistent History

LifeWorld packages applications, organizations, personas, world facts (such as neighborhood geography, local venues and institutions, and public background information), and tasks as independent reusable modules that can be composed into diverse everyday scenarios on demand without rebuilding the underlying desktop image.

Before a task begins, LifeWorld constructs a complete initial environment across the selected applications. Rather than inserting static rows directly into database tables, initialization replays pre-handoff events in chronological order by calling each application's real interfaces and APIs, letting each service validate and persist state through its own business logic.

This produces coherent, cross-application lived-in state from the outset—for instance, a reservation mentioned in an email corresponds to the exact same booking, date, and participants in both the booking service and the calendar.

What the agent receives at handoff is neither a blank machine nor a set of disconnected mock fixtures, but a virtual computer populated with a consistent personal history. At the same time, the system records a read-only snapshot of the initial handoff state so that downstream evaluation measures the actual state changes produced during execution.

### 4. Runtime Isolation

LifeWorld separates the agent's workspace from the external world infrastructure. The agent operates a standard Linux desktop virtual machine—equipped with a desktop, browser, terminal, local files, and everyday applications—that is physically isolated from the World Engine, backend databases, simulated actor prompts, and internal control services.

The agent can reach external services only through the domains, user interfaces, or official tool interfaces normally exposed by each application, and cannot inspect or mutate underlying world state directly. This prevents shortcuts into internal simulation logic and preserves a realistic boundary between agent actions and environment execution.

Physical isolation also decouples the agent's runtime environment from the infrastructure responsible for advancing world time and maintaining application state.

---

## Applications and Environment

LifeWorld provides stateful applications spanning multiple domains of everyday life. Each application runs its own domain logic while sharing a unified virtual clock and cross-application service layer.

| **Category** | **Packages (Suite + Extra = Total)** | **Representative Applications** | **Access Mode** |
| --- | :---: | --- | --- |
| **Mail, Calendar & Docs** | 4 + 7 = 11 | MailHub (email client), Calendar (schedule & reminders), FormCraft (office form suite), BlockDock; plus PlanFlow, SketchBoard, TeamChat, CloudCRM, CipherDrive | MailHub / Calendar / FormCraft: GUI + CLI/MCP; others: GUI |
| **Shopping & E-commerce** | 7 + 33 = 40 | ApexRetail, HearthLoft, KuroBasics, NordHome, TrailPeak, PageHarbor Books, PawHaven; plus Solis Devices, VoltDepot, RedCircle Mart, Atelier Nord, Lumina Electronics, LensDepot Photo Video, BuildYard Home, Spectacle & Co., etc. | GUI |
| **Travel, Maps & Automotive** | 15 + 18 = 33 | AtlasWay Maps, SkyPulse Weather, StayNest, GrandCrest Hotels, Horizon Airways, SkyTrack, ParkPass Reservations, SwiftParcel; plus HarborStays, VoyageDesk, Meridian Airlines, RailCorridor, Wayfarer Reviews, DriveLot, CourierLink Freight, etc. | GUI |
| **Dining, Grocery & Local Services** | 10 + 26 = 36 | GreenBasket, EastMarket Grocers, TableLine, HearthRecipes, FreshCrate, ProCraft Local, GatherPass, CircleUp; plus Pantry Grocer, Pan & Ladle, ValueBox Meals, LeaseGrid, Crestline Realty, LocalBoard, CampusFlat, etc. | GUI |
| **Finance, Budgeting & Billing** | 8 + 9 = 17 | ClearLedger, ExpenseFlow, BudgetWise, Public Market Filings, Metro Stock Exchange, Optix Exchange, CloudForge Console; plus HarborBank, Meridian Card Services, VaultBank, TickerDesk Finance, MarketWire Finance, Nimbus Cloud, etc. | GUI |
| **Healthcare & Pharmacy** | 4 + 5 = 9 | CarePoint Pharmacy, MedIndex, CareFinder, WellGuide; plus PulseHealth, CradleGuide, MedDirectory Care, DermaBlend Studio, National Health Index | GUI |
| **Legal, Tax & Civic Services** | 7 + 5 = 12 | ClauseCraft, CivicTrust Bureau, CivicBridge Immigration Services, Federal Tax Refund Tracker, Pacific State Portal, Commonwealth Motor Registry, BorderGuide Customs Portal; plus SeniorCare Health Plan, Midwest State Services, Federal Legal Archive, CivicPortal UK, CivicFund Local | GUI |
| **Education, Research & Careers** | 13 + 22 = 35 | SkillBridge, CourseHub LMS, Bayview University, Redwood University, OpenPreprint, NeuralSymp Conference, DataArena, ProLink, SwiftApply; plus GitVault, ModelHub AI, MetricTrace ML, IdeaStage Talks, Great Lakes University, HirePulse, etc. | GUI |
| **News, Community & Media** | 7 + 24 = 31 | Meridian News, StadiumPulse, QuillPress, InkStream, SoundLoom, ArcadeForge, TabletopVault; plus VidStream, FilmIndex, AnimeStream, Marquee Cinemas, SeatMarket, GrandBoard Chess, PixelRank, LoreHub, etc. | GUI |
| **Total** | **75 + 149 = 224** | **75 apps bundled in `lifeworld-en-compliance` + 149 additional migrated packages in `lifeworld-apps-extra-compliance` (plus local `Documents` / `Downloads`)** | **Matched to real-world counterparts (3 dual-mode + 221 GUI)** |

All applications are accessed from the agent's virtual computer, and **the interfaces each application exposes follow a single standard: alignment with real-world counterparts**. Services whose real-world counterparts (such as Gmail, Google Calendar, and office document suites) already offer mature API, CLI, or MCP ecosystems—specifically `MailHub`, `Calendar`, and `FormCraft`—expose both GUI and CLI/MCP interfaces; external websites and consumer platforms that serve individual users through the browser in real life are likewise exposed as stateful web applications via GUI, neither stripping away tool interfaces that exist in practice nor inventing shortcut APIs that do not.

These applications closely mirror real-world counterparts in interface layout, business rules, and operational workflows. The simulated environment provides controlled state transitions and reproducible execution conditions without collapsing multi-step workflows into simplified task-specific calls, preserving realistic operational constraints, dependencies, and coordination complexity.

Applications, organizations, personas, world facts, and tasks are modularly encapsulated so scenarios can be freely combined without rebuilding the underlying desktop image.

### Open-Source Migration & Fictionalization Compliance

The web and desktop environments in LifeWorld are migrated and adapted from open-source ecosystems including **WebHarbor**, **WebsiteBench**, and **OSWorld** (alongside open-source community applications), preserving realistic stateful user interfaces and workflow complexity. To avoid trademark, copyright, and licensing risks, we have systematically fictionalized and audited all publicly released assets:

- **De-branding (Re-skinning):** Replaced real trademarks, logos, and official domains with fictional brands and domains (e.g., Airbnb → StayNest, IKEA → NordHome, Chase → HarborBank, USCIS → CivicBridge).
- **High-risk asset replacement:** Replaced commercial fonts with SIL OFL 1.1 open-source fonts (Liberation / Inter / Noto / Roboto), replaced scraped imagery/videos/logos with procedural or synthetic assets, and replaced all 1,263 retained third-party PDFs with clean synthetic de-branded PDFs.
- **Upstream license provenance:** Verified upstream open-source licenses (WebsiteBench Apache-2.0, OSWorld-V2 Apache-2.0, Excalidraw MIT) and documented full per-upstream attribution and pending confirmation items in [`THIRD_PARTY_LICENSES.md`](THIRD_PARTY_LICENSES.md).

## Public Task Suite

The **initial public task suite** contains 21 long-horizon tasks spanning 6 principals across 6 cities, with simulated world-time windows ranging from 6 to 105 hours per task.

The core task suite archive (`lifeworld-en-compliance.tar.zst`) ships with 75 independently packaged web and desktop applications to keep benchmark downloads compact. In addition, an optional companion app registry (`lifeworld-apps-extra-compliance.tar.zst`) releases **149 additional migrated packages**—bringing the total public environment ecosystem to **224 reusable web and desktop packages** for custom scenario authoring.

| **Principal** | **City** | **Tasks** | **Time Window** | **Representative Scenarios** |
| --- | --- | :---: | :---: | --- |
| Hannah Mercer | New York | 6 | 31.5–56.5 h | Multi-day hosting, group dinner rescheduling, freelance milestone payment audit, job search preparation |
| Elena Morales | Arlington | 4 | 7.8–56.8 h | Lease renewal redlining, optical prescription & refund escalation, family event logistics, immigration appointment |
| Dr. Priya Nair | Chicago | 3 | 56.0–83.0 h | Academic credential verification, medication interaction check, specialist rebooking |
| Owen Gallagher | Seattle | 3 | 9.2–105.0 h | Travel disruption replanning, used SUV valuation, remodel key handoff |
| Claire Donovan | Boston | 3 | 6.0–55.8 h | Financial compliance audit, flight delay refund split, tax refund reconciliation |
| Marcus Chen | Austin | 2 | 30.8–31.8 h | Custom fabrication spec verification, cloud billing audit |
| **Total** | **6 cities** | **21** | **6–105 h** | **75 apps in `lifeworld-en-compliance` + 149 in `lifeworld-apps-extra-compliance` (224 total)** |

Tasks span personal administration, financial transactions, travel, healthcare, legal workflows, shopping, and multi-party coordination.

🌐 [Project Homepage](https://dots-life.github.io/LifeWorld/) · 🗂️ [Task Gallery](https://dots-life.github.io/LifeWorld/tasks.html) · 🤗 [Dataset (Hugging Face)](https://huggingface.co/datasets/Dots-Life/LifeWorld)

---

## Runtime Architecture

Each task executes within a four-part isolated architecture.

| **Layer** | **Component** | **Responsibility** |
| :---: | --- | --- |
| 1 | Agent Linux Sandbox (`guest/`) | Linux desktop, browser, local files, terminal, and virtual OS clock |
| 2 | Personal & Business Apps | Stateful everyday and business applications exposing web GUI or CLI/MCP interfaces matched to real-world counterparts |
| 3 | World Engine (`engine/`) | Virtual time, asynchronous events, world facts and initial environment construction, business workflows, and simulated actors |
| 4 | Controller & Model Gateway (`harbor/`, `litellm/`) | Task orchestration, model routing, execution logging, and post-run verification |

The guest environment uses a patched Linux 6.16 User-Mode Linux (UML) kernel booting an Ubuntu 22.04 desktop root filesystem.

The World Engine runs in an independent Docker container outside the guest VM. A local LiteLLM Gateway routes model requests for the Agent, Actor, and Judge roles. After a run terminates, an independent read-only verification module inspects application records and execution artifacts.

### Runtime Configuration

Default single-task runtime configuration:

- Agent wall-clock runtime limit: 12 hours (43,200 seconds).
- Simulated world-time window: 6–105 hours depending on the task.
- Guest memory per trial: 4,096 MB.
- Recommended single-host resources: at least 16 CPU cores, 64 GB RAM, and 32 GB `/dev/shm`.

LifeWorld includes adapters for Claude Code, Codex, OpenCode, OpenHands SDK, OpenClaw, and DeepSeek Harness.

---

## Getting Started

LifeWorld supports two local execution modes: a local Web Platform for managing experiments and inspecting run records, and a command-line workflow for running individual trials.

### Repository Layout

```
engine/     World Engine: world state, applications, actors, verifier
guest/      Linux desktop guest VM and rootfs build scripts
harbor/     Trial controller, environments, agent adapters, local web platform
litellm/    Local model gateway
scripts/    Build, asset download, task compilation, and trial utilities
```

### Prerequisites

**Host Environment**

- x86_64 Linux physical machine, or KVM virtual machine with nested virtualization enabled.
- Root or `sudo` privileges.
- At least 16 CPU cores and 64 GB RAM.
- At least 32 GB `/dev/shm`.
- At least 100 GB available disk space.

**Host Tools**

- Docker Engine.
- Git.
- curl.
- Python 3.
- zstd.

**Network Access**

The initial startup pulls base container images and installs system and Python dependencies. Outbound access to OpenAI- or Anthropic-compatible model APIs is also required.

Optional package mirrors can be configured via `APT_MIRROR` and `PIP_INDEX_URL`.

### Option A: Local Web Platform

We recommend starting with the local Web Platform, which provides experiment submission, model configuration, and run trajectory inspection.

#### 1. Clone the Repository

```bash
git clone https://github.com/Dots-Life/LifeWorld.git lifeworld
cd lifeworld
```

#### 2. Download the Guest Runtime and Task Registry

The guest runtime bundle and public task suite registry can be installed from 🤗 [Hugging Face (`Dots-Life/LifeWorld`)](https://huggingface.co/datasets/Dots-Life/LifeWorld), HTTP(S) URLs, or local files.

**Hugging Face:**

```bash
sudo bash scripts/download_assets.sh \
  --hf-repo Dots-Life/LifeWorld \
  --bundle-name d84d0945c4fc46c7d427412b5ce7c5b35d75d50c0fa34cd74af05f8da91a1a04.tar.zst \
  --tasks-name lifeworld-en-compliance.tar.zst
```

**HTTP(S) URLs:**

```bash
sudo bash scripts/download_assets.sh \
  --bundle-url https://<HOST>/d84d0945c4fc46c7d427412b5ce7c5b35d75d50c0fa34cd74af05f8da91a1a04.tar.zst \
  --tasks-url https://<HOST>/lifeworld-en-compliance.tar.zst
```

**Local Files:**

```bash
sudo bash scripts/download_assets.sh \
  --local-bundle /path/to/d84d0945c4fc46c7d427412b5ce7c5b35d75d50c0fa34cd74af05f8da91a1a04.tar.zst \
  --local-tasks /path/to/lifeworld-en-compliance.tar.zst
```

The script verifies the SHA-256 checksum of the guest runtime bundle and installs the assets under:

```
/var/lib/lifeworld/bundles/
/var/lib/lifeworld/content/lifeworld-en-compliance/
```

To also mount the optional **149-package companion app registry** (`lifeworld-apps-extra-compliance.tar.zst`, for custom scenario assembly beyond the 75 apps in `lifeworld-en-compliance`), extract it alongside the task suite under `/var/lib/lifeworld/content/`:

```bash
zstd -dc lifeworld-apps-extra-compliance.tar.zst | sudo tar -xf - -C /var/lib/lifeworld/content/
```

#### 3. Start the Platform

```bash
sudo bash scripts/start_platform.sh
```

Optional flags:

```bash
--bundle /path/to/runtime-bundle.tar.zst
--content-root /path/to/extra-registries
--port 8900
--host 127.0.0.1
--engine-image lifeworld-engine:engine-<tag>
```

On first launch, the script builds the World Engine image and Controller image, and installs the Harbor runtime environment. Subsequent launches reuse the installed components.

Once started, the script prints the local platform URL:

```
http://127.0.0.1:8900/
```

#### 4. Open the Web UI

The platform listens on `127.0.0.1` by default.

To access it from another machine, open an SSH tunnel:

```bash
ssh -L 8900:127.0.0.1:8900 root@<HOST>
```

Then visit in your browser:

```
http://127.0.0.1:8900/
```

Reverse-proxy subpath deployments are also supported. The web interface provides English/Chinese switching as well as light and dark themes.

#### 5. Configure Models

Open **Model Config** (`/models`) and configure:

- Agent model.
- User Simulator (Actor) model — must support the Anthropic `/v1/messages` protocol.
- Judge model — must support the OpenAI `/v1/chat/completions` protocol.

Model names follow LiteLLM naming conventions, for example:

```
openai/gpt-4.1
anthropic/claude-sonnet-4-5
openrouter/<model>
custom_openai/<model>
```

When using a custom provider, specify the corresponding API Base URL.

Model configurations and API credentials are stored separately at:

```
/var/lib/lifeworld/models.yaml
/var/lib/lifeworld/credentials.env
```

The credentials file is stored with mode `0600`, and saved keys are never echoed back in the UI.

#### 6. Submit a Trial

Open **Submit Experiment** (`/experiments/new`).

1. Select the installed public task suite registry.
2. Select the full task collection, or choose individual tasks.
3. Select an Agent Harness and model.
4. Set concurrency (1–4 is recommended on a single host).
5. Submit the experiment.

Each task is compiled once against the target World Engine image and cached under:

```
/var/lib/lifeworld/platform/compiled/
```

Build and execution logs can be inspected from each experiment entry.

#### 7. Inspect Trial Results

Open **Runs & Trials** (`/runs`) to inspect running or completed tasks.

Available artifacts include:

- Task description and execution progress.
- ATIF execution trajectories.
- Raw model inputs and outputs.
- Desktop screen recordings.
- Trial logs and generated workspace files.

#### Managing the Platform

View logs:

```bash
docker logs -f lifeworld-platform
```

Stop the platform:

```bash
docker rm -f lifeworld-platform
```

Restart after pulling updates:

```bash
sudo bash scripts/start_platform.sh
```

If only controller or platform code changed, rebuilding the World Engine image is typically unnecessary; the Engine image is rebuilt only when `engine/` changes.

All persistent data is stored under `$LIFEWORLD_STATE`, which defaults to:

```
/var/lib/lifeworld/
```

This directory holds model configurations, credentials, guest runtime bundles, task registries, trial artifacts, and platform state.

### Option B: Command-Line Single Trial

To run an individual task directly from the command line without the Web UI, follow the steps below using `nyc-hosting-career-weekend` as an example.

#### 1. Build the World Engine Image

```bash
ENGINE_IMAGE=$(bash scripts/build_engine_image.sh | tail -1)
echo "$ENGINE_IMAGE"
```

#### 2. Compile the Task

Tasks must be compiled against the exact World Engine image used at runtime.

```bash
TASK_ID=nyc-hosting-career-weekend
REGISTRY_DIR=/var/lib/lifeworld/content/<TASK_SUITE>
COMPILED_DIR=/tmp/lifeworld-compiled/$TASK_ID

bash scripts/compile_registry_task.sh \
  "$REGISTRY_DIR" \
  "$TASK_ID" \
  "$COMPILED_DIR" \
  "$ENGINE_IMAGE" \
  --python-cache-root /var/lib/lifeworld/python-cache
```

The compiled Harbor task is written to:

```
$COMPILED_DIR/task
```

#### 3. Configure Models and Credentials

```bash
cp scripts/models.example.yaml models.yaml
```

Edit `models.yaml` to configure the Agent, Actor, and Judge model aliases.

Create the credentials file:

```bash
cat > credentials.env <<'EOF'
OPENROUTER_API_KEY=your-api-key-here
EOF

chmod 600 credentials.env
```

#### 4. Create the Trial Configuration

Create `trial.json`, replacing model aliases, image tags, and local paths to match your setup:

```json
{
  "task": {
    "path": "/tmp/lifeworld-compiled/nyc-hosting-career-weekend/task"
  },
  "trial_name": "local-smoke-001",
  "trials_dir": "/var/lib/lifeworld/trials",
  "artifact_subdir": "local-smoke/nyc-hosting-career-weekend/codex",
  "upload_agent_logs_for_verifier": true,
  "agent": {
    "import_path": "harbor.agents.lifeworld.adapters:LifeWorldCodex",
    "model_name": "agent-model",
    "override_timeout_sec": 43200.0,
    "override_setup_timeout_sec": 1800.0,
    "kwargs": {
      "working_directory": "/home/user/Documents",
      "version": "0.153.4",
      "config_directory": "/home/user/.config/Codex"
    },
    "env": {
      "DESKTOP_MODEL_BASE_URL": "http://127.0.0.1:4000",
      "DESKTOP_MODEL_API_KEY": "${LIFEWORLD_MODEL_API_KEY}"
    }
  },
  "interaction": {
    "mode": "agent",
    "user_mode": "simulator",
    "evaluation_mode": "verifier",
    "interface": "gui",
    "bind_host": "127.0.0.1",
    "shell_working_directory": "/home/user/Documents"
  },
  "environment": {
    "import_path": "harbor.environments.lifeworld:LifeWorldLocalEnvironment",
    "delete": true,
    "kwargs": {
      "engine_backend": "docker",
      "engine_image": "lifeworld-engine:engine-<tag>",
      "engine_gateway_image": "nginx:1.27-alpine",
      "engine_gateway_host_mode": "preserve",
      "engine_gateway_scheme": "http",
      "engine_task_artifact_root": "/var/lib/lifeworld/task-artifacts",
      "engine_task_files": ["lifeworld-engine"],
      "engine_env": {
        "LIFEWORLD_TASK_PACKAGE": "/task/lifeworld-engine"
      },
      "engine_ready_timeout_sec": 1200,
      "engine_task_total_max_bytes": 2147483648,
      "native_bundle": {
        "url": "file:///var/lib/lifeworld/bundles/d84d0945c4fc46c7d427412b5ce7c5b35d75d50c0fa34cd74af05f8da91a1a04.tar.zst",
        "sha256": "d84d0945c4fc46c7d427412b5ce7c5b35d75d50c0fa34cd74af05f8da91a1a04"
      },
      "native_host_lifetime_sec": 100800,
      "native_memory_mb": 4096,
      "os_type": "linux",
      "require_desktop": true,
      "cua_port": 5000,
      "cua_user": "user",
      "transfer": "cua",
      "cua_bridge_command": "/usr/local/bin/xdg-desktop-bridge",
      "host_command_timeout_sec": 1800,
      "default_exec_timeout_sec": 36000,
      "cua_ready_timeout_sec": 900,
      "min_free_gb": 20,
      "browser_command": [
        "chromium",
        "--start-maximized",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-translate",
        "--app={url}"
      ],
      "actor_model_service": {
        "base_url": "http://127.0.0.1:4000",
        "model": "actor-model",
        "protocol": "anthropic"
      },
      "judge_model_service": {
        "base_url": "http://127.0.0.1:4000",
        "model": "judge-model",
        "protocol": "openai"
      },
      "actor_model_profiles": {},
      "user_mode": "simulator",
      "evaluation_mode": "verifier"
    }
  },
  "verifier": {
    "disable": false
  },
  "artifacts": [
    {
      "source": "/home/user/Documents",
      "destination": "pc/Documents"
    },
    {
      "source": "/home/user/Downloads",
      "destination": "pc/Downloads"
    }
  ]
}
```

#### 5. Run the Trial

```bash
sudo bash scripts/run_local_trial.sh \
  trial.json \
  models.yaml \
  credentials.env
```

The local model gateway and participant Harness sidecar start automatically.

Task outputs and `result.json` are saved under:

```
/var/lib/lifeworld/trials/<artifact_subdir>/
```

### Option C: Custom Execution Backend Plugin

When running on remote clusters or custom sandbox infrastructure instead of local Docker, LifeWorld exposes standard plugin extension points (`lifeworld.engine_backends`, `lifeworld.host_carriers`, and `lifeworld.trial_launchers`) via Python `entry_points` or explicit `module:Class` references:

```bash
python -m harbor.platform \
  --repo /path/to/lifeworld \
  --state /var/lib/lifeworld \
  --models /var/lib/lifeworld/models.yaml \
  --credentials /var/lib/lifeworld/credentials.env \
  --engine-image "$LIFEWORLD_ENGINE_IMAGE" \
  --content-root /var/lib/lifeworld/content/lifeworld-en-compliance \
  --backend-plugin <plugin_module>:<TrialLauncherClass> \
  --host 0.0.0.0 --port 8900
```

See `harbor/src/harbor/environments/lifeworld/backends.py` and `harbor/src/harbor/platform/experiments.py` for the backend and launcher contracts.

### Troubleshooting

**Guest Runtime Bundle Filename Verification Fails**

The bundle filename must match its SHA-256 checksum. You can verify it with:

```bash
sha256sum <file>.tar.zst
```

The resulting digest must match the 64-character lowercase hexadecimal string in the filename. The download script performs this check automatically.

**Task Runtime Fingerprint Mismatch**

Do not reuse tasks compiled against a different Engine image or host Python environment. Recompile using `scripts/compile_registry_task.sh` against your local `lifeworld-engine:engine-*` image.

**No Task Registries Shown in Submit Experiment**

Run `scripts/download_assets.sh` to install the task registry into `/var/lib/lifeworld/content/`, or pass `--content-root` to specify additional registry directories.

**Slow APT or PyPI Downloads**

Configure `APT_MIRROR` and `PIP_INDEX_URL` before starting the platform.

**Insufficient `/dev/shm` Space**

Ensure the host has enough RAM to back Docker's shared memory allocation. The local trial runner uses a 64 GB shared memory configuration.

---

## Roadmap

The initial public release opens the World Engine runtime, 21 long-horizon tasks, and **224** web and desktop application packages (75 bundled in `lifeworld-en-compliance` + 149 in the companion `lifeworld-apps-extra-compliance` registry).

Upcoming work focuses on:

- **Chinese-Internet Environment:** Introducing everyday Chinese web applications, local institutional workflows, and multi-day personal delegation scenarios.
- **Scenario Expansion:** Continuously expanding applications, institutions, personas, world facts, and long-horizon task configurations.
- **Technical Report:** Publishing detailed documentation on virtual-time progression, role-scoped actor permissions, sandbox isolation, cross-application state consistency, and environment construction.

## Citation

If you use LifeWorld in your research, please cite:

```
@misc{lifeworld2026,
  title  = {LifeWorld: An Executable Simulated Living Environment for Personal Agents},
  author = {Dots Studio},
  year   = {2026}
}
```

## License

- **Engine, Guest Builder, and Platform Code:** Apache License 2.0. See [`LICENSE`](LICENSE).
- **Linux 6.16 UML Kernel Patches (GPLv2 Carve-Out):** `guest/time_runtime/linux-6.16-*.patch` (including `linux-6.16-controlled-gateway.patch` and `linux-6.16-cpuinfo-realism.patch`) are licensed strictly under **GPL-2.0-only** (not Apache-2.0). Prebuilt guest runtime bundles containing a compiled kernel binary must satisfy GPL-2.0-only Corresponding Complete Source (CCS) obligations.
- **Guest Runtime Bundle Browser Policy:** Publicly redistributable guest runtime bundles must use open-source **Chromium** (BSD-3-Clause). Proprietary `google-chrome-stable` binaries must not be redistributed (local-only builds require explicit `--allow-proprietary-browser`).
- **Third-Party Forks, Components, and Web Environment Assets:** `harbor/` is based on Harbor (Apache-2.0) and `litellm/` is based on LiteLLM (MIT, excluding `enterprise/`). Simulated web environments remain subject to their respective upstream licenses. See [`NOTICE`](NOTICE) and [`THIRD_PARTY_LICENSES.md`](THIRD_PARTY_LICENSES.md) for the full verified license inventory.

## Disclaimer

All simulated website environments included in this project are fictional examples for technical evaluation only and are not affiliated with any real company, brand, or website.

## Acknowledgements

We thank the original authors and contributors of WebHarbor, WebsiteBench, and OSWorld, as well as the broader open-source web application community whose work provided the foundation for the web environments migrated and adapted into LifeWorld.

The trial controller, sandbox execution environment, and local model gateway build upon Harbor and LiteLLM.

Together with its sister project LifeArena, LifeWorld constitutes Dots Studio's technical exploration and open infrastructure for everyday-life AI agents.
