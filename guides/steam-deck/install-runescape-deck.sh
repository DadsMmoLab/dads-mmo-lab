#!/bin/bash
# ============================================================
#  Dad's MMO Lab — RuneScape 2009 for Steam Deck (no root)
#  Powered by 2009scape Singleplayer Edition
#
#  https://github.com/DadsMmoLab/dads-mmo-lab
#
#  Usage:
#    chmod +x install-runescape-deck.sh
#    ./install-runescape-deck.sh            # install / repair
#    ./install-runescape-deck.sh --uninstall
#
#  Why a separate Steam Deck installer?
#    The regular installer uses `sudo steamos-readonly disable` +
#    pacman to install Java 11 and MySQL libraries. Anything pacman
#    puts in /usr is wiped by the next SteamOS update, so the game
#    breaks every update.
#
#    This installer never uses sudo and never touches /usr:
#      • Java 11 (Eclipse Temurin) is downloaded into your home folder
#      • The database runs in a rootless podman container (MariaDB).
#        podman ships with SteamOS 3.5+ — nothing to install.
#      • The HD client (optional) is a user Flatpak
#    Everything lives in /home, which SteamOS updates never touch.
# ============================================================

INSTALLER_VERSION="1.0.0"
set -euo pipefail

# ── Settings (override with environment variables if you like) ─
SERVER_DIR="${RS_SERVER_DIR:-$HOME/runescape-server}"
DML_HOME="${DML_HOME:-$HOME/.local/share/dml-deck}"
JAVA_DIR="$DML_HOME/jre11"

# Pinned Java 11 build (has Nashorn, which 2009scape needs for saves).
JRE_VERSION="11.0.33.1+1"
JRE_URL="https://github.com/adoptium/temurin11-binaries/releases/download/jdk-11.0.33.1%2B1/OpenJDK11U-jre_x64_linux_hotspot_11.0.33.1_1.tar.gz"
JRE_SHA256="e32167b352a56497b0ac401409321c00948e0a4131d9d1f92abf0f901e7bf62d"

SP_REPO="https://github.com/2009scape/Singleplayer-Edition-Linux.git"

DB_IMAGE="docker.io/library/mariadb:10.11"
DB_CONTAINER="dml-rs-db"
DB_VOLUME="dml-rs-db-data"
# The bundled config expects 3306. We move it to 3307 so RuneScape
# never fights with a WoW server's database over the same port.
DB_PORT="${RS_DB_PORT:-3307}"

SARADOMIN_FLATPAK="org._2009scape.Launcher"

# ── Pretty output ────────────────────────────────────────────
RST='\033[0m'; BOLD='\033[1m'
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; WHITE='\033[1;37m'; RS='\033[0;33m'

print_step()    { echo ""; echo -e "${RS}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RST}"; echo -e "${WHITE}${BOLD} $1${RST}"; echo -e "${RS}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RST}"; }
print_success() { echo -e "${GREEN}✅ $1${RST}"; }
print_warning() { echo -e "${YELLOW}⚠️  $1${RST}"; }
print_error()   { echo -e "${RED}❌ $1${RST}"; }
print_info()    { echo -e "${BLUE}ℹ️  $1${RST}"; }

ask_yes_no() {
    # ask_yes_no "Question" [default y|n]
    local prompt="$1" default="${2:-y}" reply
    local hint="[Y/n]"; [ "$default" = "n" ] && hint="[y/N]"
    while true; do
        echo -en "${WHITE}${prompt} ${hint}: ${RST}"
        read -r reply || reply=""
        reply="${reply:-$default}"
        case "$reply" in
            [Yy]*) return 0 ;;
            [Nn]*) return 1 ;;
        esac
    done
}

die() { print_error "$1"; [ -n "${2:-}" ] && print_info "$2"; exit 1; }

# ─────────────────────────────────────────
# PRE-FLIGHT
# ─────────────────────────────────────────
check_system() {
    print_step "Checking your system"

    [ "$(uname -s)" = "Linux" ] || die "Linux required."
    [ "$(uname -m)" = "x86_64" ] || die "x86_64 required (Steam Deck is x86_64)."
    [ "$(id -u)" -ne 0 ] || die "Don't run this with sudo." \
        "Run it as your normal user: ./install-runescape-deck.sh"

    if [ -r /etc/os-release ] && grep -qi steamos /etc/os-release; then
        print_success "SteamOS detected — nothing will be installed outside your home folder"
    else
        print_info "Not SteamOS — that's fine, this works on any Linux with podman"
    fi

    for tool in curl tar sha256sum git; do
        command -v "$tool" >/dev/null 2>&1 || die "'$tool' is missing." \
            "It ships with SteamOS; on other distros install it with your package manager."
    done

    if ! command -v podman >/dev/null 2>&1; then
        die "podman not found." \
            "podman ships with SteamOS 3.5 and newer — update SteamOS (Settings → System)."
    fi
    if ! podman info >/dev/null 2>&1; then
        print_error "podman is installed but not working for your user."
        podman info 2>&1 | tail -5 | sed 's/^/    /'
        exit 1
    fi
    print_success "podman $(podman --version | awk '{print $3}') ready (rootless)"

    local avail_gb
    avail_gb=$(df -BG "$HOME" 2>/dev/null | awk 'NR==2 {print $4}' | tr -dc '0-9')
    if [ -n "$avail_gb" ] && [ "$avail_gb" -lt 3 ]; then
        die "Need at least 3GB free in your home folder (have ${avail_gb}GB)."
    fi
    print_success "Disk space OK (${avail_gb:-?}GB free)"

    # Any HTTP answer at all means we're online.
    if [ "$(curl -sS --max-time 15 -o /dev/null -w '%{http_code}' https://github.com 2>/dev/null)" = "000" ]; then
        die "Can't reach github.com — check your internet connection."
    fi
    print_success "Internet OK"
}

# ─────────────────────────────────────────
# JAVA 11 (user space)
# ─────────────────────────────────────────
java_has_nashorn() {
    "$JAVA_DIR/bin/jrunscript" -e 'print("ok")' 2>/dev/null | grep -q '^ok$'
}

install_java() {
    print_step "STEP 1/5 — Java 11 (in your home folder)"

    if [ -x "$JAVA_DIR/bin/java" ] && java_has_nashorn; then
        print_success "Java already installed: $("$JAVA_DIR/bin/java" -version 2>&1 | grep -i "version" | head -1)"
        return 0
    fi

    print_info "Downloading Eclipse Temurin JRE ${JRE_VERSION} (~45MB)..."
    local tmp
    tmp=$(mktemp -d)
    curl -fL --retry 3 --progress-bar -o "$tmp/jre.tar.gz" "$JRE_URL" \
        || die "Java download failed."
    echo "${JRE_SHA256}  $tmp/jre.tar.gz" | sha256sum -c --quiet - \
        || die "Java download is corrupt (checksum mismatch). Re-run the installer."

    rm -rf "$JAVA_DIR"
    mkdir -p "$JAVA_DIR"
    tar -xzf "$tmp/jre.tar.gz" -C "$JAVA_DIR" --strip-components=1
    rm -rf "$tmp"

    java_has_nashorn || die "Java installed but the Nashorn engine is missing — saves would fail."
    print_success "Java 11 installed to $JAVA_DIR"
    print_success "Nashorn JavaScript engine present (character saves will work)"
}

# ─────────────────────────────────────────
# 2009SCAPE SINGLEPLAYER FILES
# ─────────────────────────────────────────
jars_ok() {
    local jar size
    for jar in server.jar ms.jar client.jar; do
        [ -f "$SERVER_DIR/$jar" ] || return 1
        size=$(wc -c < "$SERVER_DIR/$jar")
        [ "$size" -gt 10000 ] || return 1
    done
}

fetch_server() {
    print_step "STEP 2/5 — Downloading 2009scape Singleplayer Edition"

    if [ -d "$SERVER_DIR" ] && jars_ok; then
        print_success "Server files already present at $SERVER_DIR"
        return 0
    fi
    if [ -e "$SERVER_DIR" ]; then
        print_warning "$SERVER_DIR exists but looks incomplete."
        ask_yes_no "Remove it and download again?" y || die "Aborted."
        rm -rf "$SERVER_DIR"
    fi

    print_info "Cloning (about 1.2GB — this takes a few minutes)..."
    git clone --depth 1 "$SP_REPO" "$SERVER_DIR" || die "Download failed."

    if ! jars_ok && command -v git-lfs >/dev/null 2>&1; then
        (cd "$SERVER_DIR" && git lfs pull) || true
    fi
    jars_ok || die "server.jar / ms.jar / client.jar are missing or tiny (Git LFS stubs)." \
        "Report this at https://github.com/DadsMmoLab/dads-mmo-lab/issues"
    print_success "Server files downloaded"
}

configure_server() {
    # Point the game + management server at our container's port.
    local f
    for f in "$SERVER_DIR/worldprops/default.json" "$SERVER_DIR/managementprops/properties.json"; do
        [ -f "$f" ] || die "Missing config file: $f"
        sed -i -E "s/(\"database_port\"[[:space:]]*:[[:space:]]*\")[0-9]+\"/\1${DB_PORT}\"/" "$f"
        grep -q "\"database_port\"[[:space:]]*:[[:space:]]*\"${DB_PORT}\"" "$f" \
            || die "Couldn't set the database port in $f"
    done
    print_success "Server configured to use the database on 127.0.0.1:${DB_PORT}"
}

# ─────────────────────────────────────────
# DATABASE (rootless podman MariaDB)
# ─────────────────────────────────────────
db_sql() {
    # Run SQL inside the DB container over TCP (only works once the real
    # server is up — the first-run init server listens on a socket only).
    podman exec "$DB_CONTAINER" mariadb -uroot -h127.0.0.1 -N -B "$@"
}

wait_for_db() {
    local i
    for i in $(seq 1 90); do
        if db_sql -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='global'" 2>/dev/null \
            | grep -qE '^[1-9]'; then
            return 0
        fi
        if [ "$(podman inspect -f '{{.State.Running}}' "$DB_CONTAINER" 2>/dev/null)" != "true" ]; then
            return 1
        fi
        sleep 2
    done
    return 1
}

setup_database() {
    print_step "STEP 3/5 — Database (MariaDB in a rootless podman container)"

    if podman container exists "$DB_CONTAINER" 2>/dev/null; then
        print_info "Database container already exists — checking it..."
        podman start "$DB_CONTAINER" >/dev/null
        if wait_for_db; then
            print_success "Existing database is healthy (your characters are kept)"
            podman stop -t 30 "$DB_CONTAINER" >/dev/null
            return 0
        fi
        print_warning "Existing database container didn't come up."
        podman logs --tail 20 "$DB_CONTAINER" 2>&1 | sed 's/^/    /'
        ask_yes_no "Delete the database and start fresh? (characters are lost)" n \
            || die "Leaving it alone. Check: podman logs $DB_CONTAINER"
        podman rm -f "$DB_CONTAINER" >/dev/null
        podman volume rm -f "$DB_VOLUME" >/dev/null 2>&1 || true
    fi

    print_info "Downloading MariaDB image (~120MB, one time)..."
    podman pull "$DB_IMAGE" || die "Couldn't download $DB_IMAGE"

    # First start imports data/global.sql automatically via the image's
    # /docker-entrypoint-initdb.d hook. The server connects as root with
    # an empty password over TCP, exactly like the bundled MySQL did — but
    # we only publish the port on 127.0.0.1, so nothing outside the Deck
    # can reach it.
    podman create \
        --name "$DB_CONTAINER" \
        -p "127.0.0.1:${DB_PORT}:3306" \
        -e MARIADB_ALLOW_EMPTY_ROOT_PASSWORD=1 \
        -e MARIADB_DATABASE=global \
        -v "${DB_VOLUME}:/var/lib/mysql" \
        -v "$SERVER_DIR/data/global.sql:/docker-entrypoint-initdb.d/global.sql:ro" \
        "$DB_IMAGE" >/dev/null || die "Couldn't create the database container."

    podman start "$DB_CONTAINER" >/dev/null
    print_info "Importing the game database (first run takes ~30 seconds)..."
    if ! wait_for_db; then
        podman logs --tail 30 "$DB_CONTAINER" 2>&1 | sed 's/^/    /'
        die "Database didn't start." "If port ${DB_PORT} is taken, re-run with RS_DB_PORT=3308 ./install-runescape-deck.sh"
    fi
    print_success "Database ready ($(db_sql -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='global'") tables)"
    podman stop -t 30 "$DB_CONTAINER" >/dev/null
}

copy_client_cache() {
    mkdir -p "$HOME/.runite_rs/runescape"
    if cp -f "$SERVER_DIR/data/cache/"* "$HOME/.runite_rs/runescape/" 2>/dev/null; then
        print_success "Client cache copied to ~/.runite_rs/runescape"
    else
        print_warning "Cache copy had issues — the client may re-download the cache on first run"
    fi
}

# ─────────────────────────────────────────
# OPTIONAL HD CLIENT (user flatpak)
# ─────────────────────────────────────────
install_hd_client() {
    print_step "STEP 4/5 — Optional HD client (Saradomin Launcher)"

    if ! command -v flatpak >/dev/null 2>&1; then
        print_info "flatpak not found — skipping HD client (SD client still works)"
        return 0
    fi
    if flatpak info --user "$SARADOMIN_FLATPAK" >/dev/null 2>&1; then
        print_success "Saradomin Launcher already installed"
    else
        echo "  The HD client is a Flatpak from Flathub (~150MB), installed just for"
        echo "  your user (no root). You can skip it and add it later by re-running."
        ask_yes_no "Install the HD client?" y || { print_info "Skipped HD client"; return 0; }
        flatpak remote-add --user --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo
        flatpak install --user -y flathub "$SARADOMIN_FLATPAK" \
            || { print_warning "HD client install failed — SD client still works"; return 0; }
        print_success "Saradomin Launcher installed"
    fi

    local cfg_dir="$HOME/.var/app/${SARADOMIN_FLATPAK}/data/2009scape"
    mkdir -p "$cfg_dir"
    cat > "$cfg_dir/config.json" << 'SARACONFIG'
{
  "ip_management": "localhost",
  "ip_address": "localhost",
  "world": 1,
  "server_port": 43594,
  "wl_port": 43595,
  "js5_port": 43595,
  "ui_scale": 1,
  "fps": 0,
  "width": 1280,
  "height": 800
}
SARACONFIG
    print_success "HD client pre-configured for your local server"
}

# ─────────────────────────────────────────
# LAUNCHER + HELPERS
# ─────────────────────────────────────────
write_launcher() {
    print_step "STEP 5/5 — Gaming Mode launcher"

    local launcher="$HOME/runescape-deck-launcher.sh"
    cat > "$launcher" << LAUNCHER
#!/bin/bash
# Dad's MMO Lab — RuneScape 2009 Steam Deck launcher v${INSTALLER_VERSION}
# Usage: runescape-deck-launcher.sh [--hd]
# No root, no system packages: Java lives in ${JAVA_DIR},
# the database is the rootless podman container '${DB_CONTAINER}'.

SERVER_DIR="${SERVER_DIR}"
JAVA_HOME="${JAVA_DIR}"
DB_CONTAINER="${DB_CONTAINER}"
SARADOMIN_FLATPAK="${SARADOMIN_FLATPAK}"
export JAVA_HOME PATH="\$JAVA_HOME/bin:\$PATH"
unset LD_PRELOAD LD_LIBRARY_PATH

LOGFILE="\${XDG_RUNTIME_DIR:-/tmp}/rs-deck-launch.log"
: > "\$LOGFILE"

USE_HD=0
[ "\${1:-}" = "--hd" ] && USE_HD=1

fail() {
    echo ""
    echo "  ❌ \$1"
    echo "  Last lines of \$LOGFILE:"
    tail -20 "\$LOGFILE" 2>/dev/null | sed 's/^/      /'
    echo ""
    echo "  Window closes in 30 seconds."
    sleep 30
    exit 1
}

cleanup() {
    trap - EXIT INT TERM
    echo ""
    echo "  Shutting down (saving your character — please wait)..."
    [ \$USE_HD -eq 1 ] && flatpak kill "\$SARADOMIN_FLATPAK" 2>/dev/null
    [ -n "\${CLIENT_PID:-}" ] && kill "\$CLIENT_PID" 2>/dev/null
    # Game server first (it writes saves through the DB), then ms, then DB.
    if [ -n "\${SERVER_PID:-}" ]; then
        kill -TERM "\$SERVER_PID" 2>/dev/null
        for _ in \$(seq 1 30); do kill -0 "\$SERVER_PID" 2>/dev/null || break; sleep 1; done
        kill -KILL "\$SERVER_PID" 2>/dev/null
    fi
    if [ -n "\${MS_PID:-}" ]; then
        kill -TERM "\$MS_PID" 2>/dev/null; sleep 2; kill -KILL "\$MS_PID" 2>/dev/null
    fi
    podman stop -t 30 "\$DB_CONTAINER" >/dev/null 2>&1
    echo "  ✅ Done! youtube.com/@DadsMmoLab"
    sleep 2
}
trap cleanup EXIT INT TERM

clear
echo ""
echo "  🗡️  DAD'S MMO LAB — RuneScape 2009 (Steam Deck)"
echo "  ══════════════════════════════════════════"
echo ""

[ -x "\$JAVA_HOME/bin/java" ] || fail "Java 11 missing at \$JAVA_HOME — re-run install-runescape-deck.sh"

# Clear out anything left over from a crash.
pkill -f "\$SERVER_DIR/server.jar" 2>/dev/null
pkill -f "\$SERVER_DIR/ms.jar" 2>/dev/null

echo "  Starting database..."
podman start "\$DB_CONTAINER" >> "\$LOGFILE" 2>&1 || fail "Couldn't start the database container."
DB_READY=0
for _ in \$(seq 1 45); do
    if podman exec "\$DB_CONTAINER" mariadb -uroot -h127.0.0.1 -e "SELECT 1" global >/dev/null 2>&1; then
        DB_READY=1; break
    fi
    sleep 2
done
[ \$DB_READY -eq 1 ] || { podman logs --tail 20 "\$DB_CONTAINER" >> "\$LOGFILE" 2>&1; fail "Database didn't start."; }
echo "  Database ready!"

cd "\$SERVER_DIR" || fail "Server folder missing: \$SERVER_DIR"
echo "  Starting management server..."
java -jar "\$SERVER_DIR/ms.jar" >> "\$LOGFILE" 2>&1 &
MS_PID=\$!
sleep 4
kill -0 "\$MS_PID" 2>/dev/null || fail "Management server failed to start."

echo "  Starting game server..."
java -jar "\$SERVER_DIR/server.jar" >> "\$LOGFILE" 2>&1 &
SERVER_PID=\$!
for _ in \$(seq 1 60); do
    grep -q "Successfully registered world" "\$LOGFILE" 2>/dev/null && break
    kill -0 "\$SERVER_PID" 2>/dev/null || fail "Game server died during startup."
    sleep 1
done

echo ""
echo "  ══════════════════════════════════════════"
echo "  ✅ GIELINOR IS OPEN! 🗡️"
echo "  ══════════════════════════════════════════"
echo "  Log in with any username + password —"
echo "  the first login creates your account."
echo "  Use the in-game LOGOUT button before quitting."
echo ""

if [ \$USE_HD -eq 1 ]; then
    flatpak run "\$SARADOMIN_FLATPAK" >> "\$LOGFILE" 2>&1 &
    CLIENT_PID=\$!
    wait "\$CLIENT_PID" 2>/dev/null
    CLIENT_PID=""
    # Saradomin spawns the real client then exits — wait for the sandbox.
    WAITED=0
    while flatpak ps 2>/dev/null | grep -q "\$SARADOMIN_FLATPAK"; do
        sleep 5; WAITED=\$((WAITED + 5)); [ \$WAITED -ge 14400 ] && break
    done
else
    echo "  Click the LEFT button (Standard Detail) at the login screen."
    java -jar "\$SERVER_DIR/client.jar" >> "\$LOGFILE" 2>&1 &
    CLIENT_PID=\$!
    wait "\$CLIENT_PID" 2>/dev/null
    CLIENT_PID=""
fi
# cleanup runs via the EXIT trap
LAUNCHER
    chmod +x "$launcher"
    print_success "Launcher: ~/runescape-deck-launcher.sh  (add --hd for the HD client)"

    local admin="$HOME/runescape-deck-admin.sh"
    cat > "$admin" << ADMIN
#!/bin/bash
# Dad's MMO Lab — give a RuneScape player admin rights (Steam Deck).
# Usage: runescape-deck-admin.sh USERNAME
set -euo pipefail
DB_CONTAINER="${DB_CONTAINER}"
USERNAME="\${1:-}"
if [ -z "\$USERNAME" ]; then read -rp "Username to make admin: " USERNAME; fi
if ! [[ "\$USERNAME" =~ ^[A-Za-z0-9_\ -]{1,12}\$ ]]; then
    echo "Usernames are 1-12 letters, numbers, spaces, - or _."; exit 1
fi
STARTED=0
if [ "\$(podman inspect -f '{{.State.Running}}' "\$DB_CONTAINER")" != "true" ]; then
    podman start "\$DB_CONTAINER" >/dev/null; STARTED=1
    for _ in \$(seq 1 30); do
        podman exec "\$DB_CONTAINER" mariadb -uroot -h127.0.0.1 -e "SELECT 1" >/dev/null 2>&1 && break
        sleep 2
    done
fi
podman exec "\$DB_CONTAINER" mariadb -uroot -h127.0.0.1 global \\
    -e "UPDATE members SET rights=2 WHERE username='\$USERNAME'; SELECT ROW_COUNT() AS updated;"
[ \$STARTED -eq 1 ] && podman stop -t 30 "\$DB_CONTAINER" >/dev/null
echo "Done. (0 updated = that player hasn't logged in yet.)"
ADMIN
    chmod +x "$admin"
    print_success "Admin helper: ~/runescape-deck-admin.sh USERNAME"
}

show_completion() {
    echo ""
    echo -e "${GREEN}${BOLD}══════════════════════════════════════════════════${RST}"
    echo -e "${GREEN}${BOLD}  ✅ RuneScape 2009 is installed — no root used!${RST}"
    echo -e "${GREEN}${BOLD}══════════════════════════════════════════════════${RST}"
    echo ""
    echo -e "${WHITE}Play now (Desktop Mode):${RST}  bash ~/runescape-deck-launcher.sh"
    echo ""
    echo -e "${WHITE}Add to Gaming Mode:${RST} Steam → Add a Non-Steam Game → Konsole, then"
    echo -e "  Properties → Launch Options:"
    echo -e "    ${GREEN}--hold -e bash $HOME/runescape-deck-launcher.sh${RST}"
    echo -e "  (or ${GREEN}... runescape-deck-launcher.sh --hd${RST} for the HD client)"
    echo -e "  Proton: OFF"
    echo ""
    echo -e "${WHITE}Survives SteamOS updates:${RST} Java, the database and the game"
    echo -e "  all live in your home folder. No re-install needed after updates."
    echo ""
}

# ─────────────────────────────────────────
# UNINSTALL
# ─────────────────────────────────────────
uninstall() {
    print_step "Uninstall RuneScape (Steam Deck edition)"
    echo "  This removes:"
    echo "    • the database container + volume ($DB_CONTAINER / $DB_VOLUME) — your characters"
    echo "    • $SERVER_DIR"
    echo "    • ~/runescape-deck-launcher.sh and ~/runescape-deck-admin.sh"
    echo "    • $JAVA_DIR"
    ask_yes_no "Continue?" n || exit 0
    podman rm -f "$DB_CONTAINER" >/dev/null 2>&1 || true
    podman volume rm -f "$DB_VOLUME" >/dev/null 2>&1 || true
    rm -rf "$SERVER_DIR" "$JAVA_DIR"
    rm -f "$HOME/runescape-deck-launcher.sh" "$HOME/runescape-deck-admin.sh"
    print_success "Removed."
    print_info "Optional extras you can remove yourself:"
    print_info "  podman rmi $DB_IMAGE"
    print_info "  flatpak uninstall --user $SARADOMIN_FLATPAK"
    print_info "  rm -rf ~/.runite_rs"
}

main() {
    case "${1:-}" in
        --uninstall) uninstall; exit 0 ;;
        -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
    esac
    echo -e "${RS}${BOLD}  🗡️  Dad's MMO Lab — RuneScape 2009 for Steam Deck v${INSTALLER_VERSION}${RST}"
    check_system
    install_java
    fetch_server
    configure_server
    setup_database
    copy_client_cache
    install_hd_client
    write_launcher
    show_completion
}

main "$@"
