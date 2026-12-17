# Third-Party Licenses & Legal Compliance Inventory

This document records third-party open-source licenses, copyleft carve-outs, runtime redistribution constraints, and upstream provenance for the LifeWorld codebase and simulated web environment packages (verified online on **2026-12-14**).

> **Fictional Environment Disclaimer:** All simulated website environments included in LifeWorld asset packages are fictional examples unrelated to any real company, brand, government agency, or website, and are provided solely for technical evaluation.

---

## 1. Repository Code Components

| Component / Path | Upstream Project | License | Notes |
|---|---|---|---|
| Core Engine, Guest Builder, Platform & Scripts | LifeWorld Authors (`dots-lifeworld`) | **Apache-2.0** | See `LICENSE`. |
| `harbor/` | [harbor-framework/harbor](https://github.com/harbor-framework/harbor) | **Apache-2.0** | Modified for LifeWorld environments, native agent adapters, and controller-side evaluation. |
| `litellm/` | [BerriAI/litellm](https://github.com/BerriAI/litellm) | **MIT** | Upstream `enterprise/` directory is excluded; see `litellm/LICENSE`. |
| `guest/time_runtime/linux-6.16-*.patch` | Linux Kernel 6.16 (UML) | **GPL-2.0-only** | **Explicitly carved out from Apache-2.0.** Kernel patches targeting Linux 6.16 (including `linux-6.16-controlled-gateway.patch` and `linux-6.16-cpuinfo-realism.patch`); remain solely under GPL-2.0-only. |

---

## 2. Guest Runtime Bundle Redistribution Rules (Kernel, Rootfs & Browser)

If you distribute a prebuilt guest runtime bundle (`*.tar.zst`) publicly (e.g., on Hugging Face or GitHub Releases), the following license obligations apply:

1. **Linux 6.16 UML Kernel (`GPL-2.0-only`):**
   - Any redistributed compiled UML kernel binary built with `guest/time_runtime/linux-6.16-*.patch` requires Corresponding Complete Source (CCS) or a written offer under GPLv2 Section 3. All LifeWorld UML patches (`guest/time_runtime/linux-6.16-*.patch`), kernel config specification & upstream source lock (`guest/time_runtime/kernel-source.json`, pinned to `linux-6.16.tar.xz` SHA-256 `1a4be2fe6b5246aa4ac8987a8a4af34c42a8dd7d08b46ab48516bcc1befbcd83`), and build scripts (`guest/time_runtime/build_kernel.py`) are included in this repository; the full ~152 MB upstream `linux-6.16.tar.xz` tarball may be obtained from `cdn.kernel.org` or mirrored via GitHub Releases / Hugging Face.
2. **Ubuntu 22.04 Rootfs Packages (`GPLv2`/`GPLv3`/`LGPL`/`MIT`/`BSD`/`MPL`):**
   - Any redistributed rootfs image (`rootfs.ext4`) must include or publish the package manifest (`dpkg-query` / `rootfs.json`) and corresponding Ubuntu 22.04 source package compliance archive/references for all copyleft packages included in the image.
3. **Desktop Browser — Chromium vs. Proprietary Google Chrome:**
   - **Proprietary `google-chrome-stable` binaries MUST NOT be redistributed** inside public runtime bundles under Google Chrome Terms of Service.
   - Publicly redistributable guest runtime bundles must use open-source **Chromium** (`BSD-3-Clause`).
   - `guest/image/bootstrap.py` enforces this fail-closed: installing `google-chrome-stable` requires explicit `--allow-proprietary-browser` opt-in for private local-only builds, and `guest/image/assemble_image.py` records `"browser_redistributable": false` in `rootfs.json` whenever Google Chrome is present.

---

## 3. Simulated Web Environment Packages (224 Apps: 75 Core + 149 Extension)

Verified against upstream GitHub repositories and Hugging Face datasets on **2026-12-14**:

| Upstream Project | Verified Repository / Dataset | Verified License | Total Packages (224) | Core (75) / Extension (149) | Redistribution Status |
|---|---|---|---|---|---|
| **WebsiteBench** | `https://github.com/TIGER-AI-Lab/WebsiteBench` · `https://huggingface.co/datasets/TIGER-Lab/WebsiteBench` | **Apache-2.0** (`LICENSE` verified) | **56** | 21 / 35 | Compatible with Apache-2.0; attribution & modification notices retained |
| **OSWorld / OSWorld-V2** | `https://github.com/xlang-ai/OSWorld` · `https://github.com/xlang-ai/OSWorld-V2` | **Apache-2.0** (`LICENSE` verified) | **17** | 4 / 13 | Compatible with Apache-2.0; attribution & modification notices retained |
| **Excalidraw** | `https://github.com/excalidraw/excalidraw` | **MIT** (`LICENSE` verified) | **1** (`sketchboard`) | 0 / 1 | Compatible with Apache-2.0; MIT notice retained |
| **LifeWorld Original / Native** | LifeWorld Authors (`dots-lifeworld`) | **Apache-2.0** | **7** (`budgetwise`, `expenseflow`, `breakout-games`, `campusflat`, `handyloop`, `interfacinglinux`, `spectacle-co`) | 2 / 5 | First-party Apache-2.0 (de-branded & synthetic assets) |
| **WebHarbor** | `https://github.com/aiming-lab/WebHarbor` · `https://huggingface.co/datasets/ChilleD/WebHarbor` | **No formal `LICENSE` file yet; upstream states non-commercial research use** (GitHub Issue #356, checked 2026-12-14) | **143** | 48 / 95 | Adapted & migrated for LifeWorld's isolated app-kernel architecture with full de-branding, OFL fonts, synthetic media/PDFs, and upstream attribution; separated from the Apache-2.0 engine code and provided strictly for non-commercial technical evaluation in alignment with upstream's stated research-use intent |

---

## 4. Fonts, Media, and PDF Documents in Compliance Packages

- **Fonts:** Commercial/scraped fonts replaced with **SIL Open Font License 1.1 (OFL-1.1)** webfonts (Liberation, Inter, Noto, Roboto, and verified open-source icon fonts).
- **Raster Images, Videos & Brand SVGs:** Third-party scraped photos, videos, EXIF-bearing assets, and trademarked brand logos replaced with procedurally generated domain artwork and bespoke fictional vector marks.
- **PDF Documents:** All **1,263** third-party PDF files across 7 packages (`borderguide-portal`, `civicbridge-visa`, `commonwealth-motor`, `justice-archive`, `marketfilings-org`, `metrotransit-ny`, `openpreprint`) replaced with clean, de-branded synthetic PDF 1.4 documents.
