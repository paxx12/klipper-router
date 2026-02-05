#!/bin/bash

set -e

DIR=$(cd "$(dirname "$0")" && pwd)
ROOT_DIR="$DIR/.."
TMPDIR="$ROOT_DIR/tmp"
KLIPPER_DIR="$TMPDIR/klipper"
VENV_DIR="$TMPDIR/klipper-venv"
PIDS=""

if [[ $# -ne 1 ]]; then
    echo "Usage: $0 <config-dir>"
    exit 1
fi

CONFIG_DIR=$(realpath "$1")

cleanup() {
    echo "Cleaning up..."
    kill $PIDS 2>/dev/null
    rm -f /tmp/klippy_main_uds /tmp/klippy_afc_uds
    exit 0
}

trap cleanup INT TERM EXIT

mkdir -p "$TMPDIR"

if [ ! -d "$KLIPPER_DIR" ]; then
    echo "Cloning klipper..."
    git clone --depth 1 https://github.com/Klipper3d/klipper.git "$KLIPPER_DIR"
fi

if [ ! -d "$VENV_DIR" ]; then
    echo "Setting up virtualenv..."
    python3 -m venv "$VENV_DIR"
    "$VENV_DIR/bin/pip" install --upgrade pip
    "$VENV_DIR/bin/pip" install -r "$KLIPPER_DIR/scripts/klippy-requirements.txt"
fi

HOST_MCU_DIR="$TMPDIR/klipper-host-mcu"
HOST_MCU="$HOST_MCU_DIR/klipper.elf"
if [ ! -f "$HOST_MCU" ]; then
    echo "Building klipper_host_mcu..."
    mkdir -p "$HOST_MCU_DIR"
    cat > "$HOST_MCU_DIR/.config" <<EOF
CONFIG_LOW_LEVEL_OPTIONS=y
CONFIG_MACH_LINUX=y
EOF
    make -C "$KLIPPER_DIR" OUT="$HOST_MCU_DIR/" KCONFIG_CONFIG="$HOST_MCU_DIR/.config" olddefconfig
    make -C "$KLIPPER_DIR" OUT="$HOST_MCU_DIR/" KCONFIG_CONFIG="$HOST_MCU_DIR/.config"
fi

set -eo pipefail

cd "$CONFIG_DIR"

for klippy_cfg in klippy_*.cfg; do
    name=$(basename "$klippy_cfg" .cfg)
    sock="/tmp/${name}_uds"
    rm -f "$sock"

    if [[ "$klippy_cfg" == klippy_host_* ]]; then
        hostmcu_pty="/tmp/${name}_hostmcu"
        rm -f "$hostmcu_pty"

        echo "Starting host_mcu [$name]..."
        "$HOST_MCU" -I "$hostmcu_pty" 2>&1 | ts "[$name:mcu]" &
        PIDS="$PIDS $!"

        echo "Waiting for host_mcu pty [$name]..."
        for i in {1..30}; do
            if [ -e "$hostmcu_pty" ]; then
                break
            fi
            sleep 0.1
        done
    fi

    serial_pty="/tmp/${name}_serial"
    rm -f "$serial_pty"

    log_file="$TMPDIR/${name}.log"

    echo "Starting klippy [$name]..."
    "$VENV_DIR/bin/python" "$KLIPPER_DIR/klippy/klippy.py" \
        "$klippy_cfg" \
        -l /dev/stderr \
        -a "$sock" \
        -I "$serial_pty" 2>&1 | tee "$log_file" | ts "[$name]" &
    PIDS="$PIDS $!"

    echo "Waiting for klippy socket [$name]..."
    for i in {1..30}; do
        if [ -S "$sock" ]; then
            break
        fi
        sleep 0.5
    done
done

echo "Starting klipper_router..."
"$VENV_DIR/bin/python" "$ROOT_DIR/src/klipper_router.py" \
    -c "router.cfg" \
    -v 2>&1 | tee "$TMPDIR/router.log" | ts "[router]" &
PIDS="$PIDS $!"

echo
echo "=== All services started ==="
echo "Press Ctrl+C to stop"
echo

wait -n
echo "One of the processes has exited, cleaning up..."
