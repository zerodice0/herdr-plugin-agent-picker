#!/bin/sh

socket_dir() {
    old_ifs=$IFS
    IFS=/
    set -f
    set -- ${HERDR_SOCKET_PATH}x
    IFS=$old_ifs
    name=$1
    shift
    for part; do name=${name}_$part; done
    dir=$HERDR_PLUGIN_STATE_DIR/run/${name%x}
}

print_frame() {
    # Bytewise reading is faster; the assignment lasts for this read only.
    IFS= LC_ALL=C read -r frame || [ -n "$frame" ] || return 0
    printf '%s' "$frame"
}

read_ready() {
    IFS= read -r pid && IFS= read -r root && IFS= read -r slot
}

read_reply() {
    # Claim one slot. An RDWR guard makes opening the reply safe; dropping it
    # before reading makes a dead standby (even with a reused PID) give EOF.
    exec 3>&-
    printf '%s %s %s\n' "$terminal" "$TERM" "$current" 5<>"$request" >&5 &&
        IFS= read -r result <&4 && [ -n "$result" ]
}

handoff() {
    read_reply 4<"$reply"
}

try_standby() {
    case $# in
        0) current=all ;;
        2) [ "$1" = --project ] && [ "$2" = current ] || return 1
           current=current ;;
        *) return 1 ;;
    esac
    [ -n "${TERM:-}" ] && [ -t 0 ] && [ -f "$dir/ready" ] || return 1
    read_ready 2>/dev/null <"$dir/ready" && [ "$root" = "$PWD" ] || return 1
    case $pid in ''|0*|*[!0-9]*) return 1 ;; esac
    case $slot in ''|*[!0-9a-f]*) return 1 ;; esac
    kill -0 "$pid" 2>/dev/null || return 1
    mailbox=$dir/slot-$slot
    request=$mailbox/request reply=$mailbox/reply
    [ -p "$request" ] && [ -p "$reply" ] || return 1
    if [ -e "/proc/$$/fd/0" ]; then
        terminal=$$
    else
        terminal=$(tty 2>/dev/null) || return 1
    fi
    umask 077
    set -C
    if ! printf '%s\n' "$$" 2>/dev/null >"$mailbox/claim"; then
        printf 'retry\n' 2>/dev/null 5<>"$request" >&5
        return 1
    fi
    handoff 2>/dev/null 3<>"$reply" 6<&0
}

if [ -n "${HERDR_PLUGIN_STATE_DIR:-}" ] && [ -n "${HERDR_SOCKET_PATH:-}" ]; then
    socket_dir
    if [ "$#" -eq 0 ] && [ -f "$dir/frame" ]; then
        print_frame 2>/dev/null <"$dir/frame"
    fi
    if try_standby "$@"; then
        [ "$result" != done ] || exit 0
        # The picker chose an agent on another machine: pane, session, SSH target.
        tab=$(printf '\t')
        rest=${result#*"$tab"} pane=${rest%%"$tab"*}
        rest=${rest#*"$tab"}
        exec python3 -m agent_picker attach "$pane" "${rest%%"$tab"*}" "${rest#*"$tab"}"
    fi
fi
exec python3 -m agent_picker tui "$@"
