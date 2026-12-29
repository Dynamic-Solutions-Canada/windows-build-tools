#!/usr/bin/env bash
# Runs ON the Proxmox server, as root: vm/win11-copies.sh sends this file over SSH for every step that
# creates or deletes a temporary copy of win11 or its master image. Nothing here is called by hand.
#
#   delete <copy> [token]      stop and delete a copy; with a token, only the copy created with it
#   create <copy> <token> <expiry seconds> <reserve MB> <min disk GB>
#   master                     print "<vmid> <created, seconds since 1970>" of the current master
#   master-slot <min disk GB>  print the free master number, deleting an unused old master in it
#   prune-masters              delete a master that is not the current one and has no copies
#
# Exit codes: 75 = no room right now, try again later; 76 = there is no master image.
#
# The only VMs this file can delete are the four numbers below, and only when the VM there also has the
# matching name and this tool's marker in its description.
set -euo pipefail

MASTER_VMIDS=(120 121)
MARKER='windows-build-tools-temporary'
WIN11_VMID=110
STATE_DIR=/run/windows-build-tools

# Set VMID and LAST_OCTET for a copy's name; refuses any other name.
use_copy() {
    case "$1" in
        win11-copy1) VMID=122 ;;
        win11-copy2) VMID=123 ;;
        *) echo "copy-server: '$1' is not a temporary copy" >&2; exit 2 ;;
    esac
    COPY_NAME="$1"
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
# VMs have been promised but not touched yet (a VM that just started has used little of its share), and
# less win11's share while it is stopped, so a copy never keeps win11 from starting.
free_memory_mb() {
    local free id pid promised used
    free=$(free -m | awk '/^Mem:/ { print $7 }')
    while read -r id pid promised; do
        if (( pid > 0 )); then
            used=$(awk '/^VmRSS:/ { print int($2 / 1024) }' "/proc/$pid/status" 2>/dev/null || true)
            if (( promised > ${used:-0} )); then
                (( free -= promised - ${used:-0} )) || true
            fi
        elif (( id == WIN11_VMID )); then
            (( free -= promised )) || true
        fi
    done < <(qm list | awk 'NR > 1 { print $1, $NF, $4 }')
    echo "$free"
}

# Exit 75 when the image storage has less than $1 GB free.
require_disk() {
    local free_gb
    free_gb=$(df -BG --output=avail /var/lib/vz | tail -1 | tr -dc '0-9')
    if (( free_gb < $1 )); then
        echo "the server has $free_gb GB of disk free and needs $1 GB" >&2
        exit 75
    fi
}

cmd_create() {
    use_copy "$1"
    local token="$2" expiry="$3" reserve="$4" min_disk="$5" master memory free

    if exists "$VMID"; then
        echo "copy-server: VM $VMID already exists" >&2
        exit 1
    fi
    master=$(cmd_master | cut -d' ' -f1)
    if [[ -z "$master" ]]; then
        echo "there is no master image; run vm/remote.sh master-refresh" >&2
        exit 76
    fi

    require_disk "$min_disk"
    memory=$(setting "$master" memory)
    free=$(free_memory_mb)
    if (( free - memory < reserve )); then
        echo "the server has $free MB of memory to spare (win11's share kept back); a copy needs $memory MB, with $reserve MB left over" >&2
        exit 75
    fi

    # The time limit is set first, so a copy never exists without one. It lives on this server, and
    # works even when the machine that asked for the copy is gone.
    # /run does not allow running programs directly, hence bash below.
    mkdir -p "$STATE_DIR"
    install -m 600 "$0" "$STATE_DIR/copy-server.sh"
    systemctl stop "$COPY_NAME-limit.timer" 2>/dev/null || true
    systemd-run --quiet --collect --unit="$COPY_NAME-limit" --on-active="${expiry}s" \
        /bin/bash "$STATE_DIR/copy-server.sh" delete "$COPY_NAME" "$token"

    # A template's clone shares its disk and stores only what changes.
    qm clone "$master" "$VMID" --name "$COPY_NAME" \
        --description "$MARKER copy of win11, deleted after use. token=$token" >/dev/null
    # The guest takes its address from the card's last part (vm/oem/guest-address.ps1).
    qm set "$VMID" --cores 6 --onboot 0 \
        --net0 "virtio=02:0A:4D:00:00:$(printf '%02X' "$VMID"),bridge=vmbr1" >/dev/null
}

cmd_master() {
    local id created best='' best_created=0
    for id in "${MASTER_VMIDS[@]}"; do
        exists "$id" || continue
        [[ "$(setting "$id" name)" == win11-master && "$(setting "$id" template)" == 1 ]] || continue
        created=$(setting "$id" description | grep -oP 'created=\K[0-9]+' || true)
        if (( ${created:-0} > best_created )); then
            best=$id
            best_created=$created
        fi
    done
    [[ -z "$best" ]] || echo "$best $best_created"
}

# Delete the master VM $1 (current, old or half-made). Proxmox itself refuses while copies use its disk.
delete_master() {
    local name
    name=$(setting "$1" name)
    [[ "$name" == win11-master || "$name" == win11-master-new ]] || name=win11-master
    require_ours "$1" "$name"
    if [[ "$(qm status "$1")" == *running* ]]; then
        qm stop "$1" >/dev/null
    fi
    qm destroy "$1" >/dev/null
}

cmd_prune_masters() {
    local current id
    current=$(cmd_master | cut -d' ' -f1)
    for id in "${MASTER_VMIDS[@]}"; do
        # A half-made master (win11-master-new) belongs to a refresh that may still be running.
        if [[ "$id" != "$current" ]] && exists "$id" && [[ "$(setting "$id" name)" == win11-master ]]; then
            delete_master "$id" 2>/dev/null || true
        fi
    done
}

cmd_master_slot() {
    local current id
    current=$(cmd_master | cut -d' ' -f1)
    for id in "${MASTER_VMIDS[@]}"; do
        [[ "$id" != "$current" ]] || continue
        if exists "$id"; then
            delete_master "$id"
        fi
        require_disk "$1"
        echo "$id"
        return 0
    done
}

command="$1"
shift
case "$command" in
    delete) cmd_delete "$@" ;;
    create) cmd_create "$@" ;;
    master) cmd_master ;;
    master-slot) cmd_master_slot "$@" ;;
    prune-masters) cmd_prune_masters ;;
    *) echo "copy-server: unknown command '$command'" >&2; exit 2 ;;
esac
