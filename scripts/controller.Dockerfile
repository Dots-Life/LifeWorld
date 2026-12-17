# Controller image for single-machine runs: the Harbor trial controller and the
# guest host daemon run here (privileged, host network). Guest binaries need
# glibc >= 2.34, network namespaces, nftables and GNU tar with zstd.
FROM ubuntu:22.04
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends software-properties-common gpg-agent \
 && add-apt-repository -y ppa:deadsnakes/ppa \
 && apt-get update && apt-get install -y --no-install-recommends \
      python3 python3.13 python3.13-venv iproute2 nftables openssl ca-certificates zstd tar curl poppler-utils ffmpeg librsvg2-bin gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/*
