<div align="center">

🌐 [English](README.md) | **中文**

<img src="assets/lifeworld-logo-v2.gif" width="380" alt="LifeWorld" />

**面向 Personal Agent 的可执行模拟生活环境**

<p align="center">
  <a href="https://dots-life.github.io/LifeWorld/">
    <img src="https://img.shields.io/badge/%E9%A1%B9%E7%9B%AE%E4%B8%BB%E9%A1%B5-LifeWorld-0D5C54?style=flat-square&logo=googlechrome&logoColor=white" alt="项目主页" />
  </a>
  <a href="https://dots-life.github.io/LifeWorld/tasks.html">
    <img src="https://img.shields.io/badge/%E4%BB%BB%E5%8A%A1%E5%B1%95%E7%A4%BA-21%20%E9%95%BF%E7%A8%8B%E5%9C%BA%E6%99%AF-1E6F5C?style=flat-square&logo=gitbook&logoColor=white" alt="任务展示" />
  </a>
  <a href="https://huggingface.co/datasets/Dots-Life/LifeWorld">
    <img src="https://img.shields.io/badge/%E6%95%B0%E6%8D%AE%E9%9B%86-Hugging%20Face-FFD21E?style=flat-square&logo=huggingface&logoColor=black" alt="Hugging Face 数据集" />
  </a>
  <a href="https://github.com/Dots-Life/LifeWorld">
    <img src="https://img.shields.io/badge/%E6%BA%90%E4%BB%A3%E7%A0%81-GitHub-181717?style=flat-square&logo=github&logoColor=white" alt="GitHub 仓库" />
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/%E5%8D%8F%E8%AE%AE-Apache--2.0-2563EB?style=flat-square&logo=apache&logoColor=white" alt="Apache-2.0 协议" />
  </a>
</p>

🌐 [项目主页](https://dots-life.github.io/LifeWorld/) · 🗂️ [任务展示](https://dots-life.github.io/LifeWorld/tasks.html) · 🤗 [数据集](https://huggingface.co/datasets/Dots-Life/LifeWorld) · 💻 [源代码](https://github.com/Dots-Life/LifeWorld)

</div>

---

## Introduction

Personal Agent 处理的生活事务往往超出单一计算机操作的范畴。复杂任务可能涉及跨应用的信息收集、多方沟通、业务流程等待，以及执行过程中不断变化的外部状态。与传统计算机沙箱不同，这些事务不仅取决于 Agent 的操作，也取决于电脑之外的人物、机构和业务服务如何响应。

**LifeWorld** 是一个面向 Personal Agent 的可执行模拟生活环境。它将物理隔离的 Linux 桌面沙箱与一个持续运转的外部模拟世界连接起来。Agent 在电脑中使用日常应用处理事务，而电脑之外的世界则独立推进：虚拟时间持续变化，模拟人物与机构按照各自的角色和权限处理业务，外部事件通过正常应用渠道异步发生。Agent 需要自主安排等待和后续检查，根据新的信息持续推进任务，最终完成用户委托。

LifeWorld 面向涉及多步骤操作、跨应用协作、外部异步交互和状态持续变化的长程生活任务，为 Personal Agent 的能力研究与训练提供可控、可复现的运行环境。

## Core Mechanisms

### 1. 异步性：虚拟流逝的世界时间

在 LifeWorld 中，世界引擎并非配合 Agent 同步等待，而是在电脑之外按自身时间线独立运转。许多生活事务天然涉及无法立即完成的等待过程——邮件需要等待回复，快递需要运输时间，预约需要他人确认，金融交易也可能需要数小时甚至数天才能结算。即使 Agent 暂时没有执行操作，外部世界中的事件仍会随时间独立发生并更新相关应用中的业务记录。

LifeWorld 维护统一的虚拟世界时钟，并与 Agent 所在的虚拟操作系统时钟保持同步。Agent 正常执行任务时，虚拟时间按照 1:1 的比例随现实时间推进；当 Agent 进入安全的空闲状态后，世界引擎可以自动推进虚拟时间，并同步更新虚拟电脑的系统时钟，使原本需要等待数小时或数天的外部事件能够在较短时间内发生。

世界引擎不会主动唤醒 Agent，也不会代替 Agent 执行后续跟进。Agent 必须依靠自身的定时任务、Cron、轮询脚本或等待机制，在适当的时间重新检查外部状态，并继续推进尚未完成的事务。

### 2. 拟真性：真实业务逻辑、用户界面与受限可控 NPC

LifeWorld 在应用侧还原日常服务的真实用户界面与跨应用业务逻辑，而非将复杂事务简化为针对任务预设的快捷接口。每个应用按现实世界对标产品的真实形态对外开放交互方式（如邮件、日历、表单同时提供 GUI 与 CLI/MCP，普通商业与政务网站以有状态网页 GUI 提供），完整保留真实操作约束与跨应用状态依赖。

在“人”与机构侧，LifeWorld 通过独立、受限可控的模拟角色（NPC）表示商家、诊所前台、快递人员、同事、房东和其他外部联系人。

每个模拟角色都有明确的身份、业务职责和访问权限，只能查看和处理其角色所允许的记录与工具。例如，诊所工作人员可以处理处方记录，但不能直接访问快递公司的物流系统。不同机构之间不会默认共享全部内部信息，而是通过各自获准的业务渠道进行交互。

模拟角色的回复通过正常的邮件、即时消息或业务网站异步送达，不会直接注入 Agent 的上下文。Agent 必须通过应用主动获取和理解这些更新。

### 3. 可扩展性：模块化装配与自洽初始历史

LifeWorld 将应用、机构、人物、世界事实（如街区地理、本地商户与机构名录、公共环境信息等）和任务拆分为独立的可复用模块，可以按需自由组合出不同的生活场景，而无需重新构建底层桌面镜像。

在任务开始之前，LifeWorld 会为选定的应用构建完整的初始环境。初始化过程不是直接向各应用的数据库表写入预设记录，而是按照任务中的业务时间顺序，依次调用各应用提供的接口和 API，由应用自身的业务逻辑完成数据处理和保存。

这种方式能够构建跨应用完整、连贯且相互一致的初始生活数据。例如，一封邮件中提到的预订，与预订服务和日历中的记录对应同一笔订单、日期和参与者。

最终交付给 Agent 的不是一台空白电脑，也不是一组彼此无关的模拟记录，而是一台已经具有完整生活记录的虚拟电脑。同时，系统会保存任务开始时的初始状态快照，以便后续检查任务执行过程中发生的实际变化。

### 4. 运行时隔离

LifeWorld 将 Agent 的工作空间与外部世界基础设施彻底分离。Agent 使用一台运行在独立虚拟机中的普通 Linux 桌面电脑，具备桌面、浏览器、终端、本地文件和日常应用，与世界引擎、后台数据库、模拟角色提示词及内部控制服务保持物理隔离。

Agent 只能通过各应用正常对外暴露的域名、用户界面或官方工具接口访问外部服务，无法直接查看或修改底层世界状态。这一机制避免 Agent 接触内部模拟逻辑，同时保持 Agent 操作与环境运行之间的真实边界。

物理隔离也使 Agent 的执行环境与负责推进世界、维护应用状态的基础设施相互独立。

---

## Applications and Environment

LifeWorld 提供覆盖日常生活多个领域的有状态应用环境。不同应用按照对应的业务逻辑运行，并通过统一的虚拟时钟与跨应用服务连接。

| **应用类别** | **应用包数（任务集+扩展=总计）** | **代表应用** | **接入方式** |
| --- | :---: | --- | --- |
| **邮件、日历与文档协作** | 4 + 7 = 11 | MailHub（个人邮箱）、Calendar（日程日历）、FormCraft（办公表单套件）、BlockDock；另有 PlanFlow、SketchBoard、TeamChat、CloudCRM、CipherDrive 等 | MailHub / Calendar / FormCraft：GUI + CLI/MCP；其余：GUI |
| **消费与电商** | 7 + 33 = 40 | ApexRetail、HearthLoft、KuroBasics、NordHome、TrailPeak、PageHarbor Books、PawHaven；另有 Solis Devices、VoltDepot、RedCircle Mart、Atelier Nord、Lumina Electronics、LensDepot Photo Video、BuildYard Home、Spectacle & Co. 等 | GUI |
| **出行、旅游与车辆** | 15 + 18 = 33 | AtlasWay Maps、SkyPulse Weather、StayNest、GrandCrest Hotels、Horizon Airways、SkyTrack、ParkPass Reservations、SwiftParcel；另有 HarborStays、VoyageDesk、Meridian Airlines、RailCorridor、Wayfarer Reviews、DriveLot、CourierLink Freight 等 | GUI |
| **餐饮、生鲜与本地生活** | 10 + 26 = 36 | GreenBasket、EastMarket Grocers、TableLine、HearthRecipes、FreshCrate、ProCraft Local、GatherPass、CircleUp；另有 Pantry Grocer、Pan & Ladle、ValueBox Meals、LeaseGrid、Crestline Realty、LocalBoard、CampusFlat 等 | GUI |
| **金融、预算与账单** | 8 + 9 = 17 | ClearLedger、ExpenseFlow、BudgetWise、Public Market Filings、Metro Stock Exchange、Optix Exchange、CloudForge Console；另有 HarborBank、Meridian Card Services、VaultBank、TickerDesk Finance、MarketWire Finance、Nimbus Cloud 等 | GUI |
| **医疗健康** | 4 + 5 = 9 | CarePoint Pharmacy、MedIndex、CareFinder、WellGuide；另有 PulseHealth、CradleGuide、MedDirectory Care、DermaBlend Studio、National Health Index | GUI |
| **法务、税务与政务** | 7 + 5 = 12 | ClauseCraft、CivicTrust Bureau、CivicBridge Immigration Services、Federal Tax Refund Tracker、Pacific State Portal、Commonwealth Motor Registry、BorderGuide Customs Portal；另有 SeniorCare Health Plan、Midwest State Services、Federal Legal Archive、CivicPortal UK、CivicFund Local | GUI |
| **教育、科研与求职** | 13 + 22 = 35 | SkillBridge、CourseHub LMS、Bayview University、Redwood University、OpenPreprint、NeuralSymp Conference、DataArena、ProLink、SwiftApply；另有 GitVault、ModelHub AI、MetricTrace ML、IdeaStage Talks、Great Lakes University、HirePulse 等 | GUI |
| **资讯、社区与文娱** | 7 + 24 = 31 | Meridian News、StadiumPulse、QuillPress、InkStream、SoundLoom、ArcadeForge、TabletopVault；另有 VidStream、FilmIndex、AnimeStream、Marquee Cinemas、SeatMarket、GrandBoard Chess、PixelRank、LoreHub 等 | GUI |
| **合计** | **75 + 149 = 224** | **`lifeworld-en-compliance` 随任务集内置 75 个应用 + `lifeworld-apps-extra-compliance` 扩展应用库 149 个已完成迁移的独立应用包（另含本地 `Documents` / `Downloads`）** | **按现实对标产品形态开放（3 个双模 + 221 个 GUI）** |

所有应用均可通过 Agent 的虚拟电脑访问，且**每个应用暴露的交互方式以对齐现实世界真实产品形态为唯一准则**：现实对标产品（如 Gmail、Google Calendar 及办公文档套件）本身具备成熟开放 API / CLI / MCP 生态的应用（如 `MailHub`、`Calendar`、`FormCraft`），在环境中同样开放 GUI 与 CLI/MCP 接口；现实中主要通过浏览器向个人用户提供服务的各类网站与业务平台，则同样以有状态网页应用（GUI）形式提供——既不人为剥夺现实中已有的工具接口，也不虚构现实中不存在的快捷 API。

这些应用在界面设计、业务规则和操作流程上尽可能对齐现实中的对应服务。仿真环境提供可控的状态变化和可复现的运行条件，但不会将完整的多步骤业务流程简化为几个针对任务预设的调用。任务仍然保留真实生活事务中的操作约束、业务依赖和协作复杂度。

应用、机构、人物、世界事实和任务均采用独立的模块化封装，可以自由组合不同场景，而无需重新构建底层桌面镜像。

### 开源迁移与虚构化合规说明

LifeWorld 中的网页与应用环境基于 **WebHarbor**、**WebsiteBench**、**OSWorld** 等开源项目及社区应用迁移改造，能够高度还原贴近真实产品的有状态用户界面与交互复杂度。同时，出于规避商标、版权及授权等法律风险的考虑，我们对公开发布的资产进行了系统性虚构化改写与授权清理：

- **去品牌化（Re-skinning）：**将真实商标、Logo 和官方域名替换为虚构品牌与域名（如 Airbnb → StayNest、IKEA → NordHome、Chase → HarborBank、USCIS → CivicBridge）。
- **替换高危素材资产：**商业字体全部替换为 SIL OFL 1.1 开源字体（Liberation / Inter / Noto / Roboto），抓取的商品图、实拍图、视频与商标 Logo 替换为程序化或合成图像，并将全部 1,263 份第三方 PDF 替换为干净的去品牌化合成 PDF。
- **上游开源协议核验与归属清单：**已联网核验各上游仓库开源协议（WebsiteBench 为 Apache-2.0、OSWorld-V2 为 Apache-2.0、Excalidraw 为 MIT），并在 [`THIRD_PARTY_LICENSES.md`](THIRD_PARTY_LICENSES.md) 中完整披露各上游归属及待确认事项。

## Public Task Suite

**首期公开任务集**包含 21 项长程任务，覆盖 6 位委托人及其所在的 6 个城市。每项任务的模拟世界时间窗口为 6–105 小时。

核心任务集下载包（`lifeworld-en-compliance.tar.zst`）内置 75 个独立打包的网页及桌面应用，以保持评测下载轻量紧凑；同时提供可选的扩展应用库（`lifeworld-apps-extra-compliance.tar.zst`），额外开放 **149 个已完成迁移的独立应用/组合包**——合计提供 **224 个可复用有状态网页与桌面应用包**，供社区自由装配新场景。

| **委托人** | **城市** | **任务数** | **时间窗口** | **代表性场景** |
| --- | --- | :---: | :---: | --- |
| Hannah Mercer | New York | 6 | 31.5–56.5 h | 多日接待、聚餐改期、自由职业付款核查、求职准备 |
| Elena Morales | Arlington | 4 | 7.8–56.8 h | 续租合同、眼科处方与退款升级、家庭活动、移民预约 |
| Dr. Priya Nair | Chicago | 3 | 56.0–83.0 h | 学术资质核查、用药检查、专科预约 |
| Owen Gallagher | Seattle | 3 | 9.2–105.0 h | 旅行突发事件、二手车估值、装修交接 |
| Claire Donovan | Boston | 3 | 6.0–55.8 h | 金融合规、航班退款、税务退款跟进 |
| Marcus Chen | Austin | 2 | 30.8–31.8 h | 定制生产规格核验、云服务账单审计 |
| **合计** | **6 个城市** | **21** | **6–105 h** | **`lifeworld-en-compliance` 内置 75 个 + `lifeworld-apps-extra-compliance` 149 个（共 224 个）** |

任务覆盖个人事务管理、金融交易、旅行、医疗、法律流程、购物和多方协作等生活场景。

🌐 [项目主页](https://dots-life.github.io/LifeWorld/) · 🗂️ [任务展示](https://dots-life.github.io/LifeWorld/tasks.html) · 🤗 [数据集（Hugging Face）](https://huggingface.co/datasets/Dots-Life/LifeWorld)

---

## Runtime Architecture

每次任务运行在由四个部分组成的隔离架构中。

| **层级** | **组件** | **职责** |
| :---: | --- | --- |
| 1 | Agent Linux Sandbox (`guest/`) | Linux 桌面、浏览器、本地文件、终端及虚拟操作系统时钟 |
| 2 | Personal & Business Apps | 有状态的日常与业务应用（按现实对标产品形态开放网页 GUI 或 CLI/MCP 接口） |
| 3 | World Engine (`engine/`) | 虚拟时间、异步事件、世界事实与初始环境构建、业务流程和模拟角色 |
| 4 | Controller & Model Gateway (`harbor/`, `litellm/`) | 任务编排、模型路由、执行记录及运行后检查 |

Guest 环境使用经过修改的 Linux 6.16 User-Mode Linux（UML）内核，以及基于 Ubuntu 22.04 的桌面根文件系统。

World Engine 运行在 Guest VM 之外的独立 Docker 容器中。本地 LiteLLM Gateway 负责路由 Agent、Actor 和 Judge 模型请求。任务终止后，独立的只读核验模块可以检查应用记录及执行产物。

### Runtime Configuration

默认单任务运行配置：

- Agent 现实时间运行上限：12 小时（43,200 秒）。
- 模拟世界时间窗口：根据任务不同，为 6–105 小时。
- 每个 Trial 的 Guest 内存：4,096 MB。
- 单机推荐配置：至少 16 CPU Cores、64 GB RAM 和 32 GB `/dev/shm`。

LifeWorld 包含对 Claude Code、Codex、OpenCode、OpenHands SDK、OpenClaw 和 DeepSeek Harness 的适配。

---

## Getting Started

LifeWorld 支持两种本地运行方式：用于管理实验和查看任务运行记录的 Web 平台，以及用于执行单个任务的命令行模式。

### Repository Layout

```
engine/     World Engine: world state, applications, actors, verifier
guest/      Linux desktop guest VM and rootfs build scripts
harbor/     Trial controller, environments, agent adapters, local web platform
litellm/    Local model gateway
scripts/    Build, asset download, task compilation, and trial utilities
```

### Prerequisites

**宿主机环境**

- x86_64 Linux 物理机，或支持嵌套虚拟化的 KVM 虚拟机。
- Root 或 `sudo` 权限。
- 至少 16 CPU Cores、64 GB RAM。
- 至少 32 GB `/dev/shm`。
- 至少 100 GB 可用磁盘空间。

**宿主机工具**

- Docker Engine。
- Git。
- curl。
- Python 3。
- zstd。

**网络访问**

首次启动时需要下载基础镜像并安装系统及 Python 依赖。同时需要能够访问兼容 OpenAI 或 Anthropic 协议的模型 API。

可通过 `APT_MIRROR` 和 `PIP_INDEX_URL` 配置可选的软件包镜像。

### Option A: Local Web Platform

推荐首先使用本地 Web 平台。该平台提供实验提交、模型配置和任务运行记录查看功能。

#### 1. Clone the Repository

```bash
git clone https://github.com/Dots-Life/LifeWorld.git lifeworld
cd lifeworld
```

#### 2. Download the Guest Runtime and Task Registry

运行环境和公开任务集注册表支持从 🤗 [Hugging Face（`Dots-Life/LifeWorld`）](https://huggingface.co/datasets/Dots-Life/LifeWorld)、HTTP(S) 地址或本地文件安装。

**Hugging Face：**

```bash
sudo bash scripts/download_assets.sh \
  --hf-repo Dots-Life/LifeWorld \
  --bundle-name d84d0945c4fc46c7d427412b5ce7c5b35d75d50c0fa34cd74af05f8da91a1a04.tar.zst \
  --tasks-name lifeworld-en-compliance.tar.zst
```

**HTTP(S) 地址：**

```bash
sudo bash scripts/download_assets.sh \
  --bundle-url https://<HOST>/d84d0945c4fc46c7d427412b5ce7c5b35d75d50c0fa34cd74af05f8da91a1a04.tar.zst \
  --tasks-url https://<HOST>/lifeworld-en-compliance.tar.zst
```

**本地文件：**

```bash
sudo bash scripts/download_assets.sh \
  --local-bundle /path/to/d84d0945c4fc46c7d427412b5ce7c5b35d75d50c0fa34cd74af05f8da91a1a04.tar.zst \
  --local-tasks /path/to/lifeworld-en-compliance.tar.zst
```

脚本会验证运行环境 Bundle 的 SHA-256 校验和，并将文件安装到：

```
/var/lib/lifeworld/bundles/
/var/lib/lifeworld/content/lifeworld-en-compliance/
```

如需同时挂载可选的 **149 个扩展应用库**（`lifeworld-apps-extra-compliance.tar.zst`，用于基于更多应用自由构建新场景），可将其解压到 `/var/lib/lifeworld/content/` 目录中与 `lifeworld-en-compliance/` 并列存放：

```bash
zstd -dc lifeworld-apps-extra-compliance.tar.zst | sudo tar -xf - -C /var/lib/lifeworld/content/
```

#### 3. Start the Platform

```bash
sudo bash scripts/start_platform.sh
```

可选参数：

```bash
--bundle /path/to/runtime-bundle.tar.zst
--content-root /path/to/extra-registries
--port 8900
--host 127.0.0.1
--engine-image lifeworld-engine:engine-<tag>
```

首次启动时，脚本会构建 World Engine 镜像、Controller 镜像，并安装 Harbor 运行环境。后续启动会复用已经安装的组件。

启动成功后，脚本会输出本地平台地址：

```
http://127.0.0.1:8900/
```

#### 4. Open the Web UI

平台默认监听 `127.0.0.1`。

如需从其他机器访问，可以建立 SSH 隧道：

```bash
ssh -L 8900:127.0.0.1:8900 root@<HOST>
```

随后在浏览器中访问：

```
http://127.0.0.1:8900/
```

平台也支持通过反向代理子路径访问。界面支持中英文切换，以及浅色和深色主题。

#### 5. Configure Models

打开 **Model Config**（`/models`），分别配置：

- Agent 模型。
- User Simulator（Actor）模型，需支持 Anthropic `/v1/messages` 协议。
- Judge 模型，需支持 OpenAI `/v1/chat/completions` 协议。

模型名称遵循 LiteLLM 的命名规范，例如：

```
openai/gpt-4.1
anthropic/claude-sonnet-4-5
openrouter/<model>
custom_openai/<model>
```

使用自定义服务商时，需要配置相应的 API Base URL。

模型配置和 API 凭证分别保存在：

```
/var/lib/lifeworld/models.yaml
/var/lib/lifeworld/credentials.env
```

API 凭证文件权限为 `0600`，密钥保存后不会再次在页面中回显。

#### 6. Submit a Trial

打开 **Submit Experiment**（`/experiments/new`）。

1. 选择已安装的公开任务集注册表。
2. 选择完整任务集合，或指定单个任务。
3. 选择 Agent Harness 和模型。
4. 设置并发数。单机环境建议设置为 1–4。
5. 提交实验。

每项任务会针对对应的 World Engine 镜像编译一次，并缓存到：

```
/var/lib/lifeworld/platform/compiled/
```

可以通过各个实验条目查看构建和运行日志。

#### 7. Inspect Trial Results

打开 **Runs & Trials**（`/runs`），查看正在执行或已经完成的任务。

可查看的产物包括：

- 任务描述与执行进度。
- ATIF 执行轨迹。
- 模型原始输入和输出。
- 桌面录屏。
- Trial 日志和生成文件。

#### Managing the Platform

查看日志：

```bash
docker logs -f lifeworld-platform
```

停止平台：

```bash
docker rm -f lifeworld-platform
```

拉取最新代码后更新：

```bash
sudo bash scripts/start_platform.sh
```

如果仅修改了控制器或其他平台代码，通常无需重建 World Engine 镜像；只有 `engine/` 目录发生变化时才需要重新构建 Engine 镜像。

所有持久化数据均保存在 `$LIFEWORLD_STATE` 下，默认路径为：

```
/var/lib/lifeworld/
```

其中包括模型配置、凭证、运行环境 Bundle、任务注册表、Trial 记录及平台数据。

### Option B: Command-Line Single Trial

如需不通过 Web UI 直接运行单项任务，可以使用以下流程。示例任务为 `nyc-hosting-career-weekend`。

#### 1. Build the World Engine Image

```bash
ENGINE_IMAGE=$(bash scripts/build_engine_image.sh | tail -1)
echo "$ENGINE_IMAGE"
```

#### 2. Compile the Task

任务必须针对实际运行时使用的 World Engine 镜像进行编译。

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

编译后的 Harbor Task 位于：

```
$COMPILED_DIR/task
```

#### 3. Configure Models and Credentials

```bash
cp scripts/models.example.yaml models.yaml
```

编辑 `models.yaml`，配置 Agent、Actor 和 Judge 模型别名。

创建凭证文件：

```bash
cat > credentials.env <<'EOF'
OPENROUTER_API_KEY=your-api-key-here
EOF

chmod 600 credentials.env
```

#### 4. Create the Trial Configuration

创建 `trial.json`，并根据实际环境替换模型别名、镜像标签和本地路径：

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

本地模型网关和参与者 Harness Sidecar 会自动启动。

任务输出和 `result.json` 保存在：

```
/var/lib/lifeworld/trials/<artifact_subdir>/
```

### Option C: Custom Execution Backend Plugin（自定义执行后端插件）

如果需要在非本地 Docker 的集群或远端沙箱基础设施上运行，LifeWorld 通过 Python `entry_points` 或显式 `module:Class` 路径提供标准插件扩展点（`lifeworld.engine_backends`、`lifeworld.host_carriers`、`lifeworld.trial_launchers`）：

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

后端与启动器接口契约请参见 `harbor/src/harbor/environments/lifeworld/backends.py` 与 `harbor/src/harbor/platform/experiments.py`。

### Troubleshooting

**Guest Runtime Bundle 文件名校验失败**

Bundle 文件名必须与其 SHA-256 校验和一致。可以运行：

```bash
sha256sum <file>.tar.zst
```

校验结果必须与文件名中 64 位小写十六进制字符串一致。下载脚本会自动执行该校验。

**Task Runtime Fingerprint 不匹配**

不要复用基于不同 Engine 镜像或宿主机 Python 环境编译的任务。应使用 `scripts/compile_registry_task.sh`，针对本地 `lifeworld-engine:engine-*` 镜像重新编译。

**Submit Experiment 中没有任务注册表**

运行 `scripts/download_assets.sh`，将任务注册表安装到 `/var/lib/lifeworld/content/`；也可以通过 `--content-root` 指定额外的任务注册表目录。

**APT 或 PyPI 下载缓慢**

在启动平台前配置 `APT_MIRROR` 和 `PIP_INDEX_URL`。

**`/dev/shm` 空间不足**

确保宿主机具有足够的内存，以支持 Docker 的共享内存分配。当前本地 Trial Runner 使用 64 GB 共享内存配置。

---

## Roadmap

首期公开版本已开放 World Engine 运行环境、21 项长程任务及 **224** 个网页和桌面应用包（`lifeworld-en-compliance` 内置 75 个 + 扩展应用库 `lifeworld-apps-extra-compliance` 149 个）。

后续工作主要包括：

- **中文互联网环境：**引入日常中文互联网应用、本地机构业务流程和多日个人委托场景。
- **生活场景扩展：**持续增加应用、机构、人物、世界事实和长程任务配置。
- **技术报告：**进一步公开虚拟时间推进、角色权限交互、沙箱隔离、跨应用状态一致性及环境构建等机制的技术细节。

## Citation

如在研究中使用 LifeWorld，请引用：

```
@misc{lifeworld2026,
  title  = {LifeWorld: An Executable Simulated Living Environment for Personal Agents},
  author = {Dots Studio},
  year   = {2026}
}
```

## License

- **引擎、Guest Builder 和平台代码：**Apache License 2.0，详见 [`LICENSE`](LICENSE)。
- **Linux 6.16 UML 内核补丁（GPLv2 隔离声明）：**`guest/time_runtime/linux-6.16-*.patch`（含 `linux-6.16-controlled-gateway.patch` 与 `linux-6.16-cpuinfo-realism.patch`）严格遵循 **GPL-2.0-only** 协议，不适用 Apache-2.0；对外分发包含已编译内核的 Guest Runtime Bundle 时须履行 GPLv2 对应完整源码（CCS）义务。
- **Guest Runtime Bundle 浏览器合规策略：**公开发布的 Guest Runtime Bundle 必须使用开源 **Chromium**（BSD-3-Clause），严禁再分发闭源 `google-chrome-stable` 二进制（仅限本地私有构建通过 `--allow-proprietary-browser` 显式开启）。
- **第三方 Fork、组件与外部网页应用素材：**`harbor/` 基于 Harbor（Apache-2.0），`litellm/` 基于 LiteLLM（MIT，不含 `enterprise/`）；迁移的仿真网页环境仍遵循各自上游项目的许可证。完整协议核验清单见 [`NOTICE`](NOTICE) 与 [`THIRD_PARTY_LICENSES.md`](THIRD_PARTY_LICENSES.md)。

## 免责声明

本项目所含网站环境均为虚构示例，与任何真实企业、品牌、网站无关，仅用于技术评测。

## Acknowledgements

感谢 WebHarbor、WebsiteBench、OSWorld 的原作者及贡献者，以及更广泛的开源网页应用社区。LifeWorld 的网页环境基于这些上游项目及社区应用迁移和改造。

任务运行控制器、沙箱执行环境和本地模型网关基于 Harbor 与 LiteLLM 构建。

LifeWorld 与姊妹项目 LifeArena 共同构成 Dots Studio 面向日常生活场景 AI Agent 的技术探索与开放基础设施。
