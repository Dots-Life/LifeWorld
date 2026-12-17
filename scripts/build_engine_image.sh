#!/usr/bin/env bash
# Build the LifeWorld World Engine image with the local Docker daemon.
#
#   bash scripts/build_engine_image.sh            # build if missing; prints the image
#   IMAGE_REPO=my/engine FORCE_BUILD=1 bash scripts/build_engine_image.sh
#
# The tag is a content hash of engine/ (lifeworld, worldengine_sdk, contracts)
# and of this script, so an unchanged tree reuses its image.
# Optional: APT_MIRROR=https://mirror/debian  PIP_INDEX_URL=https://mirror/simple
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENGINE="$ROOT/engine"
IMAGE_REPO=${IMAGE_REPO:-lifeworld-engine}
FORCE_BUILD=${FORCE_BUILD:-0}
DOCKER=${DOCKER:-docker}
APT_MIRROR=${APT_MIRROR:-}
PIP_INDEX_URL=${PIP_INDEX_URL:-}

TAG="engine-$(
  cd "$ENGINE" && {
    find lifeworld worldengine_sdk contracts tools/check_engine_image.py -type f \
      ! -name '*.pyc' ! -path '*/__pycache__/*' ! -path 'lifeworld/gui/gui_previews/*' -print0 \
      | LC_ALL=C sort -z | xargs -0 sha256sum
    sha256sum "$ROOT/scripts/build_engine_image.sh" | cut -d' ' -f1
  } | sha256sum | cut -c1-12
)"
IMAGE="${IMAGE_REPO}:${TAG}"
if [[ "$FORCE_BUILD" != 1 ]] && "$DOCKER" image inspect "$IMAGE" >/dev/null 2>&1; then
  echo "==> Engine image already present: $IMAGE" >&2
  echo "$IMAGE"
  exit 0
fi

CTX="$(mktemp -d "${TMPDIR:-/tmp}/lifeworld-engine-build.XXXXXX")"
trap 'rm -rf -- "$CTX"' EXIT
for d in lifeworld worldengine_sdk contracts; do
  tar -C "$ENGINE" --exclude=__pycache__ --exclude='*.pyc' -cf - "$d" | tar -C "$CTX" -xf -
done
mkdir -p "$CTX/tools" && cp "$ENGINE/tools/check_engine_image.py" "$CTX/tools/"

cat > "$CTX/start.sh" <<'STARTSH'
#!/usr/bin/env bash
set -euo pipefail
# The Engine is the only process in this container.
exec python3 -m lifeworld.server.http_api
STARTSH

APT_SOURCES=""
[[ -n "$APT_MIRROR" ]] && APT_SOURCES="sed -i 's|http://deb.debian.org/debian|${APT_MIRROR}|g' /etc/apt/sources.list.d/debian.sources && "
PIP_ENV=""
[[ -n "$PIP_INDEX_URL" ]] && PIP_ENV="PIP_INDEX_URL=${PIP_INDEX_URL} "

cat > "$CTX/Dockerfile" <<DOCKERFILE
FROM python:3.13.7-slim-bookworm
RUN ${APT_SOURCES}apt-get update && apt-get install -y --no-install-recommends curl fonts-wqy-zenhei=0.9.45-8 libtk8.6 libseccomp2 libstdc++6 poppler-utils poppler-data && \\
    rm -rf /var/lib/apt/lists/*
RUN ${PIP_ENV}pip install --no-cache-dir "pip==26.2.1" "setuptools==82.0.1" "wheel==0.48.0" "packaging==25.0" "pytest==9.0.2" "Jinja2==3.1.6" "Pillow==11.3.0" "cryptography==46.0.3" "qrcode==8.2" "pypinyin==0.55.0" "pypdf==5.9.0"
RUN echo "79c18ebe7b811951e8311bad7103ebeae8c337ed9988ea69e8a78a66cfe029b9  /usr/share/fonts/truetype/wqy/wqy-zenhei.ttc" | sha256sum -c -
WORKDIR /engine
COPY lifeworld/ /engine/lifeworld/
COPY worldengine_sdk/ /engine/worldengine_sdk/
COPY contracts/ /engine/contracts/
COPY tools/check_engine_image.py /engine/tools/check_engine_image.py
COPY start.sh /engine/start.sh
RUN chmod +x /engine/start.sh
ENV PYTHONPATH=/engine
ENV LIFEWORLD_SOURCE_CACHE=/tmp/lifeworld-source-components
RUN python3 -c "import worldengine_sdk; import lifeworld.plugins.runtime; import lifeworld.server.http_api"
RUN python3 -B /engine/tools/check_engine_image.py runtime && python3 -B /engine/tools/check_engine_image.py build
ENV ENGINE_PORT=8080
ENV ENGINE_PRIVILEGED_PORT=8079
EXPOSE 8080 8079 8081
CMD ["/engine/start.sh"]
DOCKERFILE

echo "==> Building $IMAGE" >&2
"$DOCKER" build -t "$IMAGE" "$CTX" >&2
echo "$IMAGE"
