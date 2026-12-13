# factorioTUI

A terminal UI to install, update and manage a Factorio headless server on Linux.
Several people can use it over SSH at the same time.

- Builds its own Podman container (Alpine, with a Debian fallback) that downloads the
  Factorio headless server straight from factorio.com. The **stable** channel is the
  same version Steam gives you by default.
- Runs the server as a systemd service (Podman Quadlet) under a dedicated `factorio` user.
- Upload / download worlds, manage mods and DLC, edit server settings and player lists.
- Uploads and downloads only touch the files in **your own home directory**.
- Access is limited to the group `factoriotui` and to `sudo` / `wheel` members.

> **The TUI runs as root.** `factoriotui` starts itself through `sudo`, so everything you do in
> it (install, build the image, start / stop the service, read and write server files, copy
> files to and from home directories) is done with root rights. Treat membership of the group
> `factoriotui` like sudo access to this tool: anyone in it can change the server and mods, and
> read the world files. Only the Factorio game process itself runs as the unprivileged
> `factorio` user, inside the container. Actions are logged to `/var/log/factoriotui/audit.log`.

## Requirements

- Linux with systemd, root access (sudo)
- Podman 4.4 or newer (needed for Quadlet)
- Python 3.10 or newer, with `venv`
- x86_64 or aarch64 (the aarch64 download name is untested)
- Internet access to factorio.com (and mods.factorio.com if you use the mod portal)

```sh
# Debian / Ubuntu
sudo apt install python3 python3-venv podman sudo
# Fedora / RHEL
sudo dnf install python3 podman sudo
# Arch
sudo pacman -S python podman sudo
```

## Install

```sh
git clone https://github.com/QCKlaudIA/factorioTUI.git factorioTUI
cd factorioTUI
sudo ./scripts/install.sh
```

The script is safe to run again; it updates the program and keeps your settings and data.
It installs into `/opt/factorioTUI/`, creates the group `factoriotui`, adds the command
`factoriotui` for all users and adds a sudoers rule so group members can start it
without a password.

## Give people access

```sh
sudo usermod -aG factoriotui alice
```

Alice has to log in again. After that she types `factoriotui`. You can also add and
remove people in the TUI under Settings, tab Access. Members of `sudo` or `wheel` can
always use it.

## First start

1. Run `factoriotui`.
2. On the Dashboard press **Install**. This creates the `factorio` user, builds the
   container image with the current stable Factorio version, writes the systemd unit
   and prepares `/opt/factorio` (saves, mods and config live there).
   The same thing from the command line: `sudo factoriotui install`.
3. Open the game port in your firewall: **UDP 34197** (change it in Settings, tab Container).
4. Press **Start**. If there is no save yet, the server creates a new map.

Players connect with `<server address>:34197`.

## Keys

| Key | Screen |
|-----|--------|
| `d` | Dashboard: status, players, start / stop / restart |
| `s` | Server: install, update, rollback, logs |
| `w` | Saves: upload, download, set active, new map, delete |
| `m` | Mods and DLC |
| `c` | Settings |
| `q` | Quit |

## Worlds

Upload and download pick files from your own home directory (you can not browse outside it).
Downloads go to `~/factorio-saves/` by default. Deleting a save always keeps a backup
in `/opt/factorio/backups`. By default the server loads the newest save; you can pin one
with **Set active**. Changes need a server restart.

## Mods and the mod portal

You can always upload a mod `.zip` from your home directory (Mods, **Upload**). To search
and download from the official mod portal, the tool needs your factorio.com account:

1. Log in at <https://factorio.com/profile> and reveal your **token** there.
   Use your username, not your e-mail address. The token is not your password.
2. In the TUI open Settings (`c`), tab **Container**, and fill in
   *factorio.com username* and *factorio.com token*. Press **Save**.
   If pasting into the field does not work in your terminal, run
   `factoriotui set-token --username YOURNAME` instead: it asks for the token with hidden
   input, and pasting works there.
3. Open Mods (`m`), press **From portal**, type a search word, press Enter,
   pick a mod and press **Download**. Required dependencies are downloaded too.
   The first search downloads the whole mod list once and caches it for a day.
4. **Update all** downloads newer compatible releases; the old files move to
   `/opt/factorio/backups/mods`.
5. Restart the server to load new or changed mods.

Notes:

- The mod portal needs a Factorio account that owns the game (a Steam purchase has to be
  linked on the profile page).
- The token is stored in `/etc/factoriotui/config.json`, readable by root only. It is never
  written to the audit log. If you regenerate the token on factorio.com, enter the new one.
- The same account is used to list your server publicly: Settings, tab Server,
  *List publicly* (the account is then also written to `server-settings.json`).
- Downloads are checked against the portal checksum and refused if they do not match.
- DLC (Space Age, Quality, Elevated Rails) are switched in the Mods screen. Space Age needs the other two.
  Players need the DLC to join a server that has it enabled.

## Updating Factorio

Server screen, **Update**. The tool backs up your saves, builds a new image for the newest
version of your channel and restarts the server (it asks first if players are online).
The old image stays for **Rollback**. Pin a version or switch to *experimental* in Settings, tab Container.

Optional: switch on *Daily auto-update* in Settings. It runs `factoriotui update --if-no-players`.

## Command line

```
factoriotui                 open the TUI
factoriotui status          service and version status
factoriotui start|stop|restart
factoriotui install
factoriotui update [--if-no-players] [--rebuild]
factoriotui backup          back up all saves
factoriotui set-token [--username NAME]   save the mod portal token
```

## Files and logs

| Path | What |
|------|------|
| `/opt/factorioTUI/` | the program |
| `/opt/factorio/` | server data: `saves/`, `mods/`, `config/`, `backups/` |
| `/etc/factoriotui/config.json` | tool settings (root only) |
| `/etc/containers/systemd/factorio.container` | the generated Quadlet unit |
| `/var/log/factoriotui/audit.log` | who did what and when |

Server logs: `journalctl -u factorio` or the Server screen.

## Uninstall

In the TUI use **Uninstall** on the Server screen first if you also want the server and its image
removed, then:

```sh
sudo ./scripts/uninstall.sh          # keeps settings, logs and the group
sudo ./scripts/uninstall.sh --purge  # removes those too
```

## Not verified yet

Written and tested without a real Podman / systemd host, so check these on your first run:
that Factorio starts on Alpine (`base_image = debian` in Settings is the fallback),
the aarch64 download, which mod `factorio_version` values a 2.1 server accepts,
and that a DLC missing from `mod-list.json` counts as enabled.

## Development

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```
