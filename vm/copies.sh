#!/usr/bin/env bash
# Temporary copies of win11 and win10, and the templates they are made from. Sourced by vm/remote.sh,
# which sets NAME, VMID and the tunnel settings and provides server(), open_tunnel() and close_tunnel().
#
# A copy belongs to whoever holds its lock (for example vm-win11-copy1.lock, taken by vm_copies.py). It
# is created by session-start and deleted by session-end, by vm_copies.py's keeper once nobody needs it,
# or by a time limit on the server, whichever comes first.

# How long a copy may live, in minutes, unless app_test_lock took it for longer; the server deletes it
# the grace time after that at the latest. The variable is for testing the limit itself.
COPY_MINUTES="${WINDOWS_VM_COPY_MINUTES:-180}"
COPY_GRACE_MINUTES=30
TEMPLATE_WARN_DAYS=30
# An update keeps a second full disk, about 50 GB, on top of the usual free space.
UPDATE_DISK_GB=90
# Where a new template is backed up. The backup server removes old ones by its own rule.
TEMPLATE_BACKUP_STORAGE=pbs-guests

is_system() { [[ "$1" == win11 || "$1" == win10 ]]; }
is_copy() { [[ "$1" == win1[01]-copy[0-9] ]]; }

copy_names() {
    case "$1" in
        win11) echo win11-copy1 win11-copy2 win11-copy3 ;;
        win10) echo win10-copy1 win10-copy2 ;;
    esac
}

lock_file() { echo "$TUNNEL_DIR/vm-$1.lock"; }

is_held() { [[ -e "$(lock_file "$1")" ]] && ! flock -n "$(lock_file "$1")" true; }

# Who this run is, as vm/app-test/app-test.sh names it.
run_owner() {
    local owner="${APP_TEST_OWNER:-$(basename "$(git rev-parse --show-toplevel 2>/dev/null || pwd)")}"
    echo "${owner//[^A-Za-z0-9._-]/_}"
}

# Print the copy of system $1 that this run holds, or nothing.
held_copy() {
    local copy owner
    owner=$(run_owner)
    for copy in $(copy_names "$1"); do
        if [[ "$(cat "$(lock_file "$copy")" 2>/dev/null)" == *"repo app-test (owner $owner)"* ]] && is_held "$copy"; then
            echo "$copy"
            return
        fi
    done
}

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
    if ! is_held "$NAME"; then
        echo "remote.sh: nobody holds $NAME; take a copy with app_test_use ${NAME%-copy*} and app_test_lock" >&2
        exit 1
    fi
    if [[ -n "${WINDOWS_VM_COPY_HOLDER:-}" && "$note" == "pid $WINDOWS_VM_COPY_HOLDER,"* ]]; then
        return 0
    fi
    owner=$(run_owner)
    # app_test_lock's own length counts, so a longer session needs only that one setting.
    if [[ -z "${WINDOWS_VM_COPY_MINUTES:-}" && "$note" =~ \ for\ ([0-9]+)\ min, ]] && (( BASH_REMATCH[1] > COPY_MINUTES )); then
        COPY_MINUTES="${BASH_REMATCH[1]}"
    fi
    if [[ "$note" != *"repo app-test (owner $owner)"* ]]; then
        echo "remote.sh: $NAME is in use by another run ($note); this run is '$owner' (APP_TEST_OWNER)" >&2
        exit 1
    fi
}

# Create the copy and start it. Without room on the server it first ends a copy that only waits for a next
# build, then waits; with WINDOWS_VM_COPY_NO_WAIT set (vm_copies.py) it exits 75 at once instead.
cmd_copy_start() {
    local token status started=$SECONDS
    require_copy_lock
    token="$(date +%s)-$$"
    while :; do
        status=0
        copy_server create "$NAME" "$token" $(( (COPY_MINUTES + COPY_GRACE_MINUTES) * 60 )) \
            "$SERVER_RESERVE_MB" "$SERVER_MIN_DISK_GB" || status=$?
        (( status == 75 )) && [[ -z "${WINDOWS_VM_COPY_NO_WAIT:-}" ]] || break
        if drop_idle_copy; then
            continue
        fi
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

# Delete one copy that is only kept for a next build; fails when there is none.
drop_idle_copy() { python3 "$VM_DIR/../vm_copies.py" drop-idle; }

cmd_copy_end() {
    require_copy_lock
    close_tunnel
    copy_server delete "$NAME"
}

# What to do with win11 or win10 itself when this run holds no copy of it. They are templates, which never
# run; with a copy held, the name means that copy.
explain_template() {
    local command="$1" system="$2"
    case "$command" in
        status) cmd_copies_status "$system" ;;
        running) exit 1 ;;
        down|session-end) echo "remote.sh: this run holds no copy of $system, so there is nothing to stop" ;;
        *)
            echo "remote.sh: $system is a template that never runs. Builds make their own temporary copy: just run the build." >&2
            echo "remote.sh: to test, take a copy first (vm/app-test/app-test.sh: app_test_use $system, then app_test_lock)" >&2
            exit 1
            ;;
    esac
}

# Print each template's age and the state of its copies, for one system or both.
cmd_copies_status() {
    local system template days name state
    for system in ${1:-win11 win10}; do
        template=$(copy_server template "$system")
        if [[ -z "$template" ]]; then
            echo "$system: no template, so no copies can be made"
        else
            days=$(( ($(date +%s) - ${template#* }) / 86400 ))
            echo "$system: template VM ${template% *}, $days days old"
            if (( days > TEMPLATE_WARN_DAYS )); then
                echo "  over $TEMPLATE_WARN_DAYS days old; vm/remote.sh template-update $system brings it up to date"
            fi
        fi
        for name in $(copy_names "$system"); do
            state=free
            if is_held "$name"; then
                state="in use ($(cat "$(lock_file "$name")"))"
            elif [[ -e "$TUNNEL_DIR/keep-$name.json" ]]; then
                state="free, kept running for a next build"
            fi
            echo "  $name: $state"
        done
    done
}

# Open an update: a full, separate copy of the template that runs until template-finish or
# template-discard. Copies can still be made from the current template meanwhile.
cmd_template_update() {
    local system="$1"
    echo "remote.sh: copying the $system template"
    copy_server update-start "$system" "$SERVER_RESERVE_MB" "$UPDATE_DISK_GB"
    use_vm "$system-update"
    server "qm start $VMID"
    open_tunnel
    echo "remote.sh: $NAME is starting. Change it with app_test_use $NAME (then app_test_wait 10) or over RDP on 127.0.0.1:${FORWARDS[1]%%:*}"
    echo "remote.sh: then run template-finish $system, or template-discard $system. It has no time limit."
}

# Make the update the new template. Safe to run again after a failure: each step that is done is skipped.
cmd_template_finish() {
    local system="$1" copy fd started=$SECONDS
    use_vm "$system-update"
    if ! copy_server update-is-ready "$system"; then
        [[ "$(vm_state)" == running ]] || { echo "remote.sh: $NAME is not running; start it with vm/remote.sh up $NAME" >&2; exit 1; }
        open_tunnel
        set_up_template "$system"
        copy_server update-ready "$system"
    fi

    # Backed up before the swap, because a backup would lock the template and stop new copies.
    echo "remote.sh: backing up the new template"
    server "vzdump $VMID --storage $TEMPLATE_BACKUP_STORAGE --mode stop --notes-template '$system template'" >"$TUNNEL_DIR/template-backup.log" 2>&1 \
        || { tail -5 "$TUNNEL_DIR/template-backup.log" >&2; echo "remote.sh: the backup failed; the old template stays" >&2; exit 1; }

    # Holding every copy's lock keeps new copies from starting, and proves that none is in use.
    for copy in $(copy_names "$system"); do
        exec {fd}>>"$(lock_file "$copy")"
        if ! flock -n "$fd"; then
            echo "remote.sh: waiting for $copy ($(cat "$(lock_file "$copy")"))"
            flock "$fd"
        fi
        echo "pid $$, repo template-finish" >"$(lock_file "$copy")"
        rm -f "$TUNNEL_DIR/keep-$copy.json"
        copy_server delete "$copy"
    done
    echo "remote.sh: replacing the $system template"
    copy_server update-swap "$system"
    echo "remote.sh: the new $system template is ready after $(( SECONDS - started )) s"
}

cmd_template_discard() {
    use_vm "$1-update"
    close_tunnel
    copy_server update-delete "$1"
    echo "remote.sh: the update of $1 is discarded; its template is unchanged"
}

# Run guest-address.ps1 -Install in the update VM and wait until it has shut itself down.
set_up_template() {
    local options user port="${FORWARDS[0]%%:*}" status=0 deadline=$(( SECONDS + 600 ))
    user=$(grep -oP '^USERNAME=\K.*' "$HOME/.secrets/windows-build-tools/test-vms/vm.env")
    # Every copy has its template's host key, saved under the port the template's VM once had.
    options=(-o BatchMode=yes -o ConnectTimeout=5 -o LogLevel=ERROR -o IdentitiesOnly=yes -i "$HOME/.ssh/id_ed25519"
             -o "UserKnownHostsFile=$HOME/.ssh/known_hosts_$1" -o "HostKeyAlias=$(host_key_alias "$1")"
             -o ServerAliveInterval=5 -o ServerAliveCountMax=2)
    until ssh "${options[@]}" -p "$port" "$user@127.0.0.1" 'exit 0' 2>/dev/null; do
        (( SECONDS < deadline )) || { echo "remote.sh: $NAME did not answer within 10 minutes" >&2; exit 1; }
        sleep 3
    done
    scp -q "${options[@]}" -P "$port" "$VM_DIR/oem/guest-address.ps1" "$user@127.0.0.1:C:/OEM/guest-address.ps1"
    ssh "${options[@]}" -p "$port" "$user@127.0.0.1" \
        'powershell -NoProfile -ExecutionPolicy Bypass -File C:\OEM\guest-address.ps1 -Install' || status=$?
    # Removing the address can drop this connection (ssh then exits 255). The script's last step is the
    # shutdown, so the shutdown below is what proves it finished.
    if (( status != 0 && status != 255 )); then
        echo "remote.sh: setting up $NAME failed" >&2
        exit 1
    fi
    until [[ "$(vm_state)" == stopped ]]; do
        (( SECONDS < deadline )) || { echo "remote.sh: $NAME did not shut down" >&2; exit 1; }
        sleep 3
    done
    close_tunnel
}

host_key_alias() { [[ "$1" == win10 ]] && echo '[127.0.0.1]:2230' || echo '[127.0.0.1]:2229'; }
