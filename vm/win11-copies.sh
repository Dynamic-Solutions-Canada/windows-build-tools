#!/usr/bin/env bash
# Temporary copies of win11, and the master image they are made from. Sourced by vm/remote.sh, which
# sets NAME, VMID and the tunnel settings and provides server(), open_tunnel() and close_tunnel().
#
# A copy belongs to whoever holds its lock (vm-win11-copy1.lock or vm-win11-copy2.lock, taken by
# vm_copies.py). It is created by session-start and deleted by session-end, by vm_copies.py's keeper as
# soon as the lock is free, or by a time limit on the server, whichever comes first.

COPY_NAMES=(win11-copy1 win11-copy2)
# How long a copy may live, in minutes, unless app_test_lock took it for longer; the server deletes it
# the grace time after that at the latest. The variable is for testing the limit itself.
COPY_MINUTES="${WINDOWS_VM_COPY_MINUTES:-180}"
COPY_GRACE_MINUTES=30
MASTER_WARN_DAYS=30
# A full copy of win11's disk needs about 50 GB, on top of the usual free space.
MASTER_DISK_GB=70

is_copy() { [[ "$1" == win11-copy[12] ]]; }

lock_file() { echo "$TUNNEL_DIR/vm-$1.lock"; }

# Run vm/copy-server.sh on the Proxmox server with these arguments (no spaces in them). It is written
# to a file there first, since it installs itself for the time limit.
copy_server() {
    server "f=\$(mktemp /tmp/copy-server.XXXXXX) && cat >\$f && { bash \$f $*; s=\$?; rm -f \$f; exit \$s; }" <"$VM_DIR/copy-server.sh"
}

# Refuse unless the caller holds the copy's lock: either vm_copies.py passing its own pid, or a shell of
# the test run (APP_TEST_OWNER) that app_test_lock took it for. So no project can end another's copy.
require_copy_lock() {
    local note owner
    note=$(cat "$(lock_file "$NAME")" 2>/dev/null || true)
    if [[ ! -e "$(lock_file "$NAME")" ]] || flock -n "$(lock_file "$NAME")" true; then
        echo "remote.sh: nobody holds $NAME; take it with app_test_use win11-copy and app_test_lock" >&2
        exit 1
    fi
    if [[ -n "${WINDOWS_VM_COPY_HOLDER:-}" && "$note" == "pid $WINDOWS_VM_COPY_HOLDER,"* ]]; then
        return 0
    fi
    owner="${APP_TEST_OWNER:-$(basename "$(git rev-parse --show-toplevel 2>/dev/null || pwd)")}"
    owner="${owner//[^A-Za-z0-9._-]/_}"
    # app_test_lock's own length counts, so a longer session needs only that one setting.
    if [[ -z "${WINDOWS_VM_COPY_MINUTES:-}" && "$note" =~ \ for\ ([0-9]+)\ min, ]] && (( BASH_REMATCH[1] > COPY_MINUTES )); then
        COPY_MINUTES="${BASH_REMATCH[1]}"
    fi
    if [[ "$note" != *"repo app-test (owner $owner)"* ]]; then
        echo "remote.sh: $NAME is in use by another run ($note); this run is '$owner' (APP_TEST_OWNER)" >&2
        exit 1
    fi
}

# Create the copy and start it. Without room on the server it waits, or exits 75 at once when
# WINDOWS_VM_COPY_NO_WAIT is set (a build then keeps watching win11 as well).
cmd_copy_start() {
    local token status started=$SECONDS
    require_copy_lock
    token="$(date +%s)-$$"
    while :; do
        status=0
        copy_server create "$NAME" "$token" $(( (COPY_MINUTES + COPY_GRACE_MINUTES) * 60 )) \
            "$SERVER_RESERVE_MB" "$SERVER_MIN_DISK_GB" || status=$?
        (( status == 75 )) && [[ -z "${WINDOWS_VM_COPY_NO_WAIT:-}" ]] || break
        echo "remote.sh: waiting for room for $NAME"
        sleep 30
    done
    (( status == 0 )) || exit "$status"
    apply_session_hardware
    server "qm start $VMID"
    close_tunnel
    open_tunnel
    echo "remote.sh: $NAME created and starting ($(( SECONDS - started )) s); it takes a minute or two to answer"
}

cmd_copy_end() {
    require_copy_lock
    close_tunnel
    copy_server delete "$NAME"
    # An old master is kept only while copies made from it exist.
    copy_server prune-masters
}

# Print the master's age and the state of both copies.
cmd_copies_status() {
    local master days name state
    master=$(copy_server master)
    if [[ -z "$master" ]]; then
        echo "master image: none, so no copies can be made (vm/remote.sh master-refresh makes it)"
    else
        days=$(( ($(date +%s) - ${master#* }) / 86400 ))
        echo "master image: VM ${master% *}, $days days old"
        if (( days > MASTER_WARN_DAYS )); then
            echo "  it is over $MASTER_WARN_DAYS days old; vm/remote.sh master-refresh brings it up to date with win11"
        fi
    fi
    for name in "${COPY_NAMES[@]}"; do
        state=free
        if [[ -e "$(lock_file "$name")" ]] && ! flock -n "$(lock_file "$name")" true; then
            state="in use ($(cat "$(lock_file "$name")"))"
        fi
        echo "$name: $state"
    done
}

# Make a new master image from win11, then drop the old one. Holds win11's lock throughout, because the
# image starts once with win11's own address to be set up. win11 must be stopped; it is only read. A failure leaves the current master in place.
cmd_master_refresh() {
    local lock slot started=$SECONDS
    lock="$(lock_file win11)"
    mkdir -p "$TUNNEL_DIR"
    exec 9>>"$lock"
    if ! flock -n 9; then
        echo "remote.sh: waiting for win11 ($(cat "$lock"))"
        flock 9
    fi
    echo "pid $$, repo master-refresh" >"$lock"

    use_vm win11
    if [[ "$(vm_state)" != stopped ]]; then
        echo "remote.sh: win11 must be stopped for a new master image; run this again after vm/remote.sh down" >&2
        exit 1
    fi
    if [[ "$(server "qm listsnapshot $VMID")" == *" $SESSION_SNAPSHOT "* ]]; then
        echo "remote.sh: win11 has an unfinished throwaway session; the master must not include it" >&2
        exit 1
    fi

    slot=$(copy_server master-slot "$MASTER_DISK_GB")
    [[ "$slot" =~ ^12[01]$ ]] || { echo "remote.sh: no free master number ('$slot')" >&2; exit 1; }
    MASTER_NEW=$slot
    # The trap names the image first: closing the selected VM's tunnel could otherwise cut win11's.
    trap 'echo "remote.sh: the refresh failed; removing the unfinished image" >&2; use_vm win11-master-new; close_tunnel; copy_server master-slot 0 >/dev/null || true' EXIT
    echo "remote.sh: copying win11's disk to VM $slot"
    server "qm clone 110 $slot --full --name win11-master-new --description 'windows-build-tools-temporary master image of win11. created=$(date +%s)'" >/dev/null
    echo "remote.sh: disk copied after $(( SECONDS - started )) s"

    # "up" does not wait for the lock, and the image is about to use win11's address.
    if [[ "$(vm_state)" != stopped ]]; then
        echo "remote.sh: win11 was started during the refresh" >&2
        exit 1
    fi
    use_vm win11-master-new
    check_can_start
    server "qm start $VMID"
    open_tunnel 9>&-
    set_up_master
    server "qm set $slot --name win11-master >/dev/null && qm template $slot" >/dev/null
    trap - EXIT
    copy_server prune-masters
    echo "remote.sh: new master image ready (VM $slot) after $(( SECONDS - started )) s"
}

# Run guest-address.ps1 -Install in the new image and wait until it has shut itself down.
set_up_master() {
    local options user status=0 deadline=$(( SECONDS + 600 ))
    user=$(grep -oP '^USERNAME=\K.*' "$HOME/.secrets/windows-build-tools/test-vms/vm.env")
    # The image has win11's own host key, so it is checked against the one saved for win11.
    options=(-o BatchMode=yes -o ConnectTimeout=5 -o LogLevel=ERROR -o IdentitiesOnly=yes -i "$HOME/.ssh/id_ed25519"
             -o "UserKnownHostsFile=$HOME/.ssh/known_hosts_win11" -o 'HostKeyAlias=[127.0.0.1]:2229'
             -o ServerAliveInterval=5 -o ServerAliveCountMax=2)
    until ssh "${options[@]}" -p 2243 "$user@127.0.0.1" 'exit 0' 2>/dev/null; do
        (( SECONDS < deadline )) || { echo "remote.sh: the new image did not answer within 10 minutes" >&2; exit 1; }
        sleep 3
    done
    scp -q "${options[@]}" -P 2243 "$VM_DIR/oem/guest-address.ps1" "$user@127.0.0.1:C:/OEM/guest-address.ps1"
    ssh "${options[@]}" -p 2243 "$user@127.0.0.1" \
        'powershell -NoProfile -ExecutionPolicy Bypass -File C:\OEM\guest-address.ps1 -Install' || status=$?
    # Removing the address can drop this connection (ssh then exits 255). The script's last step is the
    # shutdown, so the shutdown below is what proves it finished.
    if (( status != 0 && status != 255 )); then
        echo "remote.sh: setting up the new image failed" >&2
        exit 1
    fi
    until [[ "$(vm_state)" == stopped ]]; do
        (( SECONDS < deadline )) || { echo "remote.sh: the new image did not shut down" >&2; exit 1; }
        sleep 3
    done
    close_tunnel
}
