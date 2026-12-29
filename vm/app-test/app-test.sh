#!/usr/bin/env bash
# Host helpers for exercising an installed app in a test VM (win10 or win11) and
# capturing it, without touching the Windows host's own desktop. Source this file, then:
#   app_test_use win11        # or win10: the temporary copy of that system this run holds. In later shells
#                             # this finds it again and sets APP_TEST_VM to its name
#   app_test_lock             # take a copy (waits when all are in use), then create and start it with
#                             # vm/remote.sh session-start win11. session-end or app_test_unlock deletes it
#   app_test_put local.ps1    # copy into C:\apptest\ in the guest (claims C:\apptest for this repo)
#   app_test_put_runtime               # Windows App Runtime MSIX files from the NuGet cache, if the guest lacks them
#   app_test_run "& C:\\apptest\\install-package.ps1 -Msix C:\\apptest\\App.msix"   # one line in the desktop session
#   app_test_ps C:\\apptest\\script.ps1 -Arg value   # over SSH (no desktop, no package installs on Windows 11)
#   app_test_ui C:\\apptest\\drive.ps1     # run in the signed-in desktop session (no arguments)
#   app_test_get out/name.png ./shots/     # copy back from C:\apptest\
#   app_test_screendump ./shots/full.png   # whole guest screen through the QEMU monitor
#   app_test_effects                       # win11 only: rounded corners, shadows and Mica
#   app_test_clock                         # Toronto time zone and a clock resync at every boot
#   app_test_language de-DE                # win11 only: display, input, home location and format; en-US restores
#   app_test_clean                         # undo the session and remove C:\apptest, whoever left it
# Scripts that drive UI dot-source C:\apptest\ui-lib.ps1 and save shots in C:\apptest\out.
#
# C:\apptest belongs to one run at a time, named by APP_TEST_OWNER (default: the calling repository's
# folder name). The first app_test_put records the owner in C:\apptest\owner.txt; later puts from
# another owner refuse and say whose it is, so one run never undoes another's install. app_test_clean
# ends the session and releases the folder.

app_test_use() {
    local vm="$1" copy host_key
    # Who this run is, for the C:\apptest owner record; letters, digits, dot, dash and underscore only.
    APP_TEST_OWNER="${APP_TEST_OWNER:-$(basename "$(git rev-parse --show-toplevel 2>/dev/null || pwd)")}"
    APP_TEST_OWNER="${APP_TEST_OWNER//[^A-Za-z0-9._-]/_}"
    # win11 and win10 are templates that never run: the name means this run's own copy, once it has one.
    if [[ "$vm" == win11 || "$vm" == win10 ]]; then
        for copy in win11-copy1 win11-copy2 win11-copy3 win10-copy1 win10-copy2; do
            if [[ "$copy" == "$vm"-copy* && -n "$(_app_test_copy_holder "$copy")" ]]; then
                vm=$copy
                break
            fi
        done
    fi
    case "$vm" in
        # Nothing held yet: app_test_lock picks the copy and calls this again with its name.
        win11|win10) APP_TEST_PORT= ;;
        win11-copy1) APP_TEST_PORT=2241 ;;
        win11-copy2) APP_TEST_PORT=2242 ;;
        win11-copy3) APP_TEST_PORT=2243 ;;
        win10-copy1) APP_TEST_PORT=2244 ;;
        win10-copy2) APP_TEST_PORT=2245 ;;
        # An open template update (vm/remote.sh template-update).
        win11-update) APP_TEST_PORT=2246 ;;
        win10-update) APP_TEST_PORT=2247 ;;
        *) echo "app_test_use: win11 or win10 (or win11-update, win10-update)" >&2; return 1 ;;
    esac
    APP_TEST_VM=$vm
    APP_TEST_KNOWN=$HOME/.ssh/known_hosts_${vm%%-*}
    # A copy has its template's host key, saved under the port the template's VM once had.
    host_key='[127.0.0.1]:2229'
    [[ "$vm" != win10* ]] || host_key='[127.0.0.1]:2230'
    APP_TEST_OPTS=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o "UserKnownHostsFile=$APP_TEST_KNOWN"
                   -o "HostKeyAlias=$host_key" -o IdentitiesOnly=yes -o LogLevel=ERROR -i "$HOME/.ssh/id_ed25519")
    APP_TEST_USER=$(grep -oP '^USERNAME=\K.*' "$HOME/.secrets/windows-build-tools/test-vms/vm.env")
}

# Say what is missing, rather than let ssh fail on an empty port.
_app_test_has_vm() {
    [[ -n "${APP_TEST_PORT:-}" ]] && return 0
    echo "app-test: this run holds no copy of ${APP_TEST_VM:-win11}; run app_test_lock, then vm/remote.sh session-start ${APP_TEST_VM:-win11}" >&2
    return 1
}
app_test_ssh() { _app_test_has_vm && ssh "${APP_TEST_OPTS[@]}" -p "$APP_TEST_PORT" "$APP_TEST_USER@127.0.0.1" "$@"; }
app_test_put() { _app_test_claim && _app_test_copy "$1" "C:/apptest/${2:-$(basename "$1")}"; }
# Copy a file to any guest path (forward slashes), without the C:\apptest ownership check.
_app_test_copy() { _app_test_has_vm && scp -q "${APP_TEST_OPTS[@]}" -P "$APP_TEST_PORT" "$1" "$APP_TEST_USER@127.0.0.1:$2"; }
app_test_get() { _app_test_has_vm && scp -q "${APP_TEST_OPTS[@]}" -P "$APP_TEST_PORT" "$APP_TEST_USER@127.0.0.1:C:/apptest/$1" "$2"; }
# Each argument is passed in double quotes, so paths may contain spaces (not double quotes).
# With no arguments nothing is appended: printf with an empty list still prints its format once, which
# passed one empty argument and overrode the script's first parameter's default.
app_test_ps()  {
    local script="$1" args=""
    shift
    if (( $# )); then
        args="$(printf ' "%s"' "$@")"
    fi
    app_test_ssh "powershell -NoProfile -ExecutionPolicy Bypass -File \"$script\"$args"
}
# The UI script takes no arguments (quoting through SSH, cmd and a scheduled task is fragile):
# write any inputs into the script or a file beside it.
app_test_ui()  { app_test_ps 'C:\apptest\run-interactive.ps1' -Script "$1"; }

# Run one PowerShell line in the desktop session, by writing it into a throwaway script. Needed for
# installs and removals: Windows 11 refuses Add-AppxPackage over SSH ("Access is denied").
app_test_run() { _app_test_claim && _app_test_run_line "$1"; }

# app_test_run without the ownership check, for app_test_clean.
_app_test_run_line() {
    local tmp status
    tmp=$(mktemp --suffix=.ps1)
    printf '%s\n' "$1" > "$tmp"
    _app_test_copy "$tmp" C:/apptest/run-line.ps1 && app_test_ui 'C:\apptest\run-line.ps1'
    status=$?
    rm -f "$tmp"
    return "$status"
}

# Make sure C:\apptest belongs to this run (APP_TEST_OWNER), claiming it when it does not exist.
# Refuses, naming the owner, when another run's files are there: its install record would otherwise
# be undone by this run's cleanup (one run's remove-packages once removed another's app and
# untrusted its certificate). A folder without an owner record predates this check; its install
# record is printed so the caller can tell whose it is. app_test_clean releases either kind.
_app_test_claim() {
    local state
    state=$(app_test_ssh 'if exist C:\apptest\owner.txt (type C:\apptest\owner.txt) else if exist C:\apptest\ (echo ?unowned) else (echo ?absent)') || return 1
    state="${state//$'\r'/}"
    state="${state%"${state##*[![:space:]]}"}"
    case "$state" in
        '?absent')
            app_test_ssh "mkdir C:\\apptest && echo $APP_TEST_OWNER, claimed $(_app_test_now)>C:\\apptest\\owner.txt"
            ;;
        '?unowned')
            echo "app-test: C:\apptest in $APP_TEST_VM was left by an earlier run and has no owner record. Its install record:" >&2
            app_test_ssh 'type C:\apptest\installed.txt 2>nul || echo (none)' >&2
            echo "app-test: if that run is over, app_test_clean removes its packages and certificate and frees the folder" >&2
            return 1
            ;;
        "$APP_TEST_OWNER, "*)
            return 0
            ;;
        *)
            echo "app-test: C:\apptest in $APP_TEST_VM belongs to another run: $state (this run is $APP_TEST_OWNER)" >&2
            echo "app-test: wait until it is done; if it is over and left the folder behind, app_test_clean removes its packages and certificate and frees it" >&2
            return 1
            ;;
    esac
}

# The current time in Toronto as "2026-11-17 3:05 p.m. EST", for owner and lock notes.
_app_test_now() {
    TZ=America/Toronto date '+%Y-%m-%d %-I:%M %p %Z' | sed 's/ AM / a.m. /; s/ PM / p.m. /'
}

# End a test session in the guest, whichever run left it: restore the screenshot desktop if it was
# prepared, remove the recorded packages and untrust the certificate (remove-packages.ps1), then
# delete C:\apptest and with it the owner record. Fresh copies of the scripts it needs are copied in
# first, since the folder may hold another run's older versions. Keeps the folder, and returns 1, when
# either step leaves its record behind, so nothing recorded is forgotten.
app_test_clean() {
    local here owner script left
    here="$(dirname "${BASH_SOURCE[0]}")"
    if ! app_test_ssh 'if exist C:\apptest\ (exit 0) else (exit 1)'; then
        echo "app-test: nothing to clean in $APP_TEST_VM"
        return 0
    fi
    owner=$(app_test_ssh 'type C:\apptest\owner.txt 2>nul' | tr -d '\r')
    echo "app-test: cleaning C:\apptest in $APP_TEST_VM (${owner:-no owner record})"
    for script in run-interactive.ps1 remove-packages.ps1 screenshot-desktop.ps1; do
        _app_test_copy "$here/$script" "C:/apptest/$script" || return 1
    done
    _app_test_run_line '& C:\apptest\screenshot-desktop.ps1 -Mode Restore' || return 1
    _app_test_run_line '& C:\apptest\remove-packages.ps1' || return 1

    # Each script deletes its own record only when it finishes; the desktop session reports failures
    # as output, not as an exit code. Either record still there means a step failed.
    left=$(app_test_ssh 'if exist C:\apptest\desktop\state.json echo desktop\state.json& if exist C:\apptest\installed.txt echo installed.txt') || return 1
    left="${left//$'\r'/}"
    if [[ -n "${left//[[:space:]]/}" ]]; then
        echo "app_test_clean: kept C:\apptest, since a step failed and left its record behind: $(tr '\n' ' ' <<<"$left")" >&2
        return 1
    fi
    app_test_ssh 'rmdir /s /q C:\apptest' && echo "app-test: removed C:\apptest"
}

# Force Windows 11's window effects (rounded corners, shadows, Mica) on in win11 and turn
# transparency effects on, then restart the guest once if anything changed. Without a GPU, Windows
# draws square corners and no Mica, so screenshots would not match a real PC. ForceEffectMode is an
# undocumented DWM value from third-party sources (Winaero, The Windows Club), not Microsoft
# documentation; delete it to undo.
app_test_effects() {
    local values
    if [[ "$APP_TEST_VM" != win11* ]]; then
        echo "app_test_effects: win11 only (app_test_use win11); Windows 10 has no rounded corners or Mica" >&2
        return 1
    fi
    values=$(app_test_ssh 'reg query HKLM\SOFTWARE\Microsoft\Windows\Dwm /v ForceEffectMode 2>nul & reg query HKCU\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize /v EnableTransparency 2>nul') || return 1
    if grep -q 'ForceEffectMode.*0x2$' <<<"${values//$'\r'/}" && grep -q 'EnableTransparency.*0x1$' <<<"${values//$'\r'/}"; then
        echo "app-test: window effects and transparency are already on"
        return 0
    fi
    app_test_ssh 'reg add HKLM\SOFTWARE\Microsoft\Windows\Dwm /v ForceEffectMode /t REG_DWORD /d 2 /f >nul && reg add HKCU\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize /v EnableTransparency /t REG_DWORD /d 1 /f >nul' || return 1
    echo "app-test: window effects set; restarting to apply them"
    app_test_restart 10 && echo "app-test: window effects are on"
}

# Set the guest's clock up: the Eastern time zone that matches the container's TZ, a "Clock resync"
# task at every boot, and a resync now (vm/oem/guest-clock.ps1). Fresh installs run it from
# oem/install.bat; this applies it to a guest installed before that. Safe to re-run; no restart.
app_test_clock() {
    local script
    script="$(dirname "${BASH_SOURCE[0]}")/../oem/guest-clock.ps1"
    _app_test_copy "$script" 'C:/OEM/guest-clock.ps1' || return 1
    app_test_ps 'C:\OEM\guest-clock.ps1'
}

# Switch the guest user's display language, input language (one keyboard), home location and
# regional format as a set (vm/app-test/guest-language.ps1, which documents each), or back with en-US;
# with no argument, print the current settings. The pack must be installed. Windows applies the
# display language at the next sign-in, so restart the guest afterwards (app_test_restart). In a
# copy the switch lasts until session-end (vm/app-test/capture-locales.sh switches there); templates stay in
# en-US.
app_test_language() {
    local script
    script="$(dirname "${BASH_SOURCE[0]}")/guest-language.ps1"
    if [[ "$APP_TEST_VM" != win11* ]]; then
        echo "app_test_language: win11 only (app_test_use win11); only it has the language packs" >&2
        return 1
    fi
    _app_test_copy "$script" 'C:/OEM/guest-language.ps1' || return 1
    if [[ -z "${1:-}" ]]; then
        app_test_ps 'C:\OEM\guest-language.ps1' -Show
        return
    fi
    app_test_ps 'C:\OEM\guest-language.ps1' -Language "$1"
}

# Restart the guest and wait, up to $1 minutes after it goes down, until it is back with a new boot
# time. Watching the boot time, not SSH dropping, matters: a guest can reboot in about 20 seconds,
# between two SSH checks, and a reboot that was never seen looked like one that never happened.
app_test_restart() {
    local before after deadline
    before=$(_app_test_boot_time) || return 1
    app_test_ssh 'shutdown /r /t 5 /c "app-test restart"' || return 1
    deadline=$(( $(date +%s) + 300 + $1 * 60 ))
    while :; do
        sleep 10
        # Fails while the guest is down; under a caller's set -e that must not end the wait.
        after=$(_app_test_boot_time 2>/dev/null) || after=
        if [[ -n "$after" && "$after" != "$before" ]]; then
            return 0
        fi
        if (( $(date +%s) >= deadline )); then
            echo "app-test: $APP_TEST_VM did not restart within $(( 5 + $1 )) minutes" >&2
            return 1
        fi
    done
}

# Print when the guest last booted, as .NET ticks; fails when the guest does not answer.
_app_test_boot_time() {
    local ticks
    ticks=$(app_test_ssh 'powershell -NoProfile -Command (Get-CimInstance Win32_OperatingSystem).LastBootUpTime.Ticks') || return 1
    ticks="${ticks//[^0-9]/}"
    [[ -n "$ticks" ]] && echo "$ticks"
}

# Wait until the guest answers over SSH, up to $1 minutes.
app_test_wait() {
    _app_test_has_vm || return 1
    local deadline=$(( $(date +%s) + $1 * 60 ))
    until app_test_ssh 'exit 0' 2>/dev/null; do
        if (( $(date +%s) >= deadline )); then
            echo "app-test: $APP_TEST_VM did not answer over SSH within $1 minutes" >&2
            return 1
        fi
        sleep 10
    done
}

# Copy the Windows App Runtime packages (framework, main, singleton, DDLM) from the NuGet cache into
# C:\apptest\deps, where install-package.ps1 installs them first. A clean guest has no runtime, and
# apps then fail with 0x80073CF3 "depends on a framework that could not be found".
#   $1: runtime package version (as in ~/.nuget/packages/microsoft.windowsappsdk.runtime/); defaults
#       to the newest there.
#   $2: x64 or arm64; defaults to the guest's own Windows architecture.
app_test_put_runtime() {
    local root="${NUGET_PACKAGES:-$HOME/.nuget/packages}/microsoft.windowsappsdk.runtime" version arch msix
    version="${1:-$(ls "$root" 2>/dev/null | sort -V | tail -1)}"
    arch="${2:-$(_app_test_guest_arch)}" || return 1
    [[ -n "$version" && -d "$root/$version/tools/MSIX/win10-$arch" ]] || { echo "app_test_put_runtime: no runtime MSIX under $root/$version/tools/MSIX/win10-$arch" >&2; return 1; }
    _app_test_claim || return 1
    app_test_ssh 'if not exist C:\apptest\deps mkdir C:\apptest\deps' || return 1
    for msix in "$root/$version/tools/MSIX/win10-$arch"/*.msix; do
        app_test_put "$msix" "deps/$(basename "$msix")" || return 1
    done
    echo "app-test: copied Windows App Runtime $version ($arch)"
}

# Print the guest's Windows architecture as a NuGet runtime folder suffix (x64 or arm64). Reads the
# machine-wide PROCESSOR_ARCHITECTURE from the registry, which names the real OS architecture even
# when the reading shell runs emulated (the per-process variable would not).
_app_test_guest_arch() {
    local value
    value=$(app_test_ssh 'reg query "HKLM\SYSTEM\CurrentControlSet\Control\Session Manager\Environment" /v PROCESSOR_ARCHITECTURE' |
            tr -d '\r' | awk '/PROCESSOR_ARCHITECTURE/ { print $3 }')
    case "$value" in
        AMD64) echo x64 ;;
        ARM64) echo arm64 ;;
        *) echo "app_test_put_runtime: unsupported guest architecture '$value'; pass x64 or arm64" >&2; return 1 ;;
    esac
}

# Take a temporary copy of the system app_test_use chose (win11 by default) and switch this shell to it.
# Waits while all copies are in use. The holder (vm_copies.py hold) runs in its own session and outlives the
# calling shell (agent shells exit after every command): it lasts until app_test_unlock, from any shell of
# this run, or until APP_TEST_LOCK_MINUTES (default 180) have passed, and the copy is then deleted. A
# request whose shell is stopped while it still waits is dropped.
app_test_lock() {
    # The shell's number is read here: in the background command below it would be that command's own.
    local tools log dir holder system said="" waiting shell=$BASHPID
    [[ -n "${APP_TEST_VM:-}" ]] || app_test_use win11 || return 1
    system="${APP_TEST_VM%%-*}"
    tools="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
    holder="$(_app_test_lock_holder)"
    if [[ -n "$holder" ]]; then
        echo "app-test: '$APP_TEST_OWNER' already holds $APP_TEST_VM (pid $holder)"
        echo "app-test: if another session in this folder took it, leave it alone: set APP_TEST_OWNER to a name of your own, then app_test_use $system and app_test_lock" >&2
        return 0
    fi
    # Each request gets its own log, so no request reads or empties another's. Old ones go after a day.
    dir="$(dirname "$(_app_test_lock_file "$system")")"
    mkdir -p "$dir"
    find "$dir" -maxdepth 1 -name 'win1*.holder.*.log' -mtime +1 -delete 2>/dev/null
    log="$(mktemp "$dir/$system.holder.XXXXXX.log")"
    setsid python3 "$tools/vm_copies.py" hold "$system" "${APP_TEST_LOCK_MINUTES:-180}" "$APP_TEST_OWNER" "$shell" >"$log" 2>&1 </dev/null &
    # setsid forks, so $! is not the holder; follow its log instead.
    until grep -q "^app-test: holding" "$log" 2>/dev/null; do
        if grep -q "Traceback\|Error" "$log" 2>/dev/null; then
            echo "app_test_lock: the lock holder failed:" >&2
            cat "$log" >&2
            return 1
        fi
        # Say why it waits, once for each reason.
        waiting="$(grep '^Waiting' "$log" 2>/dev/null | tail -1)" || true
        if [[ "$waiting" != "$said" ]]; then
            said="$waiting"
            echo "app-test: $waiting" >&2
        fi
        sleep 1
    done
    grep '^app-test: ' "$log"
    app_test_use "$(grep -oP '^app-test: holding \K\S+' "$log")"
    echo "app-test: create and start it with vm/remote.sh session-start $system"
}

# Give up the copy app_test_lock took, from this or any later shell of the run; its keeper deletes it.
app_test_unlock() {
    local pid
    [[ -n "${APP_TEST_VM:-}" ]] || app_test_use win11 || return 1
    pid="$(_app_test_lock_holder)"
    if [[ -z "$pid" ]]; then
        echo "app_test_unlock: '$APP_TEST_OWNER' holds no copy of ${APP_TEST_VM%%-*}"
        return 0
    fi
    kill "$pid" || return 1
    # Report release only once the holder has exited and the kernel has dropped its lock.
    for _ in $(seq 1 50); do
        kill -0 "$pid" 2>/dev/null || { echo "app-test: released $APP_TEST_VM (pid $pid); it is deleted within seconds"; return 0; }
        sleep 0.1
    done
    echo "app_test_unlock: pid $pid did not exit within 5 s" >&2
    return 1
}

# Print the pid holding this run's copy, or nothing. Only this run's own hold counts, so one project never
# frees another's copy.
_app_test_lock_holder() { _app_test_copy_holder "$APP_TEST_VM"; }

# Print the pid holding copy $1 for this run (APP_TEST_OWNER), or nothing.
_app_test_copy_holder() {
    local note
    note="$(cat "$(_app_test_lock_file "$1")" 2>/dev/null || true)"
    [[ "$note" =~ ^pid\ ([0-9]+),\ repo\ app-test\ \(owner\ ([^\)]*)\) && "${BASH_REMATCH[2]}" == "$APP_TEST_OWNER" ]] || return 0
    if tr '\0' ' ' < "/proc/${BASH_REMATCH[1]}/cmdline" 2>/dev/null | grep -q "vm_copies.py hold"; then
        echo "${BASH_REMATCH[1]}"
    fi
}

_app_test_lock_file() { echo "${XDG_CACHE_HOME:-$HOME/.cache}/windows-build-tools/vm-$1.lock"; }

# Whole-screen capture from QEMU (works even with no session script running).
app_test_screendump() {
    local out="$1" tmp
    tmp=$(mktemp -d)
    "$(dirname "${BASH_SOURCE[0]}")/../remote.sh" screendump "$APP_TEST_VM" "$tmp/s.ppm" || { rm -rf "$tmp"; return 1; }
    _app_test_ppm_to_png "$tmp/s.ppm" "$out"
    rm -rf "$tmp"
}

# Convert the monitor's PPM ($1) to a PNG ($2) with the Python standard library.
_app_test_ppm_to_png() {
    python3 -I - "$1" "$2" <<'PY'
import struct, sys, zlib
data = open(sys.argv[1], "rb").read()
magic, size, depth, pixels = data.split(b"\n", 3)
width, height = map(int, size.split())
rows = b"".join(b"\x00" + pixels[y * width * 3:(y + 1) * width * 3] for y in range(height))
def chunk(kind, body):
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
png += chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
open(sys.argv[2], "wb").write(png)
PY
}
