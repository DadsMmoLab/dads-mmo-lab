#!/bin/bash
# ============================================================
#  Dad's MMO Lab — WoW WotLK + Playerbots for Steam Deck (no root)
#  Powered by AzerothCore (mod-playerbots fork)
#
#  https://github.com/DadsMmoLab/dads-mmo-lab
#
#  Usage:
#    chmod +x install-wow-wotlk-deck.sh
#    ./install-wow-wotlk-deck.sh                       # build on this Deck
#    ./install-wow-wotlk-deck.sh --load FILE.tar       # use images built on a PC
#    ./install-wow-wotlk-deck.sh --prebuilt REGISTRY   # pull prebuilt images
#    ./install-wow-wotlk-deck.sh --export FILE.tar     # (on a PC) build + save images
#    ./install-wow-wotlk-deck.sh --uninstall
#
#  Why a separate Steam Deck installer?
#    The regular installer disables SteamOS's read-only filesystem and
#    installs Docker with pacman. SteamOS updates replace /usr, so Docker
#    disappears after every update (hence Steam-Update-Fix/).
#
#    This installer never uses sudo:
#      • Containers run on rootless podman, which ships with SteamOS 3.5+
#      • `docker compose` is the official standalone docker-compose binary,
#        downloaded into ~/.local/share/dml-deck/bin and pointed at podman's
#        per-user socket
#      • A tiny `docker` → podman shim in the same folder keeps
#        wow-manage.sh and the existing guides working unchanged
#    Everything lives in /home, which SteamOS updates never touch.
# ============================================================

INSTALLER_VERSION="1.0.0"
set -euo pipefail

# ── Settings (override with environment variables if you like) ─
SERVER_DIR="${WOW_SERVER_DIR:-$HOME/wow-server-playerbots}"
DML_HOME="${DML_HOME:-$HOME/.local/share/dml-deck}"
DML_BIN="$DML_HOME/bin"

COMPOSE_VERSION="v2.40.3"
COMPOSE_URL="https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-x86_64"
COMPOSE_SHA256="dba9d98e1ba5bfe11d88c99b9bd32fc4a0624a30fafe68eea34d61a3e42fd372"

AC_REPO="https://github.com/mod-playerbots/azerothcore-wotlk.git"
AC_BRANCH="Playerbot"
PB_REPO="https://github.com/mod-playerbots/mod-playerbots.git"
PB_BRANCH="master"

IMAGE_PREFIX="localhost/dml/ac-wotlk"
IMAGE_TAG="playerbots"
TARGETS=(worldserver authserver db-import client-data)
DB_IMAGE="docker.io/library/mysql:8.4"

# Leave 2 CPU threads free while compiling so the Deck stays usable and
# doesn't run out of RAM (each compiler job can use 1-2GB).
_nproc=$(nproc 2>/dev/null || echo 4)
BUILD_CPUS="${DML_BUILD_CPUS:-$(( _nproc > 4 ? _nproc - 2 : 2 ))}"

MODE="build"
ARCHIVE=""
REGISTRY=""

# ── Pretty output ────────────────────────────────────────────
NC='\033[0m'; BOLD='\033[1m'
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; WHITE='\033[1;37m'; CYAN='\033[0;36m'; GOLD='\033[0;33m'

print_step()    { echo ""; echo -e "${GOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"; echo -e "${WHITE}${BOLD} $1${NC}"; echo -e "${GOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"; }
print_success() { echo -e "${GREEN}✅ $1${NC}"; }
print_warning() { echo -e "${YELLOW}⚠️  $1${NC}"; }
print_error()   { echo -e "${RED}❌ $1${NC}"; }
print_info()    { echo -e "${BLUE}ℹ️  $1${NC}"; }
die() { print_error "$1"; [ -n "${2:-}" ] && print_info "$2"; exit 1; }

ask_yes_no() {
    local prompt="$1" default="${2:-y}" reply
    local hint="[Y/n]"; [ "$default" = "n" ] && hint="[y/N]"
    while true; do
        echo -en "${WHITE}${prompt} ${hint}: ${NC}"
        read -r reply || reply=""
        reply="${reply:-$default}"
        case "$reply" in [Yy]*) return 0 ;; [Nn]*) return 1 ;; esac
    done
}

podman_sock() { echo "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/podman/podman.sock"; }

# ─────────────────────────────────────────
# PRE-FLIGHT
# ─────────────────────────────────────────
check_system() {
    print_step "Checking your system"

    [ "$(uname -s)" = "Linux" ] || die "Linux required."
    [ "$(uname -m)" = "x86_64" ] || die "x86_64 required."
    [ "$(id -u)" -ne 0 ] || die "Don't run this with sudo." "Run it as your normal user."

    if [ -r /etc/os-release ] && grep -qi steamos /etc/os-release; then
        print_success "SteamOS detected — nothing will be installed outside your home folder"
    fi

    local tool
    for tool in curl git sha256sum; do
        command -v "$tool" >/dev/null 2>&1 || die "'$tool' is missing."
    done

    command -v podman >/dev/null 2>&1 || die "podman not found." \
        "podman ships with SteamOS 3.5 and newer — update SteamOS (Settings → System)."
    podman info >/dev/null 2>&1 || { podman info 2>&1 | tail -5; die "podman isn't working for your user."; }
    print_success "podman $(podman --version | awk '{print $3}') ready (rootless)"

    # Rootless containers need a range of sub-UIDs. SteamOS sets this up
    # for the 'deck' user (it's what distrobox uses).
    if [ "$(podman unshare cat /proc/self/uid_map 2>/dev/null | wc -l)" -lt 2 ]; then
        print_error "Your user has no sub-UID range, so podman can only map one user."
        echo "  This is a one-time fix. /etc is writable on SteamOS — this does NOT"
        echo "  disable the read-only filesystem, and it survives updates:"
        echo -e "    ${CYAN}sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 $USER${NC}"
        echo -e "    ${CYAN}podman system migrate${NC}"
        exit 1
    fi
    print_success "Rootless user namespace OK"

    local need_gb=25
    [ "$MODE" = "build" ] || [ "$MODE" = "export" ] || need_gb=10
    local probe="$HOME" avail_gb
    avail_gb=$(df -BG "$probe" 2>/dev/null | awk 'NR==2 {print $4}' | tr -dc '0-9')
    if [ -n "$avail_gb" ] && [ "$avail_gb" -lt "$need_gb" ]; then
        die "Need at least ${need_gb}GB free in your home folder (have ${avail_gb}GB)."
    fi
    print_success "Disk space OK (${avail_gb:-?}GB free, need ~${need_gb}GB)"

    if [ "$(curl -sS --max-time 15 -o /dev/null -w '%{http_code}' https://github.com 2>/dev/null)" = "000" ]; then
        die "Can't reach github.com — check your internet connection."
    fi
    print_success "Internet OK"
}

# ─────────────────────────────────────────
# USER-SPACE TOOLS: docker-compose + docker shim
# ─────────────────────────────────────────
install_tools() {
    print_step "STEP 1/5 — Container tools (in your home folder)"
    mkdir -p "$DML_BIN"

    if [ -x "$DML_BIN/docker-compose" ] && \
       echo "${COMPOSE_SHA256}  $DML_BIN/docker-compose" | sha256sum -c --quiet - 2>/dev/null; then
        print_success "docker-compose ${COMPOSE_VERSION} already installed"
    else
        print_info "Downloading docker-compose ${COMPOSE_VERSION} (~75MB)..."
        curl -fL --retry 3 --progress-bar -o "$DML_BIN/docker-compose.part" "$COMPOSE_URL" \
            || die "docker-compose download failed."
        echo "${COMPOSE_SHA256}  $DML_BIN/docker-compose.part" | sha256sum -c --quiet - \
            || { rm -f "$DML_BIN/docker-compose.part"; die "docker-compose download is corrupt — re-run."; }
        mv "$DML_BIN/docker-compose.part" "$DML_BIN/docker-compose"
        chmod 755 "$DML_BIN/docker-compose"
        print_success "docker-compose installed"
    fi

    # `docker` shim: compose → docker-compose against podman's socket,
    # everything else → podman (which accepts the same commands/flags).
    cat > "$DML_BIN/docker" << 'SHIM'
#!/bin/bash
# Dad's MMO Lab (Steam Deck): `docker` → rootless podman.
export DOCKER_HOST="${DOCKER_HOST:-unix://${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/podman/podman.sock}"
# podman's Docker-compatible API has no BuildKit; use the classic builder
# (buildah still supports RUN --mount=type=cache, so ccache keeps working).
export DOCKER_BUILDKIT=0 COMPOSE_BAKE=false
HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
case "${1:-}" in
    compose) shift
             # Keep the podman-friendly Dockerfile in sync after `git pull`
             # (wow-manage.sh rebuilds run `docker compose up -d --build`).
             [ -f apps/docker/Dockerfile ] && "$HERE/dml-podman-dockerfile" . >/dev/null 2>&1
             exec "$HERE/docker-compose" "$@" ;;
    builder) # `docker builder prune` → drop podman's build cache
             exec podman image prune --build-cache -f ;;
    *)       exec podman "$@" ;;
esac
SHIM
    chmod 755 "$DML_BIN/docker"
    print_success "docker → podman shim installed in $DML_BIN"

    install_dockerfile_helper

    # Short image names (e.g. `docker run alpine` in wow-manage.sh) must
    # resolve without an interactive registry prompt.
    local regdir="$HOME/.config/containers/registries.conf.d"
    mkdir -p "$regdir"
    cat > "$regdir/50-dml-deck-shortnames.conf" << 'REG'
# Dad's MMO Lab (Steam Deck): short names used by the WoW scripts.
[aliases]
"alpine" = "docker.io/library/alpine"
"mysql" = "docker.io/library/mysql"
"mariadb" = "docker.io/library/mariadb"
"ubuntu" = "docker.io/library/ubuntu"
REG
    print_success "Short image names configured (~/.config/containers/registries.conf.d)"

    local path_line="export PATH=\"$DML_BIN:\$PATH\"  # Dad's MMO Lab (Steam Deck)"
    if ! grep -qF "$DML_BIN" "$HOME/.bashrc" 2>/dev/null; then
        echo ""
        echo "  To use 'docker', 'docker compose' and wow-manage.sh in Konsole, the"
        echo "  shim folder needs to be on your PATH. This adds one line to ~/.bashrc:"
        echo -e "    ${CYAN}${path_line}${NC}"
        if ask_yes_no "Add it?" y; then
            echo "$path_line" >> "$HOME/.bashrc"
            print_success "Added to ~/.bashrc (open a new Konsole window to use it)"
        else
            print_info "Skipped. Use $DML_BIN/docker directly instead."
        fi
    fi
    export PATH="$DML_BIN:$PATH"
}

install_dockerfile_helper() {
    # AzerothCore's Dockerfile uses $DOCKER_USER in stages that inherit it
    # from the 'runtime' stage without re-declaring the ARG. Docker quietly
    # treats the empty value as root; podman/buildah refuses ("can't find
    # uid for user :"). We generate apps/docker/Dockerfile.podman with the
    # ARGs re-declared, leaving the upstream file untouched so `git pull`
    # keeps working.
    cat > "$DML_BIN/dml-podman-dockerfile" << 'HELPER'
#!/bin/bash
# Usage: dml-podman-dockerfile SERVER_DIR
set -e
dir="${1:-.}"
src="$dir/apps/docker/Dockerfile"
dst="$dir/apps/docker/Dockerfile.podman"
[ -f "$src" ] || exit 0
if [ ! -f "$dst" ] || [ "$src" -nt "$dst" ]; then
    awk '{ print }
         /^FROM[ \t]+runtime[ \t]+AS[ \t]+/ {
             print "# Added by Dad'"'"'s MMO Lab (Steam Deck): re-declare for buildah"
             print "ARG USER_ID=1000"
             print "ARG GROUP_ID=1000"
             print "ARG DOCKER_USER=acore"
         }' "$src" > "$dst.tmp"
    mv "$dst.tmp" "$dst"
fi
# Keep it out of `git status` / `git pull`.
if [ -d "$dir/.git/info" ] && ! grep -qx 'apps/docker/Dockerfile.podman' "$dir/.git/info/exclude" 2>/dev/null; then
    echo 'apps/docker/Dockerfile.podman' >> "$dir/.git/info/exclude"
fi
HELPER
    chmod 755 "$DML_BIN/dml-podman-dockerfile"
}

ensure_podman_socket() {
    local sock; sock="$(podman_sock)"
    if ! curl -fsS --max-time 3 --unix-socket "$sock" http://d/_ping >/dev/null 2>&1; then
        if command -v systemctl >/dev/null 2>&1 && systemctl --user enable --now podman.socket >/dev/null 2>&1; then
            sleep 1
        else
            mkdir -p "$(dirname "$sock")"
            nohup podman system service --time=0 "unix://$sock" >/dev/null 2>&1 &
            sleep 2
        fi
    fi
    curl -fsS --max-time 5 --unix-socket "$sock" http://d/_ping >/dev/null 2>&1 \
        || die "podman's API socket isn't answering at $sock" \
               "Try: systemctl --user enable --now podman.socket"
    export DOCKER_HOST="unix://$sock"
    print_success "podman API socket ready (no Docker daemon needed)"
}

# ─────────────────────────────────────────
# SOURCE
# ─────────────────────────────────────────
fetch_source() {
    print_step "STEP 2/5 — AzerothCore + Playerbots source"

    if [ -d "$SERVER_DIR/.git" ] && [ -f "$SERVER_DIR/apps/docker/Dockerfile" ]; then
        print_success "Source already present at $SERVER_DIR"
    else
        if [ -e "$SERVER_DIR" ]; then
            print_warning "$SERVER_DIR exists but isn't an AzerothCore checkout."
            ask_yes_no "Remove it and download fresh?" n || die "Aborted."
            rm -rf "$SERVER_DIR"
        fi
        print_info "Cloning AzerothCore (Playerbot branch, latest commit only)..."
        git clone --depth 1 --branch "$AC_BRANCH" "$AC_REPO" "$SERVER_DIR" \
            || die "Clone failed — check your connection and re-run."
    fi

    if [ ! -d "$SERVER_DIR/modules/mod-playerbots/.git" ]; then
        print_info "Cloning mod-playerbots..."
        local i
        for i in 1 2 3; do
            rm -rf "$SERVER_DIR/modules/mod-playerbots"
            git clone --depth 1 --branch "$PB_BRANCH" "$PB_REPO" "$SERVER_DIR/modules/mod-playerbots" && break
            [ "$i" -eq 3 ] && die "mod-playerbots clone failed."
            print_warning "Retrying in 10 seconds..."; sleep 10
        done
    fi
    print_success "Source ready"
}

write_compose_config() {
    cd "$SERVER_DIR"
    "$DML_BIN/dml-podman-dockerfile" "$SERVER_DIR"

    # Fully-qualified DB image (podman won't guess registries).
    touch .env
    grep -q '^DOCKER_DB_IMAGE=' .env || echo "DOCKER_DB_IMAGE=${DB_IMAGE}" >> .env

    cat > docker-compose.override.yml << OVERRIDE
# Dad's MMO Lab — Steam Deck (rootless podman) overrides.
# Written by install-wow-wotlk-deck.sh v${INSTALLER_VERSION}.
#
#  • image: + pull_policy: never  → use OUR playerbots images, never pull
#    the official acore/* images (those don't include playerbots).
#  • userns_mode keep-id          → the container's 'acore' user (uid 1000)
#    is YOU on the host, so files in env/dist/etc and logs stay editable.
#  • build args                   → faster rebuilds (skip map-extractor
#    tools, Release build, no warning spam, bigger compiler cache).
#    Used by wow-manage.sh rebuilds.

x-dml-build-args: &dml-build-args
  USER_ID: "1000"
  GROUP_ID: "1000"
  CTOOLS_BUILD: "db-only"
  CTYPE: "Release"
  CWITH_WARNINGS: "OFF"
  CCACHE_MAXSIZE: "5G"

services:
  ac-worldserver:
    image: ${IMAGE_PREFIX}-worldserver:${IMAGE_TAG}
    pull_policy: never
    userns_mode: "keep-id:uid=1000,gid=1000"
    build:
      context: .
      dockerfile: apps/docker/Dockerfile.podman
      target: worldserver
      args: *dml-build-args
    volumes:
      - ./modules:/azerothcore/modules
    environment:
      AC_PLAYERBOTS_UPDATES_ENABLE_DATABASES: "1"
      AC_AI_PLAYERBOT_RANDOM_BOT_AUTOLOGIN: "1"
      AC_AI_PLAYERBOT_MIN_RANDOM_BOTS: "\${DML_MIN_BOTS:-1600}"
      AC_AI_PLAYERBOT_MAX_RANDOM_BOTS: "\${DML_MAX_BOTS:-2000}"
  ac-authserver:
    image: ${IMAGE_PREFIX}-authserver:${IMAGE_TAG}
    pull_policy: never
    userns_mode: "keep-id:uid=1000,gid=1000"
    build:
      context: .
      dockerfile: apps/docker/Dockerfile.podman
      target: authserver
      args: *dml-build-args
  ac-db-import:
    image: ${IMAGE_PREFIX}-db-import:${IMAGE_TAG}
    pull_policy: never
    userns_mode: "keep-id:uid=1000,gid=1000"
    build:
      context: .
      dockerfile: apps/docker/Dockerfile.podman
      target: db-import
      args: *dml-build-args
  ac-client-data-init:
    image: ${IMAGE_PREFIX}-client-data:${IMAGE_TAG}
    pull_policy: never
    userns_mode: "keep-id:uid=1000,gid=1000"
    build:
      context: .
      dockerfile: apps/docker/Dockerfile.podman
      target: client-data
      args: *dml-build-args
OVERRIDE
    mkdir -p env/dist/etc env/dist/logs
    print_success "docker-compose.override.yml written for rootless podman"

    # Same staged start script the regular installer uses (if available).
    local here; here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    if [ -f "$here/../wow-wotlk/dml-start.sh" ]; then
        cp "$here/../wow-wotlk/dml-start.sh" "$SERVER_DIR/dml-start.sh"
        chmod +x "$SERVER_DIR/dml-start.sh"
    fi
}

# ─────────────────────────────────────────
# IMAGES
# ─────────────────────────────────────────
image_name() { echo "${IMAGE_PREFIX}-$1:${IMAGE_TAG}"; }

images_present() {
    local t
    for t in "${TARGETS[@]}"; do
        podman image exists "$(image_name "$t")" || return 1
    done
}

build_images() {
    print_step "STEP 3/5 — Compiling the server (the long part)"
    echo "  Compiling on the Deck takes roughly 1–2 hours."
    echo "  Using ${BUILD_CPUS} of ${_nproc} CPU threads (set DML_BUILD_CPUS to change)."
    echo "  Keep the Deck plugged in. If it's interrupted, just re-run —"
    echo "  finished steps and compiled files (ccache) are reused."
    echo ""
    echo "  Faster: build on a Linux PC with:"
    echo -e "    ${CYAN}./install-wow-wotlk-deck.sh --export wotlk-images.tar${NC}"
    echo -e "  then on the Deck: ${CYAN}./install-wow-wotlk-deck.sh --load wotlk-images.tar${NC}"
    echo ""

    local log="$HOME/playerbots-build.log" t
    : > "$log"
    mkdir -p "$DML_HOME/tmp"
    cd "$SERVER_DIR"
    for t in "${TARGETS[@]}"; do
        print_info "Building $t... (log: ~/playerbots-build.log)"
        # taskset limits how many CPUs the compiler sees (nproc inside the
        # build follows the CPU affinity), which also caps parallel jobs.
        # TMPDIR: rootless buildah keeps the ccache mount under $TMPDIR, and
        # SteamOS's /tmp is RAM that's wiped on reboot — keep it on disk.
        if ! TMPDIR="$DML_HOME/tmp" taskset -c "0-$((BUILD_CPUS - 1))" podman build \
                --layers \
                -f apps/docker/Dockerfile.podman \
                --target "$t" \
                --build-arg USER_ID=1000 --build-arg GROUP_ID=1000 \
                --build-arg CTOOLS_BUILD=db-only \
                --build-arg CTYPE=Release \
                --build-arg CWITH_WARNINGS=OFF \
                --build-arg CCACHE_MAXSIZE=5G \
                -t "$(image_name "$t")" \
                . >> "$log" 2>&1; then
            tail -30 "$log"
            die "Build of $t failed. Full log: ~/playerbots-build.log"
        fi
        print_success "$t image ready"
    done
}

pull_images() {
    print_step "STEP 3/5 — Downloading prebuilt server images"
    local t src
    for t in "${TARGETS[@]}"; do
        src="${REGISTRY%/}/ac-wotlk-${t}:${IMAGE_TAG}"
        print_info "Pulling $src"
        podman pull "$src" || die "Couldn't pull $src"
        podman tag "$src" "$(image_name "$t")"
    done
    print_success "Prebuilt images ready — no compiling needed"
}

load_images() {
    print_step "STEP 3/5 — Loading server images from $ARCHIVE"
    [ -f "$ARCHIVE" ] || die "File not found: $ARCHIVE"
    podman load -i "$ARCHIVE" || die "Couldn't load $ARCHIVE"
    images_present || die "$ARCHIVE doesn't contain all four images (${TARGETS[*]})."
    print_success "Images loaded — no compiling needed"
}

export_images() {
    print_step "Saving images to $ARCHIVE"
    local imgs=() t
    for t in "${TARGETS[@]}"; do imgs+=("$(image_name "$t")"); done
    podman save -m -o "$ARCHIVE" "${imgs[@]}" || die "Couldn't save images."
    print_success "Saved $(du -h "$ARCHIVE" | cut -f1) to $ARCHIVE"
    echo ""
    echo "  Copy it to the Deck (USB stick, SD card, scp, Warpinator...) and run:"
    echo -e "    ${CYAN}./install-wow-wotlk-deck.sh --load $(basename "$ARCHIVE")${NC}"
}

get_images() {
    case "$MODE" in
        prebuilt) pull_images ;;
        load)     load_images ;;
        *)
            if images_present; then
                print_step "STEP 3/5 — Server images"
                print_success "Images already built — skipping compile"
                print_info "(to recompile: podman rmi $(image_name worldserver) and re-run)"
            else
                build_images
            fi
            ;;
    esac
    print_info "Fetching the database image..."
    podman pull "$DB_IMAGE" >/dev/null || die "Couldn't pull $DB_IMAGE"
}

# ─────────────────────────────────────────
# FIRST START
# ─────────────────────────────────────────
first_start() {
    print_step "STEP 4/5 — First start (downloads ~1.5GB of map data)"
    cd "$SERVER_DIR"

    # Friendly check: something else already on the WoW ports?
    if ! podman ps --format '{{.Names}}' 2>/dev/null | grep -qx ac-database; then
        local port busy=()
        for port in 3306 3724 8085; do
            (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null && busy+=("$port")
        done
        if [ ${#busy[@]} -gt 0 ]; then
            print_error "Port(s) ${busy[*]} already in use — another server or database is running."
            echo "  Stop it first (e.g. another WoW server: podman ps / docker ps), then re-run."
            echo "  Or move the database port: echo DOCKER_DB_EXTERNAL_PORT=3316 >> $SERVER_DIR/.env"
            exit 1
        fi
    fi
    local started_at; started_at=$(date +%s)
    docker compose up -d 2>&1 | tail -10 || die "docker compose up failed."

    print_info "Waiting for the world server (first start: 10–30 minutes)..."
    local elapsed=0 timeout=2700 since="$started_at"
    while [ $elapsed -lt $timeout ]; do
        if podman logs --since "$since" ac-worldserver 2>/dev/null | grep -q 'ready\.\.\.'; then
            echo ""
            print_success "Azeroth is READY! ⚔️"
            return 0
        fi
        printf "."
        sleep 10; elapsed=$((elapsed + 10))
    done
    echo ""
    print_warning "Still starting — check with: podman logs -f ac-worldserver"
}

create_account_help() {
    echo ""
    echo -e "${WHITE}${BOLD}Create your account${NC} (in a new Konsole window):"
    echo -e "  1. ${CYAN}docker attach ac-worldserver${NC}      (or: podman attach ac-worldserver)"
    echo -e "  2. ${GREEN}account create USERNAME PASSWORD${NC}"
    echo -e "     ${GREEN}account set gmlevel USERNAME 3 -1${NC}"
    echo -e "  3. Detach with ${YELLOW}Ctrl+P then Ctrl+Q${NC} — ${RED}never Ctrl+C${NC} (that stops the server)"
    echo ""
}

# ─────────────────────────────────────────
# GAMING MODE LAUNCHER
# ─────────────────────────────────────────
write_launcher() {
    print_step "STEP 5/5 — Gaming Mode launcher"
    local launcher="$HOME/wow-deck-launcher.sh"
    cat > "$launcher" << LAUNCHER
#!/bin/bash
# Dad's MMO Lab — WoW Playerbots Steam Deck launcher v${INSTALLER_VERSION}
# Rootless podman — no Docker, no sudo, survives SteamOS updates.
export PATH="${DML_BIN}:/usr/bin:/bin:\$PATH"
unset LD_PRELOAD LD_LIBRARY_PATH
SERVER_DIR="${SERVER_DIR}"
SOCK="\${XDG_RUNTIME_DIR:-/run/user/\$(id -u)}/podman/podman.sock"
export DOCKER_HOST="unix://\$SOCK"
LOGFILE="\${XDG_RUNTIME_DIR:-/tmp}/wow-deck-launch.log"
: > "\$LOGFILE"

clear
echo ""
echo "  ⚔️  DAD'S MMO LAB — WoW Playerbots (Steam Deck)"
echo "  ══════════════════════════════════════════"
echo "  Starting server..."

if ! curl -fsS --max-time 3 --unix-socket "\$SOCK" http://d/_ping >/dev/null 2>&1; then
    systemctl --user start podman.socket 2>>"\$LOGFILE" || \\
        { nohup podman system service --time=0 "unix://\$SOCK" >/dev/null 2>&1 & sleep 2; }
fi

cd "\$SERVER_DIR" || { echo "  ❌ \$SERVER_DIR missing"; sleep 15; exit 1; }
# podman keeps logs across restarts — only look at this launch's lines.
STARTED_AT=\$(date +%s)
if ! docker compose up -d >> "\$LOGFILE" 2>&1; then
    echo "  ❌ Failed to start. Log: \$LOGFILE"
    tail -15 "\$LOGFILE"; sleep 30; exit 1
fi

echo "  Waiting for Azeroth to wake up (first launch 5–15 min, then ~1 min)..."
for _ in \$(seq 1 180); do
    podman logs --since "\$STARTED_AT" ac-worldserver 2>/dev/null | grep -q 'ready\.\.\.' && { READY=1; break; }
    printf "."; sleep 5
done
echo ""
[ "\${READY:-0}" = "1" ] && echo "  ✅ AZEROTH IS READY!" || echo "  ⏳ Still starting — launch WoW in a minute"
echo ""
echo "  Press the STEAM button and launch WoW."
echo "  The server stops when WoW closes — or press ENTER to stop it now."

WOW_STARTED=0
for _ in \$(seq 1 120); do
    pgrep -fi 'Wow\.exe' >/dev/null 2>&1 && { WOW_STARTED=1; break; }
    read -r -t 5 && break
done
if [ \$WOW_STARTED -eq 1 ]; then
    echo "  ⚔️  WoW detected — enjoy!"
    while pgrep -fi 'Wow\.exe' >/dev/null 2>&1; do
        read -r -t 5 && break
    done
fi

echo "  Stopping server (saving)..."
docker compose stop -t 60 >> "\$LOGFILE" 2>&1
echo "  ✅ Server stopped. Safe to close."
sleep 3
LAUNCHER
    chmod +x "$launcher"
    print_success "Launcher: ~/wow-deck-launcher.sh"
}

show_completion() {
    echo ""
    echo -e "${GREEN}${BOLD}══════════════════════════════════════════════════${NC}"
    echo -e "${GREEN}${BOLD}  ✅ WoW WotLK + Playerbots installed — no root used!${NC}"
    echo -e "${GREEN}${BOLD}══════════════════════════════════════════════════${NC}"
    create_account_help
    echo -e "${WHITE}Game client:${NC} add your own 3.3.5a Wow.exe to Steam (Proton ON) and set"
    echo -e "  Data/enUS/realmlist.wtf to: ${GREEN}set realmlist 127.0.0.1${NC}"
    echo ""
    echo -e "${WHITE}Gaming Mode server launcher:${NC} Steam → Add a Non-Steam Game → Konsole,"
    echo -e "  Launch Options: ${GREEN}--hold -e bash $HOME/wow-deck-launcher.sh${NC}  (Proton OFF)"
    echo ""
    echo -e "${WHITE}Manage mods/config:${NC} wow-manage.sh works as normal in a new Konsole"
    echo -e "  window (it finds 'docker' via the shim on your PATH)."
    echo ""
    echo -e "${WHITE}Stop the server now:${NC} cd $SERVER_DIR && docker compose stop"
    echo ""
}

# ─────────────────────────────────────────
# UNINSTALL
# ─────────────────────────────────────────
uninstall() {
    print_step "Uninstall WoW WotLK (Steam Deck edition)"
    echo "  This removes the containers, the database volume (characters!),"
    echo "  the server images, $SERVER_DIR and ~/wow-deck-launcher.sh."
    ask_yes_no "Continue?" n || exit 0
    export PATH="$DML_BIN:$PATH"
    ensure_podman_socket || true
    if [ -f "$SERVER_DIR/docker-compose.yml" ]; then
        (cd "$SERVER_DIR" && docker compose down -v --remove-orphans) || true
    fi
    local t
    for t in "${TARGETS[@]}"; do podman rmi -f "$(image_name "$t")" >/dev/null 2>&1 || true; done
    rm -rf "$SERVER_DIR"
    rm -f "$HOME/wow-deck-launcher.sh"
    print_success "WoW server removed."
    if ask_yes_no "Also remove the shared tools in $DML_BIN (docker shim + compose)?" n; then
        rm -f "$DML_BIN/docker" "$DML_BIN/docker-compose"
        rm -f "$HOME/.config/containers/registries.conf.d/50-dml-deck-shortnames.conf"
        sed -i "\#$DML_BIN#d" "$HOME/.bashrc" 2>/dev/null || true
        print_success "Tools removed."
    fi
    print_info "Free build cache too with: podman system prune -a"
}

usage() { sed -n '2,30p' "$0"; }

main() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --prebuilt) MODE="prebuilt"; REGISTRY="${2:-}"; [ -n "$REGISTRY" ] || die "--prebuilt needs a registry, e.g. ghcr.io/OWNER"; shift 2 ;;
            --load)     MODE="load";   ARCHIVE="$(realpath -m -- "${2:-}")"; [ -n "${2:-}" ] || die "--load needs a file"; shift 2 ;;
            --export)   MODE="export"; ARCHIVE="$(realpath -m -- "${2:-}")"; [ -n "${2:-}" ] || die "--export needs a file name"; shift 2 ;;
            --uninstall) uninstall; exit 0 ;;
            -h|--help)  usage; exit 0 ;;
            *) usage; die "Unknown option: $1" ;;
        esac
    done

    echo -e "${GOLD}${BOLD}  ⚔️  Dad's MMO Lab — WoW WotLK Playerbots for Steam Deck v${INSTALLER_VERSION}${NC}"
    check_system
    if [ "$MODE" = "export" ]; then
        # PC-side helper: build the images and save them for a Deck.
        mkdir -p "$DML_BIN"; install_dockerfile_helper
        fetch_source
        "$DML_BIN/dml-podman-dockerfile" "$SERVER_DIR"
        images_present || build_images
        export_images
        exit 0
    fi
    install_tools
    ensure_podman_socket
    fetch_source
    write_compose_config
    get_images
    first_start
    write_launcher
    show_completion
}

main "$@"
