#!/usr/bin/env bash
set -euo pipefail

# Standalone QEMU RISC-V32 virt runner matching the OpenHarmony LiteOS-M course setup.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

QEMU_SYSTEM_RISCV32="${QEMU_SYSTEM_RISCV32:-qemu-system-riscv32}"
OHOS_ROOT="${OHOS_ROOT:-/opt/kernelbuild_riscv64_device_qemu}"
DIST_DIR="${DIST_DIR:-}"
SERIAL="mon:stdio"
DRY_RUN=0
EXTRA_ARGS=()

usage() {
  cat <<'EOF'
Usage: scripts/run-qemu.sh [options] [-- <extra-qemu-args...>]

Options:
  --dist-dir <dir>   Directory containing OHOS_Image and fs-storage.img
                     (default: $DIST_DIR, else ./dist, <ohos-root>/lab12_dist, or
                     <ohos-root>/out/riscv32_virt/qemu_riscv_mini_system_demo)
  --stdio            Use `-serial stdio` (for automated scripts) instead of `-serial mon:stdio`
  --dry-run          Print the resolved QEMU command without launching it
  -h, --help         Show this help message

Environment variables:
  DIST_DIR              Directory containing OHOS_Image and fs-storage.img
  QEMU_SYSTEM_RISCV32   QEMU binary path/name (default: qemu-system-riscv32)
  OHOS_ROOT             OpenHarmony root used for default image lookup
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dist-dir)
      [[ $# -ge 2 ]] || { echo "ERROR: --dist-dir requires an argument" >&2; exit 2; }
      DIST_DIR="$2"
      shift 2
      ;;
    --stdio)
      SERIAL="stdio"
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      EXTRA_ARGS+=("$@")
      break
      ;;
    *)
      echo "ERROR: Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z "${DIST_DIR}" ]]; then
  for candidate in     "${REPO_ROOT}/dist"     "${OHOS_ROOT}/lab12_dist"     "${OHOS_ROOT}/out/riscv32_virt/qemu_riscv_mini_system_demo"; do
    if [[ -s "${candidate}/OHOS_Image" && -s "${candidate}/fs-storage.img" ]]; then
      DIST_DIR="${candidate}"
      break
    fi
  done
  if [[ -z "${DIST_DIR}" ]]; then
    DIST_DIR="${OHOS_ROOT}/out/riscv32_virt/qemu_riscv_mini_system_demo"
  fi
fi

KERNEL="${DIST_DIR}/OHOS_Image"
FS_IMG="${DIST_DIR}/fs-storage.img"

CMD=(
  "${QEMU_SYSTEM_RISCV32}"
  -M virt
  -m 128M
  -bios none
  -kernel "${KERNEL}"
  -global virtio-mmio.force-legacy=false
  -device virtio-gpu-device,xres=800,yres=480
  -device virtio-tablet-device
  -netdev user,id=net0
  -device virtio-net-device,netdev=net0,mac=12:22:33:44:55:66
  -drive "if=pflash,file=${FS_IMG},format=raw,index=1"
  -snapshot
  -display none
  -serial "${SERIAL}"
  -monitor none
  -append "root=/dev/vda or console=ttyS0"
)
if [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; then
  CMD+=("${EXTRA_ARGS[@]}")
fi

if [[ "${DRY_RUN}" -eq 1 ]]; then
  printf '%q ' "${CMD[@]}"
  printf '
'
  exit 0
fi

command -v "${QEMU_SYSTEM_RISCV32}" >/dev/null 2>&1 || {
  echo "ERROR: QEMU binary not found: ${QEMU_SYSTEM_RISCV32}" >&2
  exit 1
}
if [[ ! -s "${KERNEL}" ]]; then
  echo "ERROR: Kernel image missing or empty: ${KERNEL}" >&2
  exit 1
fi
if [[ ! -s "${FS_IMG}" ]]; then
  echo "ERROR: Flash storage image missing or empty: ${FS_IMG}" >&2
  exit 1
fi

exec "${CMD[@]}"
