# SwiftForge Runtime

Public download repository for SwiftForge runtime packs. Bundles and manifest only — no app source, no secrets. Anyone can download; the app needs no token.

Each pack is a separate GitHub Release:
- `runtime-v1` — Debian 13 (Trixie) arm64 slim rootfs + shared Node 22 + Python 3.13 + git/curl + Pi
- Android build components (JDK 17, Gradle, SDK platform, build-tools, platform-tools, Kotlin) — separate releases, added as they are built and run-tested

Full Bundle in the app is manifest-driven: it queues the separate component releases, no duplicate bundle file.

All components are open source (Debian, Node.js, Python, Pi). Sizes and SHA-256 checksums are in each release and in the app catalog.
