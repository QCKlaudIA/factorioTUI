#!/usr/bin/env bash
# Remove factoriotui itself. Does NOT touch the factorio server/container or
# its data: use "Uninstall" in the TUI first if you want that gone as well.
# Usage: sudo ./uninstall.sh [--purge]    (--purge also removes settings, logs and the group)
set -euo pipefail

PURGE=0
[[ "${1:-}" == "--purge" ]] && PURGE=1

main() {
    [[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
    rm -f /usr/local/bin/factoriotui /etc/sudoers.d/factoriotui /etc/tmpfiles.d/factoriotui.conf
    rm -f /etc/systemd/system/factoriotui-update.service /etc/systemd/system/factoriotui-update.timer
    systemctl disable --now factoriotui-update.timer 2>/dev/null || true
    systemctl daemon-reload 2>/dev/null || true
    rm -rf /opt/factorioTUI
    echo "removed program files"
    if ((PURGE)); then
        # /etc/factoriotui holds the mod portal token
        rm -rf /etc/factoriotui /var/log/factoriotui
        getent group factoriotui >/dev/null && groupdel factoriotui
        echo "removed settings, logs and group"
    else
        echo "kept /etc/factoriotui, /var/log/factoriotui and group factoriotui (use --purge to remove)"
    fi
    echo "factorio server unit and data were not touched"
}

main "$@"
