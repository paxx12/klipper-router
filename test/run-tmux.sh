#!/bin/bash

set -e

DIR=$(cd "$(dirname "$0")" && pwd)
SESSION="klipper"

if [[ $# -ne 1 ]]; then
    echo "Usage: $0 <config-dir>"
    exit 1
fi

if ! which tmux &>/dev/null; then
    echo "Install: apt install tmux"
    exit 1
fi

if ! which picocom &>/dev/null; then
    echo "Install: apt install picocom"
    exit 1
fi

CONFIG_DIR=$(realpath "$1")

tmux kill-session -t "$SESSION" 2>/dev/null || true

tmux new-session -d -s "$SESSION"
tmux set -g mouse on
tmux set -g pane-border-status top
tmux set -g pane-border-format " #{pane_title} "
tmux set -g pane-active-border-style "fg=green,bold"
tmux set -g pane-border-style "fg=white"
tmux select-pane -T "run.sh"
tmux send-keys -t "$SESSION" "exec '$DIR/run.sh' '$CONFIG_DIR'" Enter

tmux split-window -t "$SESSION" -h -l 70%
FIRST_SERIAL=true

for klippy_cfg in "$CONFIG_DIR"/klippy_*.cfg; do
    name=$(basename "$klippy_cfg" .cfg)
    serial_pty="/tmp/${name}_serial"

    for i in {1..60}; do
        if [ -e "$serial_pty" ]; then
            break
        fi
        sleep 0.5
    done

    if [ -e "$serial_pty" ]; then
        if [ "$FIRST_SERIAL" = true ]; then
            FIRST_SERIAL=false
        else
            tmux split-window -t "$SESSION" -v
        fi
        tmux select-pane -T "$name"
        tmux send-keys -t "$SESSION" "exec picocom -q -b 115200 --imap lfcrlf --omap crcrlf --echo '$serial_pty'" Enter
    fi
done

tmux select-layout -t "$SESSION" main-vertical
tmux resize-pane -t "$SESSION:0.0" -x 30%
tmux select-pane -t "$SESSION:0.1"
tmux attach -t "$SESSION"
