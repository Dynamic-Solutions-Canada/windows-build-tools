#!/usr/bin/env bash
# Runs ON the Proxmox server, as root: vm/copies.sh sends this file over SSH for every step that creates
# or deletes a temporary copy, or replaces a template. Nothing here is called by hand.
#
# <system> is win11 or win10. Its template (VM 110 or 111) never runs; copies share its disk.
#   delete <copy> [token]      stop and delete a copy; with a token, only the copy created with it
#   create <copy> <token> <expiry seconds> <reserve MB> <min disk GB>
#   template <system>          print "<vmid> <created, seconds since 1970>" of the template
#   update-start <system> <reserve MB> <min disk GB>   full, separate copy of the template, to change by hand
#   update-ready <system>      record that the update VM is set up and shut down
#   update-is-ready <system>   exit 0 when it is
#   update-swap <system>       make the ready update VM the new template, under the template's number
#   update-delete <system>     delete the update VM
#
# Exit codes: 75 = no room right now, or the template is in use: try again later; 76 = no template.
#
# This file can delete only the numbers below, and only when the VM there also has the matching name and
# this tool's marker in its description.
set -euo pipefail

MARKER='windows-build-tools-temporary'
STATE_DIR=/run/windows-build-tools

# Set COPY_NAME, VMID, CORES and SYSTEM for a copy's name; refuses any other name.
use_copy() {
    case "$1" in
        win11-copy1) VMID=122 CORES=6 ;;
        win11-copy2) VMID=123 CORES=6 ;;
        win11-copy3) VMID=124 CORES=6 ;;
        win10-copy1) VMID=125 CORES=4 ;;
        win10-copy2) VMID=126 CORES=4 ;;
        *) echo "copy-server: '$1' is not a temporary copy" >&2; exit 2 ;;
    esac
    COPY_NAME="$1"
    use_system "${1%-copy*}"
}

# Set SYSTEM, TEMPLATE_VMID and UPDATE_VMID; refuses any other name.
use_system() {
    case "$1" in
        win11) TEMPLATE_VMID=110 UPDATE_VMID=120 ;;
        win10) TEMPLATE_VMID=111 UPDATE_VMID=121 ;;
        *) echo "copy-server: '$1' has no template" >&2; exit 2 ;;
    esac
    SYSTEM="$1"
}

exists() { [[ -e "/etc/pve/qemu-server/$1.conf" ]]; }

# Print one setting of a VM's current configuration (snapshots left out).
setting() { qm config "$1" | sed -n "s/^$2: //p"; }

# Fail unless VM $1 is named $2 and carries this tool's marker.
require_ours() {
    if [[ "$(setting "$1" name)" != "$2" || "$(setting "$1" description)" != *"$MARKER"* ]]; then
        echo "copy-server: VM $1 is not this tool's $2; leaving it alone" >&2
        exit 1
    fi
}

# A network card whose last part is the VM's number: the guest takes its address from it
# (vm/oem/guest-address.ps1).
network_card() { echo "virtio=02:0A:4D:00:00:$(printf '%02X' "$1"),bridge=vmbr1"; }

cmd_delete() {
    use_copy "$1"
    local token="${2:-}"

    if exists "$VMID"; then
        require_ours "$VMID" "$COPY_NAME"
        if [[ -n "$(setting "$VMID" template)" ]]; then
            echo "copy-server: VM $VMID is a template, not a copy; leaving it alone" >&2
            exit 1
        fi
        # The time limit names the copy it was set for; a newer copy in the same place is not its business.
        if [[ -n "$token" && "$(setting "$VMID" description)" != *"token=$token"* ]]; then
            return 0
        fi
        qm stop "$VMID" >/dev/null
        qm destroy "$VMID" >/dev/null
        echo "deleted $COPY_NAME (VM $VMID)"
    fi
    # Without a token this is the normal end of a copy, so its time limit goes too.
    if [[ -z "$token" ]]; then
        systemctl stop "$COPY_NAME-limit.timer" 2>/dev/null || true
    fi
}

# Print the memory in MB that is really free for a new VM: what the server reports, less what running
# VMs have been promised but not touched yet (a VM that just started has used little of its share).
free_memory_mb() {
    local free pid promised used
    free=$(free -m | awk '/^Mem:/ { print $7 }')
    while read -r pid promised; do
        (( pid > 0 )) || continue
        used=$(awk '/^VmRSS:/ { print int($2 / 1024) }' "/proc/$pid/status" 2>/dev/null || true)
        if (( promised > ${used:-0} )); then
            (( free -= promised - ${used:-0} )) || true
        fi
    done < <(qm list | awk 'NR > 1 { print $NF, $4 }')
    echo "$free"
}

# Exit 75 unless a VM like the template fits with $1 MB of memory left over and $2 GB of disk free.
require_room() {
    local free_gb memory free
    free_gb=$(df -BG --output=avail /var/lib/vz | tail -1 | tr -dc '0-9')
    if (( free_gb < $2 )); then
        echo "the server has $free_gb GB of disk free and needs $2 GB" >&2
        exit 75
    fi
    memory=$(setting "$TEMPLATE_VMID" memory)
    free=$(free_memory_mb)
    if (( free - memory < $1 )); then
        echo "the server has $free MB of memory to spare; this VM needs $memory MB, with $1 MB left over" >&2
        exit 75
    fi
}

# Exit 76 unless the system's template is in place.
require_template() {
    if ! exists "$TEMPLATE_VMID" || [[ "$(setting "$TEMPLATE_VMID" template)" != 1 ]]; then
        echo "VM $TEMPLATE_VMID is not a template, so no copies of $SYSTEM can be made" >&2
        exit 76
    fi
    require_ours "$TEMPLATE_VMID" "$SYSTEM"
}

# Run qm clone with these arguments. Proxmox locks the storage while it copies a whole disk (a template
# update or swap, about a minute) and a clone asked for meanwhile fails, so that failure is tried again.
clone_when_unlocked() {
    local output deadline=$(( SECONDS + 300 ))
    while ! output=$(qm clone "$@" 2>&1); do
        if [[ "$output" != *"can't lock file"* ]] || (( SECONDS >= deadline )); then
            echo "$output" >&2
            return 1
        fi
        sleep 2
    done
}

cmd_create() {
    use_copy "$1"
    local token="$2" expiry="$3" reserve="$4" min_disk="$5"

    if exists "$VMID"; then
        echo "copy-server: VM $VMID already exists" >&2
        exit 1
    fi
    require_template
    require_room "$reserve" "$min_disk"

    # The time limit is set first, so a copy never exists without one. It lives on this server, and
    # works even when the machine that asked for the copy is gone.
    # /run does not allow running programs directly, hence bash below.
    mkdir -p "$STATE_DIR"
    install -m 600 "$0" "$STATE_DIR/copy-server.sh"
    systemctl stop "$COPY_NAME-limit.timer" 2>/dev/null || true
    systemd-run --quiet --collect --unit="$COPY_NAME-limit" --on-active="${expiry}s" \
        /bin/bash "$STATE_DIR/copy-server.sh" delete "$COPY_NAME" "$token"

    # A template's clone shares its disk and stores only what changes.
    clone_when_unlocked "$TEMPLATE_VMID" "$VMID" --name "$COPY_NAME" \
        --description "$MARKER copy of $SYSTEM, deleted after use. token=$token"
    qm set "$VMID" --cores "$CORES" --onboot 0 --net0 "$(network_card "$VMID")" >/dev/null
}

cmd_template() {
    use_system "$1"
    exists "$TEMPLATE_VMID" || return 0
    [[ "$(setting "$TEMPLATE_VMID" template)" == 1 ]] || return 0
    echo "$TEMPLATE_VMID $(setting "$TEMPLATE_VMID" description | grep -oP 'created=\K[0-9]+' || echo 0)"
}

cmd_update_start() {
    use_system "$1"
    if exists "$UPDATE_VMID"; then
        echo "an update of $SYSTEM is already open (VM $UPDATE_VMID): finish or discard it" >&2
        exit 1
    fi
    require_template
    require_room "$2" "$3"
    clone_when_unlocked "$TEMPLATE_VMID" "$UPDATE_VMID" --full --name "$SYSTEM-update" \
        --description "$MARKER update of the $SYSTEM template, in progress"
    qm set "$UPDATE_VMID" --onboot 0 --net0 "$(network_card "$UPDATE_VMID")" >/dev/null
}

# Fail unless the update VM exists, is ours and is shut down.
require_stopped_update() {
    exists "$UPDATE_VMID" || { echo "no update of $SYSTEM is open" >&2; exit 1; }
    require_ours "$UPDATE_VMID" "$SYSTEM-update"
    [[ "$(qm status "$UPDATE_VMID")" == *stopped* ]] || { echo "VM $UPDATE_VMID is still running" >&2; exit 1; }
}

cmd_update_ready() {
    use_system "$1"
    require_stopped_update
    qm set "$UPDATE_VMID" --description "$MARKER update of the $SYSTEM template, ready" >/dev/null
}

cmd_update_is_ready() {
    use_system "$1"
    exists "$UPDATE_VMID" && [[ "$(setting "$UPDATE_VMID" description)" == *", ready"* ]]
}

# Until the last step the update VM still holds everything, so an interrupted swap can be run again.
cmd_update_swap() {
    use_system "$1"
    require_stopped_update
    cmd_update_is_ready "$SYSTEM" || { echo "the update of $SYSTEM is not ready" >&2; exit 1; }
    if exists "$TEMPLATE_VMID"; then
        require_ours "$TEMPLATE_VMID" "$SYSTEM"
        # Proxmox itself refuses while a copy uses the template's disk.
        qm destroy "$TEMPLATE_VMID" >/dev/null || exit 75
    fi
    qm clone "$UPDATE_VMID" "$TEMPLATE_VMID" --full --name "$SYSTEM" \
        --description "$MARKER template of $SYSTEM; copies are made from it. created=$(date +%s)" >/dev/null
    qm template "$TEMPLATE_VMID" >/dev/null
    qm destroy "$UPDATE_VMID" >/dev/null
}

cmd_update_delete() {
    use_system "$1"
    exists "$UPDATE_VMID" || { echo "no update of $SYSTEM is open" >&2; exit 1; }
    require_ours "$UPDATE_VMID" "$SYSTEM-update"
    if ! exists "$TEMPLATE_VMID"; then
        echo "copy-server: VM $UPDATE_VMID is the only $SYSTEM left; finish the update instead" >&2
        exit 1
    fi
    qm stop "$UPDATE_VMID" >/dev/null
    qm destroy "$UPDATE_VMID" >/dev/null
}

command="$1"
shift
case "$command" in
    delete) cmd_delete "$@" ;;
    create) cmd_create "$@" ;;
    template) cmd_template "$@" ;;
    update-start) cmd_update_start "$@" ;;
    update-ready) cmd_update_ready "$@" ;;
    update-is-ready) cmd_update_is_ready "$@" ;;
    update-swap) cmd_update_swap "$@" ;;
    update-delete) cmd_update_delete "$@" ;;
    *) echo "copy-server: unknown command '$command'" >&2; exit 2 ;;
esac
