#!/usr/bin/env bash
# Capture an app in several display languages in ONE throwaway session on win11, switching the
# language inside the session instead of on the base disk. Run from the app's repo root:
#
#   vm/app-test/capture-locales.sh --setup capture/setup.sh --capture capture/shoot.sh \
#       --date 2026-12-10 --out .artifacts/captures en-US de-DE es-ES fr-FR zh-CN pt-BR ja-JP
#
# The old loop gave every language its own session: switch the base disk (boot, switch, shut down),
# start a fresh session, then repeat the app's whole setup, about 11 minutes a language, most of it
# repeated setup. A guest restart keeps a throwaway session (a Proxmox snapshot), so here the
# session starts once, the app's setup runs once, and each language
# costs a switch, a restart and the captures. The base disk never leaves en-US, so nothing has to
# switch it back afterwards.
#
# Hooks are bash files sourced in this shell after app_test_use win11, so every app_test_* function
# is available to them:
#   --setup    once, on the prepared 200% desktop: install the package and anything else the app needs.
#   --teardown at the end, even after a failure, in its own bash, before the session ends: stop
#              whatever the setup hook started on this machine (servers, tunnels). Optional.
#   --capture  once per language, in a fresh bash with set -Eeuo pipefail (so any failing command fails
#              that language), after the switch and restart, with LOCALE set and the
#              desktop prepared again: start the app in that language, put its sample data in place,
#              run its capture script and copy the files to "$CAPTURE_OUT/$LOCALE". A failing language
#              is reported and the loop goes on; rerun just those languages afterwards.
#
# Session: this starts the throwaway session with a 3840 x 2160 display and a sound card
# (CAPTURE_SESSION_VGA and CAPTURE_SESSION_ARGS override them) and always ends it, rolling everything
# back, even after a failure. --in-session uses a session the caller started and leaves it running.
#
# Needs the build lock (app_test_lock): the session and the language switches change win11. When win11
# is busy, run app_test_use win11-copy and app_test_lock, then pass --vm win11-copy: everything happens
# in that temporary copy, which is deleted at the end. Hooks and anything they call must then use
# "$APP_TEST_VM", not the name win11; a hook that names it is refused, since it would change win11 itself.
set -Eeuo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VM_DIR="$(cd "$HERE/.." && pwd)"
DEFAULT_SESSION_ARGS="-device '{\"driver\":\"virtio-vga\",\"xres\":3840,\"yres\":2160}' -audiodev none,id=snd0 -device ich9-intel-hda,id=hda0 -device hda-output,audiodev=snd0,bus=hda0.0"

SETUP_HOOK=
CAPTURE_HOOK=
TEARDOWN_HOOK=
CAPTURE_DATE=
CAPTURE_TIME=10:30
CAPTURE_OUT="${PWD}/.artifacts/captures"
IN_SESSION=0
CAPTURE_VM=win11
LOCALES=()
FAILED=()
OWN_SESSION=0

log() { echo "capture: [$(TZ=America/Toronto date '+%-I:%M %p')] $*"; }

usage() {
    echo "usage: capture-locales.sh --setup <hook> --capture <hook> [--teardown <hook>] --date YYYY-MM-DD [--time HH:MM] [--out <dir>] [--in-session] [--vm win11|win11-copy] <locale>..." >&2
    exit 2
}

parse_args() {
    while (( $# )); do
        case "$1" in
            --setup) SETUP_HOOK="$(realpath "$2")"; shift 2 ;;
            --capture) CAPTURE_HOOK="$(realpath "$2")"; shift 2 ;;
            --teardown) TEARDOWN_HOOK="$(realpath "$2")"; shift 2 ;;
            --date) CAPTURE_DATE="$2"; shift 2 ;;
            --time) CAPTURE_TIME="$2"; shift 2 ;;
            --out) CAPTURE_OUT="$(realpath -m "$2")"; shift 2 ;;
            --in-session) IN_SESSION=1; shift ;;
            --vm) CAPTURE_VM="$2"; shift 2 ;;
            -*) usage ;;
            *) LOCALES+=("$1"); shift ;;
        esac
    done
    [[ -f "$SETUP_HOOK" && -f "$CAPTURE_HOOK" && "$CAPTURE_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ && "$CAPTURE_TIME" =~ ^[0-2][0-9]:[0-5][0-9]$ ]] || usage
    (( ${#LOCALES[@]} )) || usage
}

# With a copy, stop before anything starts when a hook names win11 outside a comment: it would then
# change the real win11, which another project may be using.
refuse_hooks_naming_win11() {
    local hook
    [[ "$CAPTURE_VM" != win11 ]] || return 0
    for hook in "$SETUP_HOOK" "$CAPTURE_HOOK" ${TEARDOWN_HOOK:+"$TEARDOWN_HOOK"}; do
        if grep -vE '^[[:space:]]*#' "$hook" | grep -E '(^|[^[:alnum:]_-])win11([^[:alnum:]_-]|$)' >/dev/null; then
            echo "capture-locales.sh: $hook names win11 itself; make it use \"\$APP_TEST_VM\" to capture on $CAPTURE_VM" >&2
            exit 1
        fi
    done
}

# Start the throwaway session, unless the caller started one. Returns with SSH answering.
start_session() {
    if (( IN_SESSION )); then
        log "using the session the caller started"
    else
        WINDOWS_VM_SESSION_VGA="${CAPTURE_SESSION_VGA:-none}" \
            WINDOWS_VM_SESSION_ARGS="${CAPTURE_SESSION_ARGS:-$DEFAULT_SESSION_ARGS}" \
            "$VM_DIR/remote.sh" session-start "$CAPTURE_VM"
        OWN_SESSION=1
    fi
    app_test_wait 20
}

# Run the teardown hook, if any, then roll the session back if this run started it; runs on every
# exit, so whatever the hooks started on this machine stops even after a failure.
end_session() {
    if [[ -n "$TEARDOWN_HOOK" ]]; then
        log "running the teardown hook"
        bash -c 'source "$1"' teardown "$TEARDOWN_HOOK" || log "the teardown hook failed"
    fi
    if (( OWN_SESSION )); then
        log "ending the session"
        "$VM_DIR/remote.sh" session-end "$CAPTURE_VM" || true
    fi
}

# Wait, up to $1 minutes, until the desktop is ready (desktop-ready.ps1); prints its display language.
wait_desktop() {
    local deadline=$(( $(date +%s) + $1 * 60 )) state
    while :; do
        state="$(app_test_ui 'C:\apptest\desktop-ready.ps1' 2>/dev/null | tr -d '\r' | grep -E '^(ready|waiting)' | tail -1 || true)"
        if [[ "$state" == ready* ]]; then
            echo "${state#ready }"
            return 0
        fi
        if (( $(date +%s) >= deadline )); then
            echo "capture-locales.sh: the desktop was not ready within $1 minutes" >&2
            return 1
        fi
        sleep 5
    done
}

# True when a display language Windows reports ($1) is the locale asked for ($2). Windows reports
# zh-CN as zh-CN or zh-Hans-CN and ja-JP as ja or ja-JP.
language_matches() {
    local lang="${2%%-*}"
    [[ "$1" == "$2" || "$1" == "$lang" || "$1" == "$lang-Hans-${2##*-}" ]]
}

# Copy the shared guest scripts in and pin the clock (D-125). C:\apptest is cleaned first: the session
# starts from the base disk, so anything there was left by an earlier run.
prepare_guest() {
    local name
    app_test_clean | tail -1
    for name in run-interactive.ps1 ui-lib.ps1 screenshot-desktop.ps1 install-package.ps1 remove-packages.ps1 desktop-ready.ps1; do
        app_test_put "$HERE/$name"
    done
    _app_test_copy "$HERE/pin-clock.ps1" 'C:/OEM/pin-clock.ps1'
    app_test_ps 'C:\OEM\pin-clock.ps1' -At "${CAPTURE_DATE}T${CAPTURE_TIME}:00" | tr -d '\r'
}

# Prepare the 200% screenshot desktop and check that it took: a restart can come back at another size.
prepare_desktop() {
    local out
    out="$(app_test_run '& C:\apptest\screenshot-desktop.ps1 -Mode Prepare -Scale 200' | tr -d '\r')"
    if ! grep -q '3840x2160 at 200%' <<<"$out"; then
        echo "$out" | tail -3 >&2
        echo "capture-locales.sh: the desktop is not 3840 x 2160 at 200%" >&2
        return 1
    fi
}

# Switch the display language to $1 and restart into it. app_test_language's first run after a boot
# sometimes lists two languages, so it is repeated until its Languages line names only this one, and
# the restarted desktop must report it. Returns 1 when the language does not take.
switch_language() {
    local locale="$1" attempt line shown
    for attempt in 1 2 3; do
        line="$(app_test_language "$locale" 2>&1 | tr -d '\r' | grep '^Languages' || true)"
        if [[ "$(sed -E 's/\[[^]]*\]//g' <<<"${line#*:}" | wc -w)" -eq 1 ]]; then
            break
        fi
        log "$locale: language switch attempt $attempt listed: ${line#*:}"
        sleep 5
    done
    app_test_restart 10 || return 1
    shown="$(wait_desktop 10)"
    if ! language_matches "$shown" "$locale"; then
        echo "capture-locales.sh: asked for $locale, the desktop shows $shown" >&2
        return 1
    fi
    log "$locale: desktop ready in $shown"
}

# Run the capture hook for one language ($1) in a fresh bash with errexit on. capture_one runs inside
# `if ! capture_one`, where bash ignores set -e for everything it calls, subshells included, so a hook
# sourced here would carry on past a failing command; a new process has its own errexit. It gets the
# app-test helpers, this driver's log, wait_desktop and prepare_desktop, and LOCALE plus the exported
# CAPTURE_* settings and WINDOWS_BUILD_TOOLS; anything else a hook needs must be in the environment.
run_capture_hook() {
    export -f log wait_desktop prepare_desktop
    LOCALE="$1" APP_TEST_OWNER="$APP_TEST_OWNER" bash -Eeuo pipefail -c '
        source "$1"
        app_test_use "$3"
        source "$2"
    ' capture-hook "$HERE/app-test.sh" "$CAPTURE_HOOK" "$CAPTURE_VM"
}

# One language: switch, prepare, run the app's capture hook, and keep a full-screen look for review.
capture_one() {
    local locale="$1" started=$SECONDS
    mkdir -p "$CAPTURE_OUT/$locale"
    switch_language "$locale" || return 1
    app_test_ps 'C:\OEM\pin-clock.ps1' -At "${CAPTURE_DATE}T${CAPTURE_TIME}:00" | tr -d '\r' >/dev/null
    prepare_desktop || return 1
    if ! run_capture_hook "$locale"; then
        # Keep the screen as the failure left it, for review; the session rollback loses it otherwise.
        app_test_screendump "$CAPTURE_OUT/$locale/screen-failed.png" || true
        return 1
    fi
    app_test_screendump "$CAPTURE_OUT/$locale/screen-after.png" || true
    log "$locale: done in $(( (SECONDS - started) / 60 )) min $(( (SECONDS - started) % 60 )) s"
}

main() {
    local locale started=$SECONDS

    parse_args "$@"
    # shellcheck source=/dev/null
    source "$HERE/app-test.sh"
    app_test_use "$CAPTURE_VM"
    if [[ -z "$(_app_test_lock_holder)" ]]; then
        echo "capture-locales.sh: take app_test_lock first; this changes $CAPTURE_VM" >&2
        exit 1
    fi
    # "win11-copy" became the copy this run holds.
    CAPTURE_VM="$APP_TEST_VM"
    refuse_hooks_naming_win11
    mkdir -p "$CAPTURE_OUT"
    # Hooks that call other windows-build-tools-based scripts (an app's own VM helpers) find this
    # checkout through WINDOWS_BUILD_TOOLS.
    WINDOWS_BUILD_TOOLS="${WINDOWS_BUILD_TOOLS:-$(cd "$VM_DIR/.." && pwd)}"
    export CAPTURE_DATE CAPTURE_TIME CAPTURE_OUT WINDOWS_BUILD_TOOLS

    trap end_session EXIT
    # Name the failing command and where it is, including inside the hooks (set -E carries this into
    # functions and sourced files); without it a hook failure ended the run silently.
    trap 'log "failed at ${BASH_SOURCE[0]##*/} line $LINENO (exit $?): $BASH_COMMAND" >&2' ERR
    start_session
    prepare_guest
    log "desktop ready in $(wait_desktop 10)"
    prepare_desktop
    log "running the setup hook"
    # shellcheck source=/dev/null
    source "$SETUP_HOOK"

    for locale in "${LOCALES[@]}"; do
        log "$locale: starting"
        if ! capture_one "$locale"; then
            log "$locale: FAILED; the loop goes on"
            FAILED+=("$locale")
        fi
    done

    log "finished ${#LOCALES[@]} languages in $(( (SECONDS - started) / 60 )) min"
    if (( ${#FAILED[@]} )); then
        log "failed: ${FAILED[*]} (rerun just these)"
        exit 1
    fi
}

main "$@"
