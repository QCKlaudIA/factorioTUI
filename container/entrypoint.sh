#!/bin/sh
# Container start script (POSIX sh, runs under busybox on Alpine too).
# Configured only through environment variables set in the quadlet unit:
#   SAVE_NAME   save to load (without .zip); empty = newest save
#   MAP_PRESET  preset used if a new map has to be generated
#   PORT, RCON_PORT   listen ports inside the container (defaults below)
set -eu

# FACTORIO_APP / FACTORIO_DATA exist only so the script can be tested outside a container
APP="${FACTORIO_APP:-/opt/factorio}"
FACTORIO="$APP/bin/x64/factorio"      # PLAN (arm64 images): bin/arm64/factorio
CFG_INI="$APP/config/config.ini"
DATA="${FACTORIO_DATA:-/factorio}"
CONF="$DATA/config"
SAVES="$DATA/saves"

die() { echo "entrypoint: $*" >&2; exit 1; }

validate_env() {
    case "${MAP_PRESET:-}" in *[!a-z-]*) die "invalid MAP_PRESET";; esac
    case "${PORT:-34197}${RCON_PORT:-27015}" in *[!0-9]*) die "PORT and RCON_PORT must be numbers";; esac
}

prepare_dirs() {
    mkdir -p "$CONF" "$SAVES" "$DATA/mods" "$DATA/scenarios" "$DATA/script-output" \
        || die "cannot create directories in $DATA (is the volume writable for uid $(id -u)?)"
    [ -w "$DATA" ] || die "$DATA is not writable for uid $(id -u)"
}

copy_default() {    # copy_default <source> <dest>: never overwrites
    [ -e "$2" ] || cp "$1" "$2"
}

default_configs() {
    copy_default "$APP/data/server-settings.example.json"  "$CONF/server-settings.json"
    copy_default "$APP/data/map-gen-settings.example.json" "$CONF/map-gen-settings.json"
    copy_default "$APP/data/map-settings.example.json"     "$CONF/map-settings.json"
    for list in server-adminlist server-whitelist server-banlist; do
        [ -e "$CONF/$list.json" ] || echo '[]' > "$CONF/$list.json"
    done
    if [ ! -e "$CONF/rconpw" ]; then
        ( umask 077; tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 32 > "$CONF/rconpw" )
    fi
}

generate_save() {   # generate_save <path.zip>
    out="$1"
    echo "entrypoint: creating new map $out" >&2
    if [ -n "${MAP_PRESET:-}" ]; then
        set -- --config "$CFG_INI" --create "$out" --preset "$MAP_PRESET"
    else
        set -- --config "$CFG_INI" --create "$out" \
            --map-gen-settings "$CONF/map-gen-settings.json" --map-settings "$CONF/map-settings.json"
    fi
    "$FACTORIO" "$@" >&2 || die "map generation failed"
}

pick_save() {       # prints the chosen save path on stdout (everything else goes to stderr)
    if [ -n "${SAVE_NAME:-}" ]; then
        case "$SAVE_NAME" in */*|*..*) die "invalid SAVE_NAME";; esac
        save="$SAVES/$SAVE_NAME.zip"
        [ -f "$save" ] || die "save '$SAVE_NAME' not found in $SAVES"
        echo "$save"
        return
    fi
    newest=$(ls -t "$SAVES"/*.zip 2>/dev/null | grep -v '\.tmp\.zip$' | head -n 1 || true)
    if [ -z "$newest" ]; then
        generate_save "$SAVES/world.zip"
        newest="$SAVES/world.zip"
    fi
    echo "$newest"
}

start_server() {    # start_server <save>
    save="$1"
    set -- --config "$CFG_INI" \
        --start-server "$save" \
        --port "${PORT:-34197}" \
        --rcon-port "${RCON_PORT:-27015}" --rcon-password "$(cat "$CONF/rconpw")" \
        --server-settings "$CONF/server-settings.json" \
        --server-id "$CONF/server-id.json" \
        --server-adminlist "$CONF/server-adminlist.json" \
        --server-banlist "$CONF/server-banlist.json" \
        --mod-directory "$DATA/mods"
    # factorio refuses --server-whitelist without --use-server-whitelist, and an
    # enforced empty whitelist would lock everybody out: pass both flags only
    # once the list has entries
    if [ "$(tr -d ' \n\r\t' < "$CONF/server-whitelist.json")" != "[]" ]; then
        set -- "$@" --server-whitelist "$CONF/server-whitelist.json" --use-server-whitelist
    fi
    echo "entrypoint: starting factorio with save $save" >&2
    exec "$FACTORIO" "$@"      # exec: factorio becomes tini's child and gets SIGTERM (saves on stop)
}

validate_env
prepare_dirs
default_configs
save="$(pick_save)"
start_server "$save"
