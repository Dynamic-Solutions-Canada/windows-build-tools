#!/usr/bin/env bash
# Run a test VM (Windows, Linux or the Android one) on the Proxmox server and reach it through an SSH
# tunnel on fixed loopback ports, so the build bridge, vm/app-test and adb always find it at the same
# address. From the repo root:
#   vm/remote.sh session-start <vm>   # throwaway session: create a Windows copy, or snapshot linux or android; start it
#   vm/remote.sh session-end <vm>     # delete the copy, or roll the disk and settings back
#   vm/remote.sh up <vm>         # checks, start the VM, open the tunnel
#   vm/remote.sh down <vm>       # shut the guest down cleanly, close the tunnel
#   vm/remote.sh tunnel <vm>     # open the tunnel only (the VM is already running)
#   vm/remote.sh status [vm]     # VM state, the server's free memory and disk, the tunnel
#   vm/remote.sh running <vm>    # exit 0 when the VM runs
#   vm/remote.sh screendump <vm> <local.ppm>   # whole screen through the QEMU monitor (for
#                                               # android, the Debian console; use adb screencap)
#   vm/remote.sh copies          # the Windows templates' age and who uses their copies
#   vm/remote.sh template-update win11|win10    # open an update of a template (Windows or tool updates)
#   vm/remote.sh template-finish win11|win10    # make the update the new template
#   vm/remote.sh template-discard win11|win10   # drop the update
# <vm> is win11 (the default) or win10: the temporary copy this run holds (app_test_lock in
# vm/app-test/app-test.sh takes one; win11 and win10 themselves are templates that never run, see
# vm/copies.sh); or linux (an Ubuntu desktop, set up by vm/linux/guest-setup.sh), or android (the emulator
# VM; its setup and adb use are in /development/android-vm/README.md).
#
# The guests are ordinary Proxmox VMs (qm), on the server's private NAT bridge (vmbr1) with fixed
# addresses and no public ports: only this tunnel, through the server's own SSH, reaches them. They
# start only on demand and are excluded from the server's nightly backup; template-finish backs up a new
# template itself. (Until December 11, 2026 the Windows ones ran as dockurr/windows containers on the
# home server; the templates come from those disks.)
#
# For linux and android, session-start takes a Proxmox snapshot of the stopped VM, and session-end shuts
# it down and rolls back to it, settings included. Any session survives guest restarts, so it can switch
# display languages (vm/app-test/capture-locales.sh does).
#
# Settings: WINDOWS_VM_PROXMOX_SSH_HOST (default proxmox) is the SSH alias of the Proxmox server, which
# must log in as root (qm needs it).
set -euo pipefail

VM_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SSH_HOST="${WINDOWS_VM_PROXMOX_SSH_HOST:-proxmox}"
TUNNEL_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/windows-build-tools"
# Memory the server keeps available for its other guests while a test VM runs, in MB.
SERVER_RESERVE_MB=4096
# Free space the image storage must keep before a start, in GB: the guests' qcow2 disks grow as
# the guest writes, and a throwaway session's snapshot keeps the old blocks until session-end.
SERVER_MIN_DISK_GB=40
SERVER_STORAGE_PATH=/var/lib/vz
SESSION_SNAPSHOT=apptest-session

# shellcheck source=copies.sh
source "$VM_DIR/copies.sh"

# Set the settings for one VM: its name (which the build lock, known_hosts files and app-test use),
# Proxmox VMID, address on the private bridge, and tunnel forwards as "local port:guest port".
use_vm() {
    case "$1" in
        win11-copy1) use_windows_vm 122 2241 3391 ;;
        win11-copy2) use_windows_vm 123 2242 3392 ;;
        win11-copy3) use_windows_vm 124 2243 3393 ;;
        win10-copy1) use_windows_vm 125 2244 3394 ;;
        win10-copy2) use_windows_vm 126 2245 3395 ;;
        win11-update) use_windows_vm 120 2246 3396 ;;
        win10-update) use_windows_vm 121 2247 3397 ;;
        linux)
            VMID=113
            GUEST_IP=10.77.0.113
            FORWARDS=(2232:22)
            ;;
        android)
            VMID=112
            GUEST_IP=10.77.0.112
            FORWARDS=(2231:22 5555:5555)
            ;;
        *)
            echo "remote.sh: unknown VM '$1' (win11, win10, linux or android)" >&2
            exit 2
            ;;
    esac
    NAME="$1"
    TUNNEL_SOCKET="$TUNNEL_DIR/tunnel-$NAME.sock"
}

# A Windows copy or update VM: its number is also the last part of its address (vm/oem/guest-address.ps1).
use_windows_vm() {
    VMID=$1
    GUEST_IP=10.77.0.$1
    FORWARDS=("$2:22" "$3:3389")
}

# Run a command on the Proxmox server.
server() {
    ssh -o BatchMode=yes "$SSH_HOST" "$@"
}

# Print the VM's state as qm reports it (running, stopped), or nothing when the server does not answer.
vm_state() {
    server "qm status $VMID" 2>/dev/null | awk '{ print $2 }' || true
}

tunnel_open() {
    ssh -S "$TUNNEL_SOCKET" -O check "$SSH_HOST" >/dev/null 2>&1
}

# Refuse to start when the server cannot take the VM: a stale tunnel holding this VM's local ports,
# too little memory or disk.
check_can_start() {
    local memory_mb available free_gb

    if tunnel_open; then
        echo "remote.sh: a tunnel for $NAME is already open while the VM is stopped; run vm/remote.sh down first" >&2
        exit 1
    fi

    memory_mb=$(server "qm config $VMID" | awk '/^memory:/ { print $2 }')
    available=$(server free -m | awk '/^Mem:/ { print $7 }')
    # Copies that only wait for a next build give way.
    while (( available - memory_mb < SERVER_RESERVE_MB )) && drop_idle_copy; do
        available=$(server free -m | awk '/^Mem:/ { print $7 }')
    done
    if (( available - memory_mb < SERVER_RESERVE_MB )); then
        echo "remote.sh: $SSH_HOST has $available MB available; $NAME needs $memory_mb MB and the server keeps $SERVER_RESERVE_MB MB for its other guests" >&2
        exit 1
    fi

    free_gb=$(server df -BG --output=avail "$SERVER_STORAGE_PATH" | tail -1 | tr -dc '0-9')
    if (( free_gb < SERVER_MIN_DISK_GB )); then
        echo "remote.sh: $SSH_HOST has $free_gb GB free in $SERVER_STORAGE_PATH; $NAME needs at least $SERVER_MIN_DISK_GB GB" >&2
        exit 1
    fi
}

# Open the SSH tunnel in the background, once; a tunnel that is already open is reused. The session
# runs a loop on the server that ends when the VM stops, so the tunnel closes with it, whoever
# stopped it.
open_tunnel() {
    local forward args=()

    mkdir -p "$TUNNEL_DIR"
    if tunnel_open; then
        echo "remote.sh: tunnel for $NAME already open"
        return 0
    fi
    for forward in "${FORWARDS[@]}"; do
        args+=(-L "127.0.0.1:${forward%%:*}:$GUEST_IP:${forward#*:}")
    done
    # The backgrounded ssh must not keep this script's output open (a caller piping it would wait for
    # the tunnel to close), so its output goes to a log, shown when it fails to start.
    if ! ssh -f -n -M -S "$TUNNEL_SOCKET" \
        -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
        "${args[@]}" "$SSH_HOST" \
        "while qm status $VMID | grep -q running; do sleep 20; done" \
        >"$TUNNEL_DIR/tunnel-$NAME.log" 2>&1; then
        cat "$TUNNEL_DIR/tunnel-$NAME.log" >&2
        echo "remote.sh: could not open the tunnel for $NAME" >&2
        return 1
    fi
    echo "remote.sh: tunnel for $NAME open (local ports ${FORWARDS[*]%%:*})"
}

close_tunnel() {
    if tunnel_open; then
        ssh -S "$TUNNEL_SOCKET" -O exit "$SSH_HOST" >/dev/null 2>&1 || true
        echo "remote.sh: tunnel for $NAME closed"
    fi
}

cmd_up() {
    if is_copy "$NAME"; then
        require_copy_lock
        # A copy that does not exist yet is created; one shut down with "down" just starts again.
        if [[ -z "$(vm_state)" ]]; then
            cmd_copy_start
            return
        fi
    fi
    if [[ "$(vm_state)" == running ]]; then
        echo "remote.sh: $NAME (VM $VMID) is already running on $SSH_HOST"
        open_tunnel
        return 0
    fi
    check_can_start
    server "qm start $VMID"
    open_tunnel
    echo "remote.sh: $NAME is starting on $SSH_HOST; it takes a minute or two to answer"
}

# Shut the guest down cleanly, giving it two minutes, then close the
# tunnel. A guest that has not stopped by then is stopped hard, so the next start never finds it
# half-running.
cmd_down() {
    if is_copy "$NAME"; then
        require_copy_lock
    fi
    if [[ "$(vm_state)" == running ]]; then
        server "qm shutdown $VMID --timeout 120 --forceStop 1"
    else
        echo "remote.sh: $NAME (VM $VMID) is not running on $SSH_HOST"
    fi
    close_tunnel
}

# Begin a throwaway session: the VM must be stopped, so the snapshot holds a cleanly shut-down disk.
cmd_session_start() {
    if [[ "$(vm_state)" == running ]]; then
        echo "remote.sh: stop $NAME first (vm/remote.sh down); a throwaway session starts from a stopped disk" >&2
        exit 1
    fi
    if server "qm listsnapshot $VMID" | grep -q " $SESSION_SNAPSHOT "; then
        echo "remote.sh: $NAME already has the $SESSION_SNAPSHOT snapshot from an unfinished session; run session-end first" >&2
        exit 1
    fi
    check_can_start
    server "qm snapshot $VMID $SESSION_SNAPSHOT --description 'vm/remote.sh throwaway session, $(date -u +%FT%TZ)'"
    echo "remote.sh: snapshot $SESSION_SNAPSHOT taken; session-end rolls $NAME back to it"
    apply_session_hardware
    cmd_up
}

# Give the session its own hardware: the snapshot
# holds the VM's settings too, so session-end's rollback puts them back. WINDOWS_VM_SESSION_VGA
# replaces the display adapter (none, to add one through the arguments), and WINDOWS_VM_SESSION_ARGS
# adds raw QEMU arguments, quoted as a shell would split them, for example a 3840 x 2160 virtio-vga
# display and a sound card for Store screenshots.
apply_session_hardware() {
    local settings=()
    if [[ -n "${WINDOWS_VM_SESSION_VGA:-}" ]]; then
        settings+=(--vga "$WINDOWS_VM_SESSION_VGA")
    fi
    if [[ -n "${WINDOWS_VM_SESSION_ARGS:-}" ]]; then
        settings+=(--args "$WINDOWS_VM_SESSION_ARGS")
    fi
    (( ${#settings[@]} )) || return 0
    server "qm set $VMID $(printf '%q ' "${settings[@]}")" >/dev/null
    echo "remote.sh: session hardware set (${settings[*]})"
}

# End a throwaway session: stop the VM, roll its disk back to the session's snapshot and remove it.
cmd_session_end() {
    cmd_down
    if ! server "qm listsnapshot $VMID" | grep -q " $SESSION_SNAPSHOT "; then
        echo "remote.sh: $NAME has no $SESSION_SNAPSHOT snapshot; nothing to roll back" >&2
        exit 1
    fi
    server "qm rollback $VMID $SESSION_SNAPSHOT && qm delsnapshot $VMID $SESSION_SNAPSHOT"
    echo "remote.sh: $NAME rolled back; the session's changes are gone"
}

cmd_status() {
    echo "$NAME on $SSH_HOST (VM $VMID): $(vm_state)"
    if tunnel_open; then
        echo "tunnel: open"
    else
        echo "tunnel: closed"
    fi
    if is_copy "$NAME"; then
        echo "throwaway session: open (session-end deletes this copy)"
    elif server "qm listsnapshot $VMID" | grep -q " $SESSION_SNAPSHOT "; then
        echo "throwaway session: open (session-end rolls it back)"
    fi
    server "free -m | awk '/^Mem:/ { print \"server memory available: \" \$7 \" MB\" }'; df -h --output=avail $SERVER_STORAGE_PATH | tail -1 | sed 's|^ *|server disk free for $SERVER_STORAGE_PATH: |'"
}

# Save the guest's whole screen as a PPM on this machine, through the QEMU monitor.
cmd_screendump() {
    local out="$1" remote="/tmp/apptest-screendump-$VMID.ppm"
    server "rm -f $remote; qm monitor $VMID <<< 'screendump $remote' >/dev/null 2>&1; for i in \$(seq 1 20); do s=\$(stat -c %s $remote 2>/dev/null || echo 0); [ \"\$s\" -gt 0 ] && [ \"\$s\" = \"\${p:-}\" ] && break; p=\$s; sleep 0.5; done"
    scp -q "$SSH_HOST:$remote" "$out"
    server "rm -f $remote"
}

usage() {
    echo "usage: vm/remote.sh up|down|tunnel|status|session-start|session-end|running [win11|win10|linux|android]" >&2
    echo "       vm/remote.sh copies" >&2
    echo "       vm/remote.sh template-update|template-finish|template-discard win11|win10" >&2
    echo "       vm/remote.sh screendump win11|win10|linux|android <out.ppm>" >&2
    exit 2
}

main() {
    local command="${1:-}" vm="${2:-win11}" copy

    # Phase 1: commands about the templates, not about one VM.
    case "$command" in
        copies) cmd_copies_status; return ;;
        template-update|template-finish|template-discard)
            is_system "${2:-}" || usage
            "cmd_${command/-/_}" "$2"
            return
            ;;
    esac

    # Phase 2: win11 and win10 mean the copy this run holds.
    if is_system "$vm"; then
        copy=$(held_copy "$vm")
        if [[ -z "$copy" ]]; then
            explain_template "$command" "$vm"
            return
        fi
        vm=$copy
    fi

    use_vm "$vm"
    case "$command" in
        up) cmd_up ;;
        down) cmd_down ;;
        tunnel) open_tunnel ;;
        status) cmd_status ;;
        session-start) if is_copy "$NAME"; then cmd_copy_start; else cmd_session_start; fi ;;
        session-end) if is_copy "$NAME"; then cmd_copy_end; else cmd_session_end; fi ;;
        running) [[ "$(vm_state)" == running ]] ;;
        screendump) cmd_screendump "${3:?screendump needs an output path}" ;;
        *) usage ;;
    esac
}

main "$@"
