#!/usr/bin/env bash
# Publish a pack as a private image and point the gateway at it, pinned by digest.
#
#   infra/publish-pack.sh <pack-folder> [--name <repository-name>] [--registry <login-server>] [--dry-run]
#
# For a company's own pack, kept outside this repo. The pack folder holds pack.yaml and
# approved.json (docs: README "Industry packs", checker/packsource.py). The script:
# 1. loads the pack with the gateway's own checker, so a pack that cannot be read is never pushed;
# 2. builds a one-layer image (FROM scratch, the folder copied to /pack/) and pushes it to the
#    gateway's registry as packs/<name>:<version>-<hash of the files>;
# 3. sets PACK=oci://<registry>/packs/<name>@sha256:<digest> on the gateway app and, when it
#    exists, the officer API app (it reads the pack for the reviewer's plain-language reasons);
# 4. stores the same value in the azd environment, so the next `azd provision` keeps it.
# Each app starts a new revision. Exchange retries during the swap, so no mail is lost.
#
# Needs: docker, uv, and az signed in to the gateway's subscription. Run from the repo root of a
# deployed gateway (the registry, resource group and app names come from `azd env get-value`).
# --dry-run stops after step 1 and prints the image name: nothing is built, pushed or changed.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
PACK_DIR=""; NAME=""; ACR=""; DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --name) NAME="$2"; shift 2 ;;
    --registry) ACR="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    -*) echo "unknown argument $1" >&2; exit 2 ;;
    *) PACK_DIR="$1"; shift ;;
  esac
done
[ -n "$PACK_DIR" ] && [ -f "$PACK_DIR/pack.yaml" ] && [ -f "$PACK_DIR/approved.json" ] \
  || { echo "usage: infra/publish-pack.sh <pack-folder with pack.yaml and approved.json> [--name N] [--registry R] [--dry-run]" >&2; exit 2; }
PACK_DIR=$(cd "$PACK_DIR" && pwd)

# azd prints "ERROR: key not found" on stdout, so keep a value only when azd succeeds.
get() { local v; v=$(cd "$ROOT" && azd env get-value "$1" 2>/dev/null) || return 1; printf '%s' "$v"; }

# 1. The gateway's own loader reads the pack: name, version, questions and approved blocks.
read -r PACK_NAME VERSION < <(cd "$ROOT" && uv run --quiet python - "$PACK_DIR" <<'PY'
import sys
from checker.check import load_pack, pack_blocks
pack = load_pack(sys.argv[1])
blocks = pack_blocks(pack)
assert pack.get("questions"), "the pack has no questions"
print(pack["pack"], pack["version"])
print(f"pack {pack['pack']} {pack['version']}: {len(pack['questions'])} questions, {len(blocks)} approved blocks", file=sys.stderr)
PY
)
NAME=${NAME:-$PACK_NAME}
[ -n "$ACR" ] || ACR=$(get AZURE_CONTAINER_REGISTRY_ENDPOINT) || { echo "no registry: pass --registry or run where the azd environment is" >&2; exit 1; }
HASH=$(cd "$PACK_DIR" && find . -type f | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -c1-10)
TAG="$(printf '%s' "$VERSION" | tr -c 'A-Za-z0-9_.-' '-')-$HASH"
IMAGE="$ACR/packs/$NAME:$TAG"
echo "image $IMAGE"
if [ "$DRY" = 1 ]; then echo "dry run: nothing built, pushed or changed"; exit 0; fi

RG=$(get AZURE_RESOURCE_GROUP); APP=$(get GATEWAY_APP_NAME)
[ -n "$RG" ] && [ -n "$APP" ] || { echo "azd environment values missing (AZURE_RESOURCE_GROUP, GATEWAY_APP_NAME)" >&2; exit 1; }

# 2. One layer, nothing but the pack.
az acr login --name "${ACR%%.*}" >/dev/null
printf 'FROM scratch\nCOPY . /pack/\n' | docker build -q -t "$IMAGE" -f - "$PACK_DIR" >/dev/null
docker push -q "$IMAGE" >/dev/null
DIGEST=$(docker inspect --format '{{index .RepoDigests 0}}' "$IMAGE" | sed 's/.*@//')
REF="oci://$ACR/packs/$NAME@$DIGEST"
echo "pack $REF"

# 3. The gateway, then the officer API when there is one.
az containerapp update -g "$RG" -n "$APP" --set-env-vars "PACK=$REF" -o none
OFFICER=cmg-officer
if az containerapp show -g "$RG" -n "$OFFICER" -o none 2>/dev/null; then
  az containerapp update -g "$RG" -n "$OFFICER" --set-env-vars "PACK=$REF" -o none
  echo "officer API $OFFICER loads the pack"
fi

# 4. So `azd provision` keeps it.
(cd "$ROOT" && azd env set PACK "$REF" >/dev/null)
echo "gateway $APP loads the pack. Check its log: 'loaded from' with the digest, and the pack name on the 'listening on' line."
