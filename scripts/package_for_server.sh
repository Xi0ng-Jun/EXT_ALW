#!/usr/bin/env bash
# Deterministic packager + read-only server preflight checker for /home/wabiwabi/ex_exp_alw.
#
# Usage:
#   scripts/package_for_server.sh [--gepa-src PATH] [OUT_DIR]
#   scripts/package_for_server.sh --print-preflight   # print read-only server preflight snippet
#   scripts/package_for_server.sh --preflight         # run read-only preflight checks on the server
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

EXPECTED_COMMIT="23123b4bc2a0b325ab56b97a296469c67d782551"
EXPECTED_SIDE_EXAM_SHA256="741528c576fefc6348d8af5747f12b9daead714d6a60df8d52dc8bdc2466a2ec"
EXPECTED_V0_HASH_PREFIX="1ed4a20019e7"
EXPECTED_IMAGE="ssap-alw-agent:2.1.302"
EXPECTED_GEPA_COMMIT="ce5b0d6e3d6af6c6dbec6de2c54536bbb961d309"
EXPECTED_GEPA_API_SHA256="bb984286a4dcd9b873860fba5544f6136fa1541f13b3d6ad3064df07c6a5379b"

emit_preflight_snippet() {
  cat <<'EOF'
#!/usr/bin/env bash
# Read-only ALW server preflight check (NEVER prints SSAP_UPSTREAM_KEY or any secret).
# Env inputs (override as needed):
#   HB_REPO     path to Xi0ng-Jun/harness-builder checkout at 23123b4
#   EX_DIR      path to unpacked ex_exp_alw directory (default: parent of this script or ./ex_exp_alw)
#   GEPA_SRC    path to gepa-ai/gepa src directory (optional if vendored or pip-installed)
#   V0_DIR      path to Claude v0 snapshot (e.g. $R/hb-alw-dev-01/harness/versions/v0)
set -euo pipefail

HB_REPO="${HB_REPO:-${PWD}}"
EX_DIR="${EX_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." 2>/dev/null && pwd || echo "${PWD}/ex_exp_alw")}"
GEPA_SRC="${GEPA_SRC:-}"
V0_DIR="${V0_DIR:-}"
EXPECTED_COMMIT="23123b4bc2a0b325ab56b97a296469c67d782551"
EXPECTED_SIDE_EXAM_SHA256="741528c576fefc6348d8af5747f12b9daead714d6a60df8d52dc8bdc2466a2ec"
EXPECTED_V0_HASH_PREFIX="1ed4a20019e7"
EXPECTED_IMAGE="ssap-alw-agent:2.1.302"
EXPECTED_GEPA_COMMIT="ce5b0d6e3d6af6c6dbec6de2c54536bbb961d309"
EXPECTED_GEPA_API_SHA256="bb984286a4dcd9b873860fba5544f6136fa1541f13b3d6ad3064df07c6a5379b"

fail() { echo "[FAIL] $*" >&2; exit 1; }
ok()   { echo "[OK]   $*"; }

# 1. Verify exact harness_builder commit 23123b4 AND pristine tracked source tree
actual_commit="$(git -C "${HB_REPO}" rev-parse HEAD)"
[[ "${actual_commit}" == "${EXPECTED_COMMIT}" ]] || fail "HEAD is ${actual_commit}, expected ${EXPECTED_COMMIT}"
dirty="$(git -C "${HB_REPO}" status --porcelain -- src scenarios scripts)"
if [[ -n "${dirty}" ]]; then
  echo "${dirty}" >&2
  fail "HB_REPO has dirty/untracked files under src/, scenarios/, or scripts/"
fi
ok "harness_builder commit == ${EXPECTED_COMMIT} (clean src/scenarios/scripts)"

# 2. Verify side_exam.py SHA-256
side_exam="${HB_REPO}/scripts/side_exam.py"
[[ -f "${side_exam}" ]] || fail "missing ${side_exam}"
actual_sha="$(sha256sum "${side_exam}" | awk '{print $1}')"
[[ "${actual_sha}" == "${EXPECTED_SIDE_EXAM_SHA256}" ]] || fail "side_exam.py SHA-256 is ${actual_sha}, expected ${EXPECTED_SIDE_EXAM_SHA256}"
ok "side_exam.py SHA-256 == ${EXPECTED_SIDE_EXAM_SHA256}"

# 3. Verify v0 harness tree_hash prefix 1ed4a20019e7
if [[ -z "${V0_DIR}" ]]; then
  V0_DIR="${HB_REPO}/scenarios/alw/harness"
fi
[[ -d "${V0_DIR}" ]] || fail "V0_DIR not found: ${V0_DIR}"
v0_hash="$(PYTHONPATH="${HB_REPO}/src" python3 -B -c "import sys; from harness_builder.harness_repo import tree_hash; print(tree_hash(sys.argv[1]))" "${V0_DIR}")"
[[ "${v0_hash}" == "${EXPECTED_V0_HASH_PREFIX}"* ]] || fail "v0 hash is ${v0_hash}, expected prefix ${EXPECTED_V0_HASH_PREFIX}"
ok "v0 tree_hash == ${v0_hash} (prefix ${EXPECTED_V0_HASH_PREFIX})"

# 4. Verify pinned gepa-ai/gepa @ ce5b0d6e3d6af6c6dbec6de2c54536bbb961d309
if [[ -z "${GEPA_SRC}" && -d "${EX_DIR}/third_party/gepa/src" ]]; then
  GEPA_SRC="${EX_DIR}/third_party/gepa/src"
fi
GEPA_PP="${EX_DIR}:${HB_REPO}/src${GEPA_SRC:+:${GEPA_SRC}}"
if [[ -n "${GEPA_SRC}" && -d "${GEPA_SRC}/../.git" ]]; then
  gepa_commit="$(git -C "${GEPA_SRC}/.." rev-parse HEAD)"
  [[ "${gepa_commit}" == "${EXPECTED_GEPA_COMMIT}" ]] || fail "gepa commit is ${gepa_commit}, expected ${EXPECTED_GEPA_COMMIT}"
fi
gepa_api_sha="$(PYTHONPATH="${GEPA_PP}" python3 -B -c "import hashlib, inspect, gepa, gepa.api, gepa.lm, gepa.utils.stop_condition; p = inspect.getfile(gepa.api); print(hashlib.sha256(open(p, 'rb').read()).hexdigest())")"
[[ "${gepa_api_sha}" == "${EXPECTED_GEPA_API_SHA256}" ]] || fail "gepa/api.py SHA-256 is ${gepa_api_sha}, expected ${EXPECTED_GEPA_API_SHA256} (commit ${EXPECTED_GEPA_COMMIT})"
ok "gepa verified (commit ${EXPECTED_GEPA_COMMIT}, api.py sha256=${gepa_api_sha})"

# 5. Verify Docker image ssap-alw-agent:2.1.302 is present
docker image inspect "${EXPECTED_IMAGE}" >/dev/null 2>&1 || fail "Docker image not found: ${EXPECTED_IMAGE}"
ok "Docker image present: ${EXPECTED_IMAGE}"

# 6. Check active hb.run= containers (warn on other users' containers on shared host; fail on own unless ALLOW_ACTIVE_CONTAINERS=1)
active_hb="$(docker ps --filter 'label=hb.run' --format '{{.ID}} {{.Names}}')"
if [[ -n "${active_hb}" ]]; then
  me="$(id -un)"
  own_prefixes=("/localdata/${me}/")
  [[ -n "${HOME:-}" ]] && own_prefixes+=("${HOME%/}/")
  [[ -n "${WORKDIR:-}" ]] && own_prefixes+=("${WORKDIR%/}/")
  path_is_own() {
    local p="$1"
    local pref
    for pref in "${own_prefixes[@]}"; do
      if [[ "${p}" == "${pref}"* || "${p}/" == "${pref}" ]]; then
        return 0
      fi
    done
    return 1
  }
  own_containers=()
  other_containers=()
  while IFS= read -r line; do
    [[ -z "${line}" ]] && continue
    cid="${line%% *}"
    cname="${line#* }"
    wdir="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "${cid}" 2>/dev/null || true)"
    [[ "${wdir}" == "<no value>" ]] && wdir=""
    is_own=0
    if [[ -n "${wdir}" ]]; then
      path_is_own "${wdir}" && is_own=1
    else
      mounts="$(docker inspect --format '{{range .Mounts}}{{.Source}}{{"\n"}}{{end}}' "${cid}" 2>/dev/null || true)"
      has_mount=0
      while IFS= read -r msrc; do
        [[ -z "${msrc}" || "${msrc}" == "<no value>" ]] && continue
        has_mount=1
        if path_is_own "${msrc}"; then
          is_own=1
          break
        fi
      done <<< "${mounts}"
      [[ "${has_mount}" -eq 0 ]] && is_own=1
    fi
    info="${cid} ${cname}${wdir:+ (${wdir})}"
    if [[ "${is_own}" -eq 1 ]]; then
      own_containers+=("${info}")
    else
      other_containers+=("${info}")
    fi
  done <<< "${active_hb}"

  if [[ "${#other_containers[@]}" -gt 0 ]]; then
    echo "[WARN] active hb.run= container(s) from another user on shared host (not blocking): ${other_containers[*]}" >&2
  fi
  if [[ "${#own_containers[@]}" -gt 0 ]]; then
    printf '%s\n' "${own_containers[@]}" >&2
    if [[ "${ALLOW_ACTIVE_CONTAINERS:-0}" == "1" ]]; then
      echo "[WARN] ALLOW_ACTIVE_CONTAINERS=1 set; continuing despite own active containers" >&2
    else
      fail "active hb.run= container(s) belonging to ${me} detected; wait until idle or set ALLOW_ACTIVE_CONTAINERS=1"
    fi
  else
    ok "zero active hb.run= containers belonging to ${me}"
  fi
else
  ok "zero active hb.run= containers"
fi

# 7. Check upstream credentials are set WITHOUT ever printing their values
if [[ -n "${SSAP_UPSTREAM_KEY:-}" ]]; then
  ok "SSAP_UPSTREAM_KEY is set (value redacted)"
else
  echo "[WARN] SSAP_UPSTREAM_KEY is not set in current shell" >&2
fi
if [[ -n "${SSAP_GATEWAY:-}" ]]; then
  ok "SSAP_GATEWAY is set"
else
  echo "[WARN] SSAP_GATEWAY is not set in current shell" >&2
fi

echo "Recommended launch PYTHONPATH:"
echo "  export PYTHONPATH=\"${GEPA_PP}\""
echo "Preflight passed cleanly."
EOF
}

GEPA_SRC_ARG=""
OUT_DIR_ARG=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --print-preflight)
      emit_preflight_snippet
      exit 0
      ;;
    --preflight)
      shift
      export EX_DIR="${EX_DIR:-${REPO_ROOT}}"
      bash <(emit_preflight_snippet) "$@"
      exit 0
      ;;
    --gepa-src)
      [[ $# -ge 2 ]] || { echo "--gepa-src requires a path" >&2; exit 2; }
      GEPA_SRC_ARG="$2"
      shift 2
      ;;
    -h|--help)
      sed -n '2,8p' "${BASH_SOURCE[0]}"
      exit 0
      ;;
    -*)
      echo "Unknown flag: $1" >&2
      exit 2
      ;;
    *)
      OUT_DIR_ARG="$1"
      shift
      ;;
  esac
done

OUT_DIR="${OUT_DIR_ARG:-${REPO_ROOT}/dist}"
mkdir -p "${OUT_DIR}"
OUT_DIR="$(cd "${OUT_DIR}" && pwd)"

TARBALL="${OUT_DIR}/ex_exp_alw.tar.gz"
MANIFEST="${OUT_DIR}/SHA256SUMS.txt"
PREFLIGHT="${OUT_DIR}/server_preflight.sh"

STAGE_DIR="$(mktemp -d)"
FILE_LIST="$(mktemp)"
trap 'rm -rf "${STAGE_DIR}" "${FILE_LIST}"' EXIT

mkdir -p "${STAGE_DIR}/ex_exp_alw"

# Copy repo files cleanly into staging dir (excluding caches/dist).
(
  cd "${REPO_ROOT}"
  find . \
    \( -name '.git' -o -name '__pycache__' -o -name '.pytest_cache' -o -name '.mypy_cache' \
       -o -name '.ruff_cache' -o -name 'dist' -o -name '*.egg-info' -o -name '.venv' \) -prune \
    -o -type f ! -name '*.pyc' ! -name '*.pyo' ! -name '.DS_Store' \
    -print | sed 's|^\./||' | LC_ALL=C sort | while IFS= read -r rel; do
      mkdir -p "${STAGE_DIR}/ex_exp_alw/$(dirname "${rel}")"
      cp -p "${rel}" "${STAGE_DIR}/ex_exp_alw/${rel}"
    done
)

# Optionally vendor pinned gepa-ai/gepa src tree into ex_exp_alw/third_party/gepa/src.
if [[ -n "${GEPA_SRC_ARG}" ]]; then
  GEPA_SRC_ABS="$(cd "${GEPA_SRC_ARG}" && pwd)"
  [[ -f "${GEPA_SRC_ABS}/gepa/api.py" ]] || { echo "invalid --gepa-src: missing gepa/api.py in ${GEPA_SRC_ABS}" >&2; exit 1; }
  api_sha="$(sha256sum "${GEPA_SRC_ABS}/gepa/api.py" | awk '{print $1}')"
  [[ "${api_sha}" == "${EXPECTED_GEPA_API_SHA256}" ]] || {
    echo "gepa/api.py SHA-256 mismatch: got ${api_sha}, expected ${EXPECTED_GEPA_API_SHA256}" >&2
    exit 1
  }
  mkdir -p "${STAGE_DIR}/ex_exp_alw/third_party/gepa/src"
  (
    cd "${GEPA_SRC_ABS}"
    find gepa \
      \( -name '__pycache__' -o -name '*.egg-info' \) -prune \
      -o -type f ! -name '*.pyc' ! -name '*.pyo' \
      -print | LC_ALL=C sort | while IFS= read -r rel; do
        mkdir -p "${STAGE_DIR}/ex_exp_alw/third_party/gepa/src/$(dirname "${rel}")"
        cp -p "${rel}" "${STAGE_DIR}/ex_exp_alw/third_party/gepa/src/${rel}"
      done
  )
fi

# Build sorted manifest over staged ex_exp_alw/.
(
  cd "${STAGE_DIR}/ex_exp_alw"
  find . -type f -print | sed 's|^\./||' | LC_ALL=C sort > "${FILE_LIST}"
  : > "${MANIFEST}"
  while IFS= read -r rel; do
    sha256sum "${rel}" >> "${MANIFEST}"
  done < "${FILE_LIST}"
)

# Deterministic tarball (fixed mtime, numeric uid/gid 0, gzip -n without filename/timestamp).
tar \
  -C "${STAGE_DIR}/ex_exp_alw" \
  --owner=0 --group=0 --numeric-owner \
  --mtime='UTC 2026-01-01 00:00:00' \
  --transform='s,^,ex_exp_alw/,' \
  -cf - -T "${FILE_LIST}" | gzip -n -9 > "${TARBALL}"

tar_sha="$(sha256sum "${TARBALL}" | awk '{print $1}')"
echo "${tar_sha}  ex_exp_alw.tar.gz" >> "${MANIFEST}"

emit_preflight_snippet > "${PREFLIGHT}"
chmod +x "${PREFLIGHT}"

echo "Packaged ${REPO_ROOT}:"
echo "  Tarball:   ${TARBALL} (sha256=${tar_sha})"
echo "  Manifest:  ${MANIFEST} ($(wc -l < "${MANIFEST}") entries)"
echo "  Preflight: ${PREFLIGHT}"
echo "  Pinned:    commit=${EXPECTED_COMMIT} side_exam=${EXPECTED_SIDE_EXAM_SHA256} v0=${EXPECTED_V0_HASH_PREFIX} gepa=${EXPECTED_GEPA_COMMIT} image=${EXPECTED_IMAGE}"
