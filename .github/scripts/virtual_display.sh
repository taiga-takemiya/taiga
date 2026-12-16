#!/usr/bin/env bash
# Start a virtual X display (Xvfb) with a window manager (openbox) for the Linux checks, and
# wait until both answer.
#
# usage: virtual_display.sh [:N] [WIDTHxHEIGHT]      (default :99 1920x1080)
#
# Prints only DISPLAY=:N on standard output, so that a workflow can append it to $GITHUB_ENV.
# What happened goes to display.txt (and xvfb.log, openbox.log) in the current folder.
# Both programs keep running after this script ends; the job's end stops them.
set -euo pipefail

display="${1:-:99}"
size="${2:-1920x1080}"
facts=display.txt

wait_for() {  # wait_for SECONDS COMMAND...: true once the command succeeds
    local tries=$(( $1 * 5 ))
    shift
    for _ in $(seq 1 "$tries"); do
        if "$@" > /dev/null 2>&1; then
            return 0
        fi
        sleep 0.2
    done
    return 1
}

has_window_manager() {
    xprop -display "$display" -root _NET_SUPPORTING_WM_CHECK | grep -q "window id"
}

: > "$facts"
nohup Xvfb "$display" -screen 0 "${size}x24" -nolisten tcp < /dev/null > xvfb.log 2>&1 &
echo "Xvfb $display -screen 0 ${size}x24: process $!" >> "$facts"
if ! wait_for 20 xdpyinfo -display "$display"; then
    echo "Xvfb did not start; its log:" >> "$facts"
    cat xvfb.log >> "$facts"
    cat "$facts" >&2
    exit 1
fi
xdpyinfo -display "$display" | grep -E "dimensions|resolution|depth of root" >> "$facts"

DISPLAY="$display" nohup openbox < /dev/null > openbox.log 2>&1 &
echo "openbox: process $!" >> "$facts"
if ! wait_for 20 has_window_manager; then
    echo "openbox did not start; its log:" >> "$facts"
    cat openbox.log >> "$facts"
    cat "$facts" >&2
    exit 1
fi
echo "window manager: $(xprop -display "$display" -root _NET_SUPPORTING_WM_CHECK)" >> "$facts"
cat "$facts" >&2
echo "DISPLAY=$display"
