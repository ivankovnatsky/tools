# tools

Describe your machine in a few YAML files, then let `tools` make it so: packages,
dotfiles, macOS settings, background services and more, on macOS and Linux.

- **See it first.** `tools diff` shows the changes before anything happens.
- **It cleans up after itself.** Remove something from the config and the next
  deploy removes it from the machine.
- **It leaves your other things alone.** It removes only what it installed or took
  over. The exceptions are Homebrew cleanup, the Dock and `mgmt`, explained below.

**Contents:** [Install](#install) · [Quick start](#quick-start) ·
[Commands](#commands) · [Config](#config) · [Sections](#sections) ·
[Good to know](#good-to-know) · [Development](#development)

## Install

You need git and [uv](https://docs.astral.sh/uv/).

```console
uv tool install git+https://github.com/ivankovnatsky/tools
```

## Quick start

Save this as `config.yaml`, next to a `gitconfig` file of yours:

```yaml
files:
  - source: gitconfig
    target: ~/.gitconfig
    backup: true # keep an existing file as ~/.gitconfig.tools
```

Look at what would change, then apply it:

```console
tools diff --config config.yaml
tools deploy --config config.yaml
```

`deploy` shows the same preview and asks before it changes anything.

**Keep everything in one config.** A section that is missing counts as removed, so
deploying a second, smaller config uninstalls the rest. To run only a part, use
`--scope` or `--only`.

## Commands

| Command | What it does |
| --- | --- |
| `tools diff` | Shows what would change. Exits 1 if something would |
| `tools deploy` | Shows the changes, asks, then applies them |
| `tools deploy --approve` | Applies them without asking |
| `tools deploy --update` | Also upgrades what is already installed |
| `tools validate config.yaml` | Checks a config without changing anything |
| `tools status` | Shows whether your launchd jobs are running |
| `tools watch --config .` | Shows the changes on every edit. `--approve` deploys them |
| `tools dump` | Prints the config after all files are merged |

Run only a part with `--scope brew` (one section) or `--only brew:jq` (one item).
Both can be repeated. `tools COMMAND --help` lists every option.

### Running with sudo

Some things need root: files in `/etc`, daemons, accounts, system packages. Run
the same deploy with sudo to include them:

```console
sudo "$(command -v tools)" deploy --config .
```

Only those parts run as root, everything else still runs as you. Without sudo,
`tools` does your part and tells you what is left.

## Config

`--config` takes a file or a folder. Files can be YAML, TOML, JSON or Python.

For several machines, use a folder with one file per machine, named after its
hostname, and `include` the common parts:

```text
machines/laptop.yaml
machines/server.yaml
shared/common.yaml
```

```yaml
# machines/laptop.yaml
include: [../shared/common.yaml]

brew:
  casks: [kitty]
```

- The machine's own values win over included ones. Most lists, such as packages
  and files, are added together.
- An included item can't be removed again, so share only what every machine wants.
- On a new machine whose hostname isn't set yet, add `--machine laptop`.
- A `.py` file sets `config` to a dict, or to a function that returns one, and can
  import modules from the config folder's `lib/` (`from lib.ports import WEB`);
  `lib/__init__.py` is not run. **Its code runs on every load, also for `diff` and
  `validate`, and as root under sudo.** `tools watch` misses changes in folders
  symlinked into `lib/`, and in all of `lib/` when `--config` is a single file.
- An empty key like `brew:` is an error, in case you commented out its entries by
  mistake. To remove everything `tools` installed there, delete the key too.

### Values you reuse

```yaml
vars:
  dataDir: ~/data

files:
  - { target: "${dataDir}/photos", directory: true }
```

| Write | To get |
| --- | --- |
| `${name}` | a value from `vars` |
| `${env:NAME}` | an environment variable |
| `${sopsPath:NAME}` | the path of a decrypted [secret](#secrets) |
| `${sops:NAME}` | the secret itself, only inside `templates` |
| `$${` | a plain `${` |

## Sections

Use only the ones you need. The [example config](examples/config.yaml) and its
[Linux part](examples/linux.yaml) show more options.

| For | Sections |
| --- | --- |
| [Packages](#packages) | `brew`, `uv`, `npm`, `bun`, `go`, `cargo`, `pi`, `flatpak`, `ollamaModels`, `pacman`, `aur`, `nix` |
| [Files](#files) | `files`, `links`, `fetch`, `gitRepos`, `curlShell`, `skills`, `env` |
| [Secrets](#secrets) | `sops`, `templates` |
| [Services](#services) | `launchd`, `systemd` |
| [macOS](#macos) | `defaults`, `dock`, `settingsctl` |
| [Other settings](#other-settings) | `plist`, `ini`, `users`, `mcp`, `mgmt` |

### Packages

```yaml
paths: # `uv`, `npm` and `bun` need these, see the example config
  uv: /opt/homebrew/bin
  uvBin: ~/.local/bin
  uvToolDir: ~/.local/share/uv/tools

brew:
  brews: [jq, ripgrep, uv, mas]
  casks: [kitty]
  masApps: { Pages: 409201541 } # App Store, needs `mas`

uv:
  packages:
    ruff: {}
```

A plain deploy installs what is missing. Only `--update` upgrades, though
Homebrew may upgrade packages that share something with a new one.

`tools diff` also lists `uv` packages installed from a local checkout
(`git+file://`) that are behind it. `uv: { updates: follow }` makes a plain deploy
upgrade those. Pinned packages stay where they are.

- **`brew`** (macOS only, an error on Linux): `onActivation: { cleanup: uninstall }`
  also removes packages that aren't in the config, even if you installed them by
  hand. `zap` deletes app data too. Run `tools diff` before the first deploy with it.
- **`pacman`** (Arch Linux, sudo): list what the machine needs to boot and let you in
  under `protected`, such as the kernel and `openssh`. Nothing is protected by
  default. `--update` upgrades the whole system, and new packages wait until pending
  upgrades are done.
- **`aur`** (Arch Linux, sudo): builds run as you, with code written by strangers. Read each
  PKGBUILD first, and use `pin` to stay on a commit you have checked.
- **`nix`** (sudo, experimental: not tested on a real machine yet): installs Nix when it is missing, from a release you pin by checksum,
  and writes your settings to `/etc/nix/nix.custom.conf`. A changed setting restarts
  the Nix daemon, which can stop running builds. Dropping the section removes the
  settings, never Nix itself.

### Files

```yaml
files:
  - source: gitconfig # one file
    target: ~/.gitconfig
  - dir: home/config # a whole folder
    target: ~/.config
  - source: etc/shells # needs sudo
    target: /etc/shells
    mode: "0644"
```

**A file that is already there is overwritten.** Change that with:

| Option | What it does |
| --- | --- |
| `backup: true` | Moves a file `tools` didn't write, or that you edited since, to `<target>.tools` first |
| `once: true` | Writes the file only when it is missing |
| `skip: true` | Leaves this entry alone for now. Not for `dir` or sudo files |
| `secrets: true` | Never shows the content in a diff |
| `check: sshd -t -f %s` | Tests the new file first, and keeps the old one if that fails |
| `onChange: <command>` | Runs a command after the file changes |

A mistake in files like `/etc/fstab` or the SSH and sudo config can lock you out or
stop the machine from booting. Use `check` where you can, and deploy such a file by
itself with `--only`.

The other sections:

```yaml
links: # symlinks
  - { source: ~/.agents/skills/jira, target: ~/.claude/skills/jira }

fetch: # downloads, with an optional sha256
  ~/.local/bin/tool: { url: https://example.com/tool, mode: "0755" }

gitRepos: # checkouts, pulled with --update
  ~/src/website: https://example.com/jane/website.git

curlShell: # install scripts, run once
  https://example.com/install.sh: { shell: bash, uninstall: trash ~/.example }

skills: # agent skills, from git or a local folder
  sources: { anthropic: { url: https://github.com/anthropics/skills, subdir: skills } }
  targets: [~/.agents/skills]
  enable: [anthropic/pdf]

env: # variables and PATH for sh, fish and nu
  vars: { EDITOR: nvim }
  path: [~/.local/bin]
```

- `gitRepos` takes over a checkout that already exists. Dropping its entry moves it
  to the Trash, unless it has work that isn't pushed.
- `env` writes files to `~/.local/state/tools/env/`. Load the one for your shell
  from its startup file, for example `. ~/.local/state/tools/env/env.sh`. Every
  user can read them, so keep secrets out.

### Secrets

`sops` decrypts each secret from a [sops](https://github.com/getsops/sops) file into
a file of its own. `templates` writes config files that contain secrets.

```yaml
sops:
  age: { keyFile: ~/.config/sops/age/keys.txt }
  defaultSopsFile: secrets/default.yaml
  secrets:
    app/password: {} # `password` under `app`
    app-token: { generate: { length: 64 } } # random, made once

templates:
  app-settings:
    path: ~/.config/app/settings.json
    format: json # or yaml, toml, ini, env, raw
    content:
      port: 8080
      password: ${sops:app/password}
```

Secrets land in `~/.local/state/tools/secrets/`, readable only by you. These two
sections never show the values in a diff or a log.

### Services

```yaml
launchd: # macOS
  labelPrefix: com.example
  agents:
    notes-sync:
      command: /opt/homebrew/bin/notes-sync --watch
    cleanup:
      command: /usr/bin/find /tmp/web -mtime +7 -delete
      startCalendarInterval: { hour: 4, minute: 30 }
      keepAlive: false # jobs are kept running by default
      runAtLoad: false # and started right away
```

```yaml
systemd: # Linux
  user:
    sync.service:
      unit:
        Service: { ExecStart: "%h/.local/bin/sync --watch" }
        Install: { WantedBy: default.target }
      enable: true
```

- `agents` and `user` run as you. `daemons` and `system` need sudo.
- `dropIn` instead of `unit` changes a service that a package installed.
- To restart a service when something it uses changes, put `restartUnits` on that
  file, secret or package: `restartUnits: [launchd:com.example.notes-sync]`. On
  Linux it is `systemd:<unit>` or `systemd-user:<unit>`. Files that need sudo don't
  take it: use `restartOn` on the service. The restart also happens when `--scope` or
  `--only` leaves the service out.

### macOS

```yaml
defaults: # what you would set with `defaults write`
  user:
    com.apple.dock: { tilesize: 64 }
  restart: { com.apple.dock: Dock }

dock:
  apps: [/Applications/Safari.app, spacer, /System/Applications/Mail.app]
  others: [{ path: ~/Downloads, view: grid }]
  restart: true # show the new layout right away

settingsctl: # permissions, login items, host name, sleep and more
  loginItems: [Hammerspoon]
  hostName: laptop # needs sudo
  sleep: { computer: never, display: 10, disk: never } # needs sudo
```

- When you remove a `defaults` key or a Dock side, the value from before comes back,
  unless you changed it since.
- Apps you pinned to the Dock by hand are removed from a side you list.
- `settingsctl` needs the `settings` program from
  [packages/settingsctl](packages/settingsctl).

### Other settings

- **`plist`** and **`ini`** change single keys in files that an app also writes to.
  `ini` is for KDE Plasma 6.
- **`users`** (sudo) sets login shells and creates accounts. An account it created is
  deleted when you drop it, but the home folder stays.
- **`mcp`** registers MCP servers in Claude Code. It takes over a server that has the
  same name and scope.
- **`mgmt`** sets up self-hosted apps through their web APIs: Radarr, Sonarr, Lidarr,
  Prowlarr, Beszel, Forgejo, Jellyfin, NextDNS and Syncthing. **Some lists are
  complete:** whatever is missing from them is deleted in the app. Read the diff
  first. Each app needs its `*-mgmt` program from [packages](packages).

## Good to know

- **There is no rollback.** To undo a change, fix the config and deploy again.
- **What happens when you drop an entry:** files are deleted if you haven't edited
  them since. Git checkouts and other folders go to the Trash. Packages are
  uninstalled, along with dependencies nothing needs any more. A `curlShell` program
  stays unless you set `uninstall`.
- **`tools` remembers what it installed** in `~/.local/state/tools/state.json`. If
  you lose that file, it no longer knows what it may remove.
- **`curlShell` runs scripts from the internet**, and `brew` runs the official
  Homebrew installer when Homebrew is missing. List only sources you trust.

## Development

```console
uv sync     # set up
just test   # run the tests
just lint   # check style
```

`nix flake check` builds the Nix package and runs the same tests. The
[packages](packages/README.md) folder holds small programs that are separate from
the `tools` command.

Keep this file short: what a section does, one example, and what can go wrong.
Options belong in the [examples](examples), and how it works belongs in the code.

## Repo setup

Create repo:

```console
gh repo create ivankovnatsky/tools --public --disable-wiki \
  --description "Declarative configuration manager"
git push -u origin main
```

## License

[MIT](LICENSE)
