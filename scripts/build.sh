#!/usr/bin/env bash
set -euo pipefail

# Standalone clean/incremental OpenHarmony LiteOS-M (RISC-V32 QEMU virt) build script
# Intended to run inside the Ubuntu 22.04 OpenHarmony build Docker container.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

OHOS_ROOT="${OHOS_ROOT:-/opt/kernelbuild_riscv64_device_qemu}"
PRODUCT="qemu_riscv_mini_system_demo@ohemu"
OUT_SUBDIR="out/riscv32_virt/qemu_riscv_mini_system_demo"
FS_SRC_REL="vendor/ohemu/qemu_riscv32_mini_system_demo/fs-storage.img"
DIST_DIR="${DIST_DIR:-}"
DO_CLEAN=0
PATCH_FILE=""

usage() {
  cat <<'EOF'
Usage: scripts/build.sh [options]

Options:
  --ohos-root <dir>     OpenHarmony source tree root (default: $OHOS_ROOT or /opt/kernelbuild_riscv64_device_qemu)
  --dist-dir <dir>      Output staging directory for OHOS_Image, fs-storage.img, and SHA256SUMS
                        (default: $DIST_DIR or <ohos-root>/out/riscv32_virt/qemu_riscv_mini_system_demo)
  --apply-patch <file>  Check and apply course_periodic patch into vendor/ohemu before building
                        (pass "default" to use this repo's src/course_periodic.patch)
  --clean               Run `ninja -t clean` in the product output directory before `hb build`
  -h, --help            Show this help message

Environment variables:
  OHOS_ROOT             Overrides default OpenHarmony source root
  DIST_DIR              Overrides default artifact staging directory
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ohos-root)
      [[ $# -ge 2 ]] || { echo "ERROR: --ohos-root requires an argument" >&2; exit 2; }
      OHOS_ROOT="$2"
      shift 2
      ;;
    --dist-dir)
      [[ $# -ge 2 ]] || { echo "ERROR: --dist-dir requires an argument" >&2; exit 2; }
      DIST_DIR="$2"
      shift 2
      ;;
    --apply-patch)
      [[ $# -ge 2 ]] || { echo "ERROR: --apply-patch requires an argument" >&2; exit 2; }
      PATCH_FILE="$2"
      shift 2
      ;;
    --clean)
      DO_CLEAN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ ! -d "${OHOS_ROOT}" ]]; then
  echo "ERROR: OHOS_ROOT directory not found: ${OHOS_ROOT}" >&2
  exit 1
fi

if [[ "${PATCH_FILE}" == "default" ]]; then
  PATCH_FILE="${REPO_ROOT}/src/course_periodic.patch"
fi

if [[ -n "${PATCH_FILE}" ]]; then
  if [[ ! -f "${PATCH_FILE}" ]]; then
    echo "ERROR: Patch file not found: ${PATCH_FILE}" >&2
    exit 1
  fi
  PATCH_ABS="$(cd "$(dirname "${PATCH_FILE}")" && pwd)/$(basename "${PATCH_FILE}")"
  VENDOR_OHEMU="${OHOS_ROOT}/vendor/ohemu"
  if [[ ! -d "${VENDOR_OHEMU}" ]]; then
    echo "ERROR: vendor/ohemu directory not found under ${OHOS_ROOT}" >&2
    exit 1
  fi
  if git -C "${VENDOR_OHEMU}" apply --reverse --check "${PATCH_ABS}" >/dev/null 2>&1; then
    echo "[build.sh] Patch already applied: ${PATCH_ABS}"
  else
    echo "[build.sh] Checking and applying patch: ${PATCH_ABS}"
    git -C "${VENDOR_OHEMU}" apply --check "${PATCH_ABS}"
    git -C "${VENDOR_OHEMU}" apply "${PATCH_ABS}"
  fi
fi

# Source course build environment if available, otherwise configure standard toolchain PATH.
if [[ -f "${OHOS_ROOT}/build-tools/build-env.sh" ]]; then
  # shellcheck disable=SC1091
  source "${OHOS_ROOT}/build-tools/build-env.sh"
else
  cd "${OHOS_ROOT}"
  export PATH="${OHOS_ROOT}/toolchains/gcc_riscv32/bin:${OHOS_ROOT}/prebuilts/build-tools/linux-x86/bin:/root/.local/bin:${PATH}"
  export PYTHONUNBUFFERED=1
fi

cd "${OHOS_ROOT}"
OUT_DIR="${OHOS_ROOT}/${OUT_SUBDIR}"
if [[ -z "${DIST_DIR}" ]]; then
  DIST_DIR="${OUT_DIR}"
fi

command -v riscv32-unknown-elf-gcc >/dev/null 2>&1 || {
  echo "ERROR: riscv32-unknown-elf-gcc not found in PATH" >&2
  exit 1
}
command -v hb >/dev/null 2>&1 || {
  echo "ERROR: hb build tool not found in PATH" >&2
  exit 1
}

echo "[build.sh] OHOS_ROOT = ${OHOS_ROOT}"
echo "[build.sh] PRODUCT   = ${PRODUCT}"
echo "[build.sh] DIST_DIR  = ${DIST_DIR}"
riscv32-unknown-elf-gcc --version | head -n 1

if [[ "${DO_CLEAN}" -eq 1 && -f "${OUT_DIR}/build.ninja" ]]; then
  echo "[build.sh] Running ninja -t clean in ${OUT_DIR} ..."
  ninja -C "${OUT_DIR}" -t clean
fi

hb set -p "${PRODUCT}"
hb build

IMAGE_OUT="${OUT_DIR}/OHOS_Image"
FS_SRC="${OHOS_ROOT}/${FS_SRC_REL}"
if [[ ! -s "${IMAGE_OUT}" ]]; then
  echo "ERROR: Built image missing or empty: ${IMAGE_OUT}" >&2
  exit 1
fi
if [[ ! -s "${FS_SRC}" ]]; then
  echo "ERROR: Storage image missing or empty: ${FS_SRC}" >&2
  exit 1
fi

cp -f "${FS_SRC}" "${OUT_DIR}/fs-storage.img"

mkdir -p "${DIST_DIR}"
OUT_REAL="$(cd "${OUT_DIR}" && pwd)"
DIST_REAL="$(cd "${DIST_DIR}" && pwd)"
if [[ "${DIST_REAL}" != "${OUT_REAL}" ]]; then
  cp -f "${IMAGE_OUT}" "${DIST_DIR}/OHOS_Image"
  if [[ -f "${OUT_DIR}/OHOS_Image.bin" ]]; then
    cp -f "${OUT_DIR}/OHOS_Image.bin" "${DIST_DIR}/OHOS_Image.bin"
  fi
  cp -f "${FS_SRC}" "${DIST_DIR}/fs-storage.img"
fi

SUM_FILES=("OHOS_Image")
if [[ -f "${DIST_DIR}/OHOS_Image.bin" ]]; then
  SUM_FILES+=("OHOS_Image.bin")
fi
SUM_FILES+=("fs-storage.img")

(
  cd "${DIST_DIR}"
  sha256sum "${SUM_FILES[@]}" > SHA256SUMS
)

echo "[build.sh] Build complete. Artifact summary:"
file "${DIST_DIR}/OHOS_Image"
sha256sum "${DIST_DIR}/OHOS_Image"
echo "[build.sh] Checksums written to ${DIST_DIR}/SHA256SUMS"
