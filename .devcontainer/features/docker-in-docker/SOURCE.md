# Where this folder comes from

An unmodified copy of the official Dev Container Feature **docker-in-docker, version 2.17.0**
(`ghcr.io/devcontainers/features/docker-in-docker:2`, from the devcontainers/features project, MIT licence).

**Why it is copied into the repo:** on the network of the PC used for this project (Dec 2026), the dev container
build kept failing because downloading this 60 KB package from GitHub's package server took longer than the
build tool's ~10-second limit. A local copy removes that download.

**How it was checked (2026-12-07):**
- Downloaded by hand from ghcr.io; SHA-256 of the package = `1463f632a3b9d9c8fcba3fcc4dd1c00a586a3926e04f09ebc7f5323e2a9bf94e`,
  which equals the digest listed in ghcr.io's manifest for tag `2`.
- `install.sh` read for every download it makes. With `moby: true` it installs the engine, buildx and Compose v2
  from packages.microsoft.com. Two optional parts download from GitHub releases (slow here), so
  `.devcontainer/devcontainer.json` turns them off: `installDockerBuildx: false`, `dockerDashComposeVersion: "none"`.
  `docker compose` (v2) and buildx still come from Microsoft's packages.

To go back to the online version, replace `./features/docker-in-docker` in devcontainer.json with
`ghcr.io/devcontainers/features/docker-in-docker:2`.
