# 🎮 Steam Deck: No-Root Installers

The regular installers work, but on SteamOS they have to run `sudo steamos-readonly disable` and install Java or Docker with `pacman`. **Every SteamOS update replaces `/usr`**, so those packages disappear and the game stops working until you reinstall them. That's why [`Steam-Update-Fix/`](../Steam-Update-Fix/) exists.

The installers in this folder **never use `sudo` and never touch the read-only system**. Everything goes into your home folder (`/home/deck`), which SteamOS updates leave alone. Install once and it keeps working after updates.

---

## ✅ What works on Deck without root

| Game | Installer | How it avoids root | Survives SteamOS updates |
|------|-----------|--------------------|:---:|
| 🏃 RuneScape 2009 (SD) | `install-runescape-deck.sh` | Java 11 downloaded to your home folder; database runs in a rootless **podman** container | ✅ |
| 🏃 RuneScape 2009 (HD) | same installer (optional step) | Saradomin Launcher as a **user Flatpak** | ✅ |
| ⚔️ WoW WotLK 3.3.5a + Playerbots | `install-wow-wotlk-deck.sh` | Rootless **podman** + standalone `docker-compose` binary in your home folder | ✅ |
| ⚔️ Wrath Unbound add-on, `wow-manage.sh` | the existing scripts | Use the `docker` → podman shim the WotLK installer sets up | ⚠️ should work, not yet tested on a Deck |
| WoW Vanilla / TBC, MapleStory, Mu Online | not converted yet | Use the regular installers for now (they still need read-only disabled) | ❌ |

**Requirements:** SteamOS **3.5 or newer**. podman and Flatpak come with SteamOS, so you don't install anything system-wide.

---

## 🏃 RuneScape 2009

Open **Konsole** in Desktop Mode and run:

```bash
chmod +x install-runescape-deck.sh && ./install-runescape-deck.sh
```

What it does (about 10 minutes):

1. Downloads **Java 11** (Eclipse Temurin, checksum-verified) to `~/.local/share/dml-deck/jre11`. Java 11 matters: 2009scape saves characters with Nashorn, which newer Java versions dropped.
2. Downloads the **2009scape Singleplayer Edition** to `~/runescape-server`.
3. Starts a **MariaDB** database in a rootless podman container (`dml-rs-db`) and imports the game database. Your characters live in the podman volume `dml-rs-db-data`.
4. Optionally installs the **HD client** (Saradomin Launcher) as a user Flatpak.
5. Creates `~/runescape-deck-launcher.sh` and `~/runescape-deck-admin.sh`.

> **Why a container instead of the MySQL in the 2009scape download?** That bundled MySQL needs `libcrypt.so.1`, and its `mysql` command needs `libncurses.so.5`. SteamOS has neither, so the regular installer installs them with pacman, and updates remove them again. The container includes everything it needs. The database is only reachable from the Deck itself (`127.0.0.1:3307`). It uses port 3307 so it never collides with a WoW server's database on 3306.

**Play:** `bash ~/runescape-deck-launcher.sh` (add `--hd` for the HD client).

**Make yourself an admin** (log in once first): `bash ~/runescape-deck-admin.sh YourName`

**Gaming Mode:** Steam → *Add a Non-Steam Game* → **Konsole**. In its Properties, set:
- Launch Options: `--hold -e bash /home/deck/runescape-deck-launcher.sh` (or `... --hd`)
- Compatibility (Proton): **off**

---

## ⚔️ WoW Wrath of the Lich King + Playerbots

```bash
chmod +x install-wow-wotlk-deck.sh && ./install-wow-wotlk-deck.sh
```

Here's what the installer sets up:

- **podman** (already on SteamOS) runs the containers rootless, so there's no Docker daemon and no `docker` group.
- The official **`docker-compose`** binary (checksum-verified) goes in `~/.local/share/dml-deck/bin`. It talks to podman's per-user socket (`systemctl --user enable --now podman.socket`).
- A small **`docker` → podman shim** goes in the same folder and on your `PATH`, via one line in `~/.bashrc`. That's why `docker compose`, `docker attach ac-worldserver`, `wow-manage.sh` and the other WotLK guides keep working as written.
- A `docker-compose.override.yml` makes the containers run as *you* (`userns_mode: keep-id`). Config files and logs in `env/dist` stay owned by you and editable.
- The installer also writes `~/wow-deck-launcher.sh` for Gaming Mode.

### ⏱️ The long build, and how to skip it

The server is C++ and has to be compiled with mod-playerbots. You have three ways to get it:

| Option | Command | Time on Deck |
|--------|---------|--------------|
| **A. Build on the Deck** (default) | `./install-wow-wotlk-deck.sh` | ~1–2 h (estimate) |
| **B. Build on a Linux PC, copy to the Deck** | PC: `./install-wow-wotlk-deck.sh --export wotlk-images.tar`<br>Deck: `./install-wow-wotlk-deck.sh --load wotlk-images.tar` | minutes |
| **C. Download prebuilt images** | `./install-wow-wotlk-deck.sh --prebuilt ghcr.io/OWNER` | minutes |

The installer already makes option A quicker than the regular installer:
- It skips the map-extractor tools. They aren't needed, because the server downloads ready-made map data.
- It builds `Release` with compiler warnings off.
- It keeps a 5 GB compiler cache on disk (the default is 1 GB, which is too small for Playerbots). After an update or a module change, unchanged files are reused instead of recompiled.
- It uses all but 2 CPU threads, so the Deck stays responsive and doesn't run out of RAM. Change this with `DML_BUILD_CPUS=8 ./install-wow-wotlk-deck.sh`.

If the build gets interrupted, run the installer again. It picks up where it stopped.

Option B works on any Linux PC with podman (Fedora, Ubuntu, Bazzite, …). The `.tar` file is a few hundred MB. Copy it over with a USB stick, SD card, `scp` or Warpinator.

Option C needs someone to publish the images. The workflow [`.github/workflows/wotlk-deck-images.yml`](../../.github/workflows/wotlk-deck-images.yml) builds them on GitHub Actions and pushes them to `ghcr.io/<repo owner>`. Run it once from the Actions tab, then set the four packages to **public**.

### Gaming Mode

1. **Server:** Steam → *Add a Non-Steam Game* → **Konsole**. Launch Options: `--hold -e bash /home/deck/wow-deck-launcher.sh`. Proton: **off**.
2. **Game client:** add your own 3.3.5a `Wow.exe` as a Non-Steam game with Proton **on**. Set `Data/enUS/realmlist.wtf` to `set realmlist 127.0.0.1`.
3. Start the server tile and wait for **AZEROTH IS READY**. Then start WoW. The server stops when WoW closes.

Create your account the same way as the [regular guide](../wow-wotlk/WoW-WotLK-CREATE-ACCOUNTS.md): `docker attach ac-worldserver`, then detach with **Ctrl+P, Ctrl+Q**.

---

## 🤔 Why not an AppImage or a Flatpak?

AppImages and Flatpaks are great for desktop apps on the Deck, and the HD RuneScape client already ships as one. The servers are a bad fit:

- **WoW** is four services plus a MySQL database talking over a private network. Flatpak's sandbox isn't built for long-running daemons, and you'd have to repackage AzerothCore for every update. podman containers already do this job, and podman ships with SteamOS.
- **RuneScape** *could* be bundled as an AppImage (Java + server + database). The 2009scape files are about 1.2 GB, though, and someone would have to rebuild the AppImage whenever 2009scape updates. A user-space Java download plus a stock MariaDB container gets the same "no root, survives updates" result with nothing extra to maintain.

---

## 🔧 Troubleshooting

| Problem | Fix |
|---------|-----|
| `podman not found` | Update SteamOS to 3.5+ (Settings → System). |
| `no sub-UID range` | One-time fix that doesn't touch read-only mode (`/etc` is writable and persists): `sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 $USER && podman system migrate` |
| `podman's API socket isn't answering` | `systemctl --user enable --now podman.socket` |
| WoW build failed / ran out of memory | Run again with fewer threads: `DML_BUILD_CPUS=4 ./install-wow-wotlk-deck.sh` |
| `docker: command not found` in Konsole | Open a new Konsole window (the `PATH` line is in `~/.bashrc`), or run `~/.local/share/dml-deck/bin/docker` directly. |
| RuneScape database won't start | `podman logs dml-rs-db`. If port 3307 is taken: `RS_DB_PORT=3308 ./install-runescape-deck.sh` |
| Need to delete files the server created | `podman unshare rm -rf <path>` |
| Disk filling up | `podman system prune` (add `-a` to remove unused images too) |

---

## 🗑️ Uninstall

```bash
./install-runescape-deck.sh --uninstall
```

```bash
./install-wow-wotlk-deck.sh --uninstall
```

Each one asks before deleting anything. Your characters live in podman volumes and are removed too.

---

*These installers use the same open source projects as the main guides: [2009scape](https://github.com/2009scape/2009scape), [AzerothCore](https://github.com/azerothcore/azerothcore-wotlk) and [mod-playerbots](https://github.com/mod-playerbots/mod-playerbots). Go give them a star.* ⭐
