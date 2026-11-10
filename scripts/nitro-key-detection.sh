#!/bin/bash
# Launches the DAMX GUI when the Nitro/PredatorSense key is pressed.
#
# Runs as a root system service. The user's graphical session is resolved
# on every key press (not once at service start), so logging in later or
# logging out and back in never leaves the GUI with stale DISPLAY/XAUTHORITY
# values ("XOpenDisplay failed", upstream PR #294).

DAMX_LAUNCHER="${DAMX_LAUNCHER:-/usr/local/bin/DAMX}"
DAMX_GUI_PATH="/opt/damx/gui/DivAcerManagerMax"

find_target_user() {
    if [ -n "${DAMX_TARGET_USER:-}" ] && id -u "$DAMX_TARGET_USER" >/dev/null 2>&1; then
        echo "$DAMX_TARGET_USER"
        return 0
    fi

    if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ] && id -u "$SUDO_USER" >/dev/null 2>&1; then
        echo "$SUDO_USER"
        return 0
    fi

    if command -v loginctl >/dev/null 2>&1; then
        loginctl list-sessions --no-legend 2>/dev/null | awk '$3 != "root" && $3 != "gdm" { print $3; exit }'
        return 0
    fi

    awk -F: '$3 >= 1000 && $3 < 60000 && $1 != "nobody" { print $1; exit }' /etc/passwd
}

# find_graphical_session <user>
# Prints "<session id> <type> <leader pid>" of the user's active, local
# x11/wayland session; fails if there is none.
find_graphical_session() {
    local user=$1
    local id key value session_user
    local active type name remote leader

    while read -r id _ session_user _; do
        [ -n "$id" ] && [ "$session_user" = "$user" ] || continue
        active="" type="" name="" remote="" leader=""
        while IFS='=' read -r key value; do
            case "$key" in
                Active) active=$value ;;
                Type) type=$value ;;
                Name) name=$value ;;
                Remote) remote=$value ;;
                Leader) leader=$value ;;
            esac
        done < <(loginctl show-session "$id" -p Active -p Type -p Name -p Remote -p State -p Leader 2>/dev/null)

        if [ "$active" = "yes" ] && [ "$remote" != "yes" ] && [ "$name" = "$user" ] &&
           { [ "$type" = "x11" ] || [ "$type" = "wayland" ]; }; then
            echo "$id $type ${leader:-0}"
            return 0
        fi
    done < <(loginctl list-sessions --no-legend 2>/dev/null)

    return 1
}

# Reads KEY=value lines on stdin and sets S_<KEY> for the session variables we
# need, without eval. Values already set are kept (first source wins).
# systemctl prints values needing quoting as $'...'; plain ones are unquoted,
# backslash-escaped ones are skipped.
parse_session_env() {
    local line key value inner
    while IFS= read -r line; do
        key=${line%%=*}
        value=${line#*=}
        [ "$key" != "$line" ] || continue
        case "$key" in
            DISPLAY|WAYLAND_DISPLAY|XAUTHORITY|XDG_RUNTIME_DIR|DBUS_SESSION_BUS_ADDRESS) ;;
            *) continue ;;
        esac
        if [[ "$value" == "\$'"*"'" ]]; then
            inner=${value:2:${#value}-3}
            [[ "$inner" == *\\* ]] && continue
            value=$inner
        fi
        [ -n "$value" ] || continue
        if [ -z "$(eval_var "S_$key")" ]; then
            printf -v "S_$key" '%s' "$value"
        fi
    done
}

# Indirect read of a variable by name (no eval).
eval_var() {
    local name=$1
    printf '%s' "${!name:-}"
}

# resolve_session_env <user>
# Sets S_TYPE, S_DISPLAY, S_WAYLAND_DISPLAY, S_XAUTHORITY, S_XDG_RUNTIME_DIR,
# S_DBUS_SESSION_BUS_ADDRESS. Fails (with a log line) if DAMX cannot be shown.
resolve_session_env() {
    local user=$1
    local session uid home leader candidate
    local session_id

    S_TYPE="" S_DISPLAY="" S_WAYLAND_DISPLAY="" S_XAUTHORITY=""
    S_XDG_RUNTIME_DIR="" S_DBUS_SESSION_BUS_ADDRESS=""

    if ! session=$(find_graphical_session "$user"); then
        echo "No active local graphical session for $user; not launching DAMX."
        return 1
    fi
    read -r session_id S_TYPE leader <<< "$session"
    uid=$(id -u "$user") || return 1

    # 1) The user's systemd manager environment (kept current by the DE).
    parse_session_env < <(systemctl --user -M "${user}@" show-environment 2>/dev/null || true)
    # 2) Fallback: the session leader's environment.
    if [ "$leader" -gt 0 ] 2>/dev/null && [ -r "/proc/$leader/environ" ]; then
        parse_session_env < <(tr '\0' '\n' < "/proc/$leader/environ" 2>/dev/null || true)
    fi

    : "${S_XDG_RUNTIME_DIR:=/run/user/$uid}"
    : "${S_DBUS_SESSION_BUS_ADDRESS:=unix:path=$S_XDG_RUNTIME_DIR/bus}"

    if [ "$S_TYPE" = "x11" ]; then
        if [ -z "$S_XAUTHORITY" ] || [ ! -r "$S_XAUTHORITY" ]; then
            home=$(getent passwd "$user" | cut -d: -f6)
            S_XAUTHORITY=""
            for candidate in "$S_XDG_RUNTIME_DIR/gdm/Xauthority" "${home:-/home/$user}/.Xauthority"; do
                if [ -r "$candidate" ]; then
                    S_XAUTHORITY=$candidate
                    break
                fi
            done
        fi
        if [ -z "$S_DISPLAY" ]; then
            echo "X11 session $session_id of $user has no DISPLAY; not launching DAMX."
            return 1
        fi
        if [ -z "$S_XAUTHORITY" ]; then
            echo "X11 session $session_id of $user has no readable XAUTHORITY; not launching DAMX."
            return 1
        fi
    elif [ -z "$S_WAYLAND_DISPLAY" ] && [ -z "$S_DISPLAY" ]; then
        echo "Wayland session $session_id of $user exposes no WAYLAND_DISPLAY/DISPLAY; not launching DAMX."
        return 1
    fi
    return 0
}

# launch_damx <user>
launch_damx() {
    local user=$1
    local env_args=()
    local var

    if pgrep -u "$user" -f "$DAMX_GUI_PATH" > /dev/null; then
        echo "Interface is already running for $user!"
        return 0
    fi

    resolve_session_env "$user" || return 1

    for var in DISPLAY WAYLAND_DISPLAY XAUTHORITY XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS; do
        local value
        value=$(eval_var "S_$var")
        if [ -n "$value" ]; then
            env_args+=("$var=$value")
        fi
    done

    echo "Launching DAMX for $user ($S_TYPE): ${env_args[*]}"
    runuser -u "$user" -- env "${env_args[@]}" "$DAMX_LAUNCHER" > /dev/null 2>&1 &
    return 0
}

main() {
    local device target_user

    set -uo pipefail

    if [ -f "/etc/damx/nitro_key.conf" ]; then
        # shellcheck disable=SC1091
        source /etc/damx/nitro_key.conf
    fi
    # The key code is interpolated into a regex below; only accept a number.
    if ! [[ "${NITRO_KEY:-}" =~ ^[0-9]+$ ]]; then
        [ -z "${NITRO_KEY:-}" ] || echo "Warning: invalid NITRO_KEY '${NITRO_KEY}', using default 425."
        NITRO_KEY=425
    fi

    device=$(grep -A 5 -B 5 "AT Translated Set 2 keyboard" /proc/bus/input/devices | grep -m 1 "event" | sed 's/.*event\([0-9]\+\).*/\/dev\/input\/event\1/')
    if [ -z "$device" ]; then
        echo "Error: Could not find keyboard device."
        exit 1
    fi

    if ! command -v evtest >/dev/null 2>&1; then
        echo "Error: evtest is required for Nitro key detection. Re-run setup or install evtest."
        exit 1
    fi

    target_user=$(find_target_user)
    if [ -z "$target_user" ] || ! id -u "$target_user" >/dev/null 2>&1; then
        echo "Error: could not determine target desktop user for launching DAMX."
        exit 1
    fi

    echo "Monitoring Nitro/PredatorSense button (code $NITRO_KEY) on $device for user $target_user..."

    # evtest prints e.g. "Event: time ..., type 1 (EV_KEY), code 425 (KEY_PRESENTATION), value 1".
    # Match the exact code (425 must not match 4250) and key presses only.
    evtest "$device" | grep --line-buffered -E "type 1 \(EV_KEY\), code ${NITRO_KEY} \(.*\), value 1$" |
        while read -r _line; do
            launch_damx "$target_user" || true
        done
}

# Run only when executed, not when sourced (e.g. by a test harness).
if [[ "${BASH_SOURCE[0]:-$0}" == "$0" ]]; then
    main "$@"
fi
