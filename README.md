# tools

Declarative configuration manager for the user environment: packages (brew, bun,
npm, uv, go, cargo, flatpak), git checkouts, dotfiles, MCP servers, ollama models,
curl-piped installers, and self-hosted service settings via their HTTP APIs —
reconciled from a YAML/JSON/TOML config against a local state file.

## Usage

```console
tools diff   [--config PATH]... [--scope SECTION]... [--only SECTION:NAME]...   # dry-run preview
tools deploy [--config PATH]... [--scope SECTION]... [--only SECTION:NAME]... [--approve] [--update]
tools watch  --config PATH... [--scope SECTION]... [--only SECTION:NAME]... [--approve]   # see Watch
tools validate CONFIG... [--platform darwin|linux] [--config-dir DIR]          # see Validate
tools dump   [--config PATH]... [--machine NAME]                               # see Dump
```

- `tools diff` shows what deploy would change and **exits 1 when changes are
  pending** (0 when clean) — usable as a check in scripts/CI. It never modifies
  the filesystem.
- `tools deploy` previews, asks for confirmation when there is anything to
  approve, then reconciles. `--approve` skips the prompt. A clean preview still
  deploys (state housekeeping, `--update` upgrades).
- `uv` and `go` installs, npm `subpackages`, `gitRepos` clones and pulls,
  `skills` git sources, `ollamaModels` pulls, `fetch` downloads, `curlShell`
  installs and `mgmt` jobs (deploy and preview) run concurrently, at most
  `TOOLS_JOBS` at a time (default: CPU count). Each item's output is held back
  and printed whole, and output, state and restartUnits still follow config
  order. Nested `gitRepos` or `fetch` paths, or worktrees of one repo, run one
  at a time. Concurrent git commands get no stdin and no askpass helpers, so a
  repo that needs a password fails instead of prompting. ssh can still ask for a
  key passphrase on the terminal: use an ssh agent, or `TOOLS_JOBS=1` to keep
  prompts.
- A plain deploy never upgrades anything already installed: it installs what is
  missing, removes what was dropped, reinstalls what changed in config (a new
  version, source, commit or ref) or whose declared `binary:` is missing (`npm`,
  `uv`, `go`) and converges config files. `--update`
  additionally upgrades what is already there, combined with `--scope` like any
  other run (`--scope gitRepos --update` only pulls checkouts). The preview of
  `deploy --update` lists them (`~ upgrade`, `~ pull`, `~ refetch`, `~ run
  onUpdate:`, ...), so it always asks; `tools diff` never shows them, and
  `watch` never runs them. With `--update`:
  - `gitRepos`: `git pull --ff-only` in every tracked checkout.
  - `skills`: git sources are fetched and moved to the newest commit of their
    ref.
  - `npm`, `bun`, `go`, `cargo`: packages without a version or commit pin are reinstalled
    at the latest release; `uv` runs `uv tool upgrade` on them, one at a time
    (it holds uv's tool-dir lock throughout). A `uv` package from a `git+`
    source is skipped when uv already has its source's current commit: the
    commit in the tool's `direct_url.json` against `git rev-parse` of the ref
    (default `HEAD`) for `git+file://` checkouts and `git ls-remote` for
    remotes. For a `git+file://` source with `#subdirectory=`, only commits
    touching that directory or the `../` paths its `pyproject.toml` names
    count. uv builds git sources from commits, so uncommitted edits do not.
    When the commit cannot be determined, the package is upgraded. A skipped
    package keeps its PyPI dependencies as they are.
  - `brew`: `brew upgrade` on tracked formulae and casks, `mas upgrade` on
    tracked App Store apps.
  - `ollamaModels`: tracked models are pulled again; `flatpak`: tracked apps get
    `flatpak update`.
  - `pacman` (root): `pacman -Syu`, the whole system, before installs.
  - `fetch`: tracked files without a `sha256` pin are downloaded again (and
    their `install` script re-run).
  - `files`: every distinct `onUpdate` command runs once (see below).
  - `settingsctl`: `scalingInit`, and a `defaultBrowser` the read cannot name,
    run again even though state records them applied; `mgmt`: every service
    runs, also those whose dry-run reports nothing to change, and arr when
    its input is unchanged.
  - `pi`, `mcp` and `curlShell` have no upgrade step.
- `--config` accepts a file or a directory and may be repeated; configs are
  deep-merged in order (scalars replace, dicts recurse, lists replace).
  **Relative `files:`, sops and templates sources always resolve against the
  first `--config` path's directory** (see [Config](#config)), so keep
  file-carrying sections there or use absolute or `~` paths.
- `--scope` limits the run to named sections (repeatable).
- `--only SECTION:NAME` limits a section to single items (repeatable; see
  below).
- `plan` and `apply` are hidden aliases for `diff` and `deploy`.

Sections: `bun`, `npm`, `uv`, `go`, `cargo`, `pi`, `mcp`, `curlShell`, `gitRepos`,
`sops`, `templates`, `files`, `fetch`, `env`, `skills`, `links`, `brew`,
`ollamaModels`, `flatpak`, `pacman`, `settingsctl`, `users`, `plist`, `ini`,
`launchd`, `systemd`, `defaults`, `dock`, `mgmt`.

### Validate

`tools validate` checks each config file or directory on its own: it loads,
merges and resolves placeholders, then runs every section's config checks for
`--platform` (default: this machine's), the same ones deploy runs before it
holds a section. It runs no commands, decrypts no sops file and reads no state;
it does read the files a section points at (`files` sources, template files,
local `skills` sources), which must exist, except a missing absolute `files`
source outside the config dir and `${toolsPath}` (built or provided on the
host); a `skills` url source not yet in the cache is pending, not an error.
Which `files` entries are system entries is judged from the target paths on
the machine running it. It prints `ok` or `FAIL` with the
errors per argument and exits 1 when any fails. Relative sources resolve
against `--config-dir`, else the directory argument itself or the file's
directory.

### Dump

`tools dump` prints a machine's merged config as YAML, with every `include:` and
`--config` applied. Keys and lists keep their merge order, since deploy follows
it. Placeholders (`${var}`, `${env:NAME}`, `${sops:NAME}`, `${sopsPath:NAME}`)
stay as written, so no environment or sops value is printed; a value written in
plain text in the config is. Files the config points at (`files` sources,
template `file`) show as paths as written, not contents. Deploy resolves
relative ones against the first `--config`, so moving that directory doesn't
show in a dump. Compare a refactor before and after:

```console
tools dump --config . --machine my-mac > /tmp/before.yaml
# refactor
tools dump --config . --machine my-mac | diff /tmp/before.yaml -
```

### Single items (`--only`)

`--only SECTION:NAME` runs one item of a section instead of all of it, e.g.
`tools deploy --only brew:jq --only launchd:caddy`. It works with `diff`,
`deploy` (with `--update` too, under `sudo` in both phases) and `watch`.

| Section | NAME |
| --- | --- |
| `brew` | a formula, cask, tap or `masApps` name |
| `uv`, `npm` | a package name |
| `files` | a target path (`~` allowed), or the `dir:` of a tree entry for the whole tree |
| `fetch` | a target path (`~` allowed) |
| `templates` | a template name |
| `launchd` | an agent or daemon name, or its label |
| `defaults` | a domain, in every scope that declares it |
| `mgmt` | a service (`nextdns`, `arr`, ...) |

- Only the selected items run; with `--only` alone the run covers just the
  named sections. `--scope X` and `--only X:...` for the same section is an
  error, as is an unknown section, a section not listed above, or a name that
  matches nothing in config.
- A narrowed run never removes anything, except that a selected `mgmt`
  service syncs fully, so its package still deletes remote items its config
  no longer lists. Every other item of the section is
  left alone: not removed, restored, moved aside, restarted or forgotten, and
  its state record is kept as it is. `brew` `onActivation.cleanup`,
  moves between `files`/`sops`/`templates`/`fetch`, a `defaults` key dropped
  from a selected domain, and pending `onChange` hooks of other entries wait
  for a full run.
- `tools diff` with the same `--only` shows exactly what deploy would do.
- A `uv` tool dir or `npm` prefix that changed since the last deploy is an
  error: run that section whole first.
- Any config error in a narrowed section refuses the run, even in an entry
  that is not selected.
- A selected `masApps` app whose App Store id changed is an error: run `brew`
  whole.

`tools status [--config PATH]...` prints the live state of managed launchd jobs
(loaded, pid, last exit code). It is read-only.

### Running with sudo (`sudo tools deploy`)

`sudo tools deploy` runs the whole config, like `darwin-rebuild`; tools itself
never calls sudo:

```console
sudo "$(command -v tools)" deploy --config PATH   # sudo's secure_path may hide ~/.local/bin
```

- tools refuses to run as root unless sudo started it for a normal user:
  `SUDO_USER` must name a non-root user (and match `SUDO_UID` when set).
  Every subcommand checks this before doing anything.
- First, everything else (all other sections, other `files` entries, launchd
  agents, `user` and `currentHost` defaults) runs in a forked child that has permanently dropped
  to `SUDO_USER` (`initgroups`, `setgid`, `setuid`; it aborts if it can get
  uid 0 back). That child is a plain `tools deploy --approve` as the user: same
  config resolution, the user's state file, `HOME`/`USER`/`LOGNAME`/`SHELL`
  from the user's account, no `TMPDIR` or `SUDO_*` variables.
- Then, as root, in this order (`ROOT_SECTIONS` in `tools/privilege.py`):
  `pacman`, `aur`, `files` entries the user cannot write, `users` login shells,
  `sops` secrets and `templates` the user cannot write, `settingsctl` host
  settings, then those files' and templates' `onChange` hooks, then
  `launchd` daemons, `systemd` system units and `defaults` `system:` keys. Their records go under `system` in the user's state file, saved by a
  child dropped to the user, so the file stays the user's. Root writes nothing else under the user's home:
  a daemon whose plist, log dir, log files or
  `workingDirectory` falls under it is an error (other daemons still deploy).
  Root goes second because daemons and host settings run what the user phase
  installs (brew, uv).
- Last, when root runs: `launchd` agents and (when it has work) `mgmt` in another
  dropped child, so an agent's `restartOn` sees system files root just wrote and
  a service `mgmt` configures can be a daemon root just started. Daemons owed a
  `restartUnits` restart are restarted by root itself, once: a daemon root
  creates, updates or reactivates starts fresh and is not kickstarted again.
  The user's state file is moved from a legacy location before root reads it.
- `PATH` in the user child is the one sudo passed, with these added in front when
  they exist and are missing: `~/.local/bin`, `/opt/homebrew/bin`,
  `/opt/homebrew/sbin`; `/usr/bin:/bin:/usr/sbin:/sbin` go last when missing. Shell rc files are never read.
- Both diffs are shown first (root's, then the user's from a short-lived
  dropped child) and one prompt covers both. A failed phase stops the root
  phase and `mgmt` after it; agents still run, as in a plain deploy. A failure
  in any exits non-zero.
- `--scope` restricts both phases; a scope without `files`, `launchd`, `systemd`,
  `defaults`, `settingsctl`, `users`, `pacman`, `aur`, `sops` or `templates` skips the root phase. `sudo tools diff` shows both diffs the same way.
  `watch` refuses root.
- Without sudo, `deploy` runs only the user part and prints one note per
  section pointing at `sudo tools deploy --scope ...` for the system part.

### Watch

```console
tools watch --config PATH... [--scope SECTION]... [--approve]
            [--debounce SECONDS] [--poll SECONDS] [--tmux]
```

- Runs once on startup, then again every time a file under the `--config` paths
  changes (same `--config`/`--scope` semantics as `deploy`, but `--config` is
  required: there is no `.` default). Changes are debounced: the run starts
  `--debounce` seconds (default 5) after the last change. Edits made during a
  run trigger a follow-up run.
- **Without `--approve` it only prints the diff**, never prompts and never
  deploys. With `--approve` every run is `tools deploy --approve`: unattended,
  no confirmation, removals included.
- A failed deploy, a config error or a crash is logged and watching continues.
  Ctrl-C stops it.
- Change detection polls each file's mode, mtime, size, inode and symlink target
  (dangling links included) every `--poll` seconds (default 1), following
  symlinked directories as the config loader does. Every poll re-stats the whole
  tree; for a large one, raise `--poll`. Only the `--config` paths are watched:
  `include:` files and `files:` sources outside them are not.
- Inside a watched directory everything is watched except `.git` and tools' own
  `.tools-*` temp files, plus whatever `ignore_patterns` in that directory's
  `.tools-watch.json` lists (same rules as nix-config's `.rebuild.json`): a
  plain name excludes a file or directory of that name at any depth; a pattern
  with `*` is a glob matched against the relative path at any depth. The file
  is re-read when it changes; a missing one means no patterns, an invalid one
  is warned about and treated as empty. Example:

  ```json
  { "ignore_patterns": ["README.md", ".direnv", "*.sync-conflict-*", "*.swp"] }
  ```
- The state file (and its `.lock`, `.tmp` and `.backup` siblings) is never watched. Other deploy targets inside a watched directory make each
  deploy trigger the next; keep them outside.
- Log lines are prefixed `[tools watch]`. `--tmux` runs it in tmux window
  `tools-watch` of session `<hostname>` (reused if already running) and switches
  to it, so it never shares a window with nix-config's `rebuild watch`.

## Config

See [examples/config.yaml](examples/config.yaml) for a full annotated example
and [examples/overrides.yaml](examples/overrides.yaml) for per-host overrides.
Formats: `.yaml`, `.yml`, `.json`, `.toml`.

A config _directory_ needs a `machines/` subdirectory with one
`machines/<hostname>.yaml` per host, or `machines/<hostname>/default.yaml` to keep
the entry point inside the host's directory (both at once is an error). Only that
file and its `include:` files are read; nothing else in the directory is.

`--machine NAME` (on `deploy`, `diff`, `dump`, `status`, `validate` and `watch`) loads
`machines/NAME.yaml` (or `machines/NAME/default.yaml`) instead of the hostname's
file, with sources still resolved against the config directory. Use it on a fresh machine whose hostname is not
set yet: `sudo "$(command -v tools)" deploy --config . --machine my-mac`. A
missing file is an error. If the machine config sets `settingsctl` `hostName`,
the deploy sets the hostname, and later runs need no `--machine`.

Paths that name a file to read accept relative, absolute and `~` paths:

- `include:` entries: relative to the directory of the file that declares them.
- `files:` `source` and `dir`, sops `defaultSopsFile` and `sopsFile`, and
  templates `file`: relative to the config directory (the first `--config`
  path, or its directory when it is a file), even when the entry comes from an
  included file or a later `--config` path.

Any config file may declare `include: [paths...]`; each included file is
merged underneath the including one. Scalars
from the including file win and mappings recurse. Lists a section manages
(`files`, `links`, `env.path`, `skills.targets`/`enable`,
`brew.brews`/`casks`/`taps`, `dock.apps`/`others`, `settingsctl` lists, ...)
append: included items first, in include order, then the including file's.
An item repeated later keeps only its last copy (it moves to that position),
and a later `links:` entry replaces an earlier one with the same target.
`dock.apps`/`others` append as written, repeats (spacers) included. Every
other list (`defaults` values, template content, launchd arguments) is
replaced whole. An included item cannot be removed, so share only items every
including host wants, and keep order-sensitive lists that differ per host
(`dock.apps`) out of shared files. Keyed entries still override as their
section does: a later `files:` entry wins on the same target, and a `brews`
`{name, restartUnits}` mapping adds units to a shared plain name. Repeated
`--config` paths still replace lists.

Each file may only use known top-level keys (every section, plus `stateFile`,
`paths`, `vars`, `include`); anything else fails the load, naming the file.
The macOS-only sections (`brew`, `settingsctl`, `launchd`, `defaults`, `dock`)
fail the load on any other OS.

A section, or a key in it listing what it manages (`uv.packages`,
`launchd.agents`, `brew.casks`, `dock.apps`, ...), left with nothing under it
is null, a config error that holds that section in `deploy` and `diff`: a key
whose entries were all commented out never removes anything. An absent key
manages nothing, and `{}` or `[]` removes everything tracked.

Notable keys:

- `stateFile` — where ownership state lives (default
  `~/.local/state/tools/state.json`).
- `paths` — binary/install locations the reconcilers use; documented in the
  comment block of `examples/config.yaml`.
- `files:` entries take `{source, target, mode?, secrets?}`,
  `{dir, target?, mode?, secrets?}` or `{target, directory: true, mode?}`, each
  with optional `onChange` and `onUpdate`. `source` and `dir` are relative to
  the config directory; absolute and `~` paths work too. A `dir:` tree lands under its
  `target` (default `~`), so `{dir: home/config, target: ~/.config}` keeps the
  repo path free of dot names; it must be a user path. `mode` must be a **quoted octal string**
  (`"0644"`); bare YAML ints are rejected as ambiguous. `secrets: true`
  suppresses inline content diffs for that entry. Removals wait while any entry
  is malformed; a target refused by another owner stays tracked and does not
  hold others.
- Each file is written in one of three modes:

  | Mode | Key | Existing target that differs | Entry removed |
  | --- | --- | --- | --- |
  | overwrite (default) | none (`backup: false` is the same) | overwritten every deploy; diff shown when tools wrote the file and it changed since (an app rewrote it), so the change can be copied into the repo; content tools never wrote is not shown | deleted if unchanged since tools wrote it |
  | once | `once: true` | left to the app; written again only when missing; no chmod | deleted if unchanged since tools wrote it |
  | backup | `backup: true` | one tools did not write, or that changed since, moved aside to `<target>.tools` first (see Ownership) | deleted, then `<target>.tools` restored |

  In every mode an existing `<target>.tools` is restored when the entry is
  removed (backups from before the modes included). Records carry no mode, so
  switching an entry's mode keeps its state. `once` and `backup` exclude each
  other and do not apply to `directory` entries; on a `dir:` tree they apply to
  every file in it. `secrets: true`, a secret's record and the secret heuristic
  suppress the diff.
- Whether an absolute `target` (after `~` expansion) is a user or a system
  file follows Unix permissions for the invoking user (`SUDO_USER` under
  sudo): walk down from `/` towards the target's directory (following
  symlinks, not the target itself), stopping at a missing path or a directory
  the user cannot search. An existing `directory: true` target reached this
  way is the user's when they own it; anything else is the user's when they
  can write the directory where the walk stopped. Otherwise it is a root-owned
  system file, deployed only
  by `sudo tools deploy` and tracked in root's records. It takes only `source`,
  `target`, `mode`, `secrets`, `onChange` (run as root, see below), `check`,
  `backup` and `once`; a target
  in a directory a non-root user can change is refused. A target not owned by root is replaced even when its
  content matches. As the user, deploy and diff leave it alone and print one
  note listing the system files that differ (and any it cannot read to
  check). The usual modes apply (an `/etc/static` symlink is overwritten, or
  moved aside with `backup: true`, like a file). A `system:` key is an error:
  the target alone decides.

  ```yaml
  files:
    - source: etc/shells
      target: /etc/shells
      mode: "0644"
  ```

- `skip: true` (on a `source`/`target` or `directory` entry, or a template; not
  on `dir:` trees) keeps the entry declared but
  writes nothing: the target is neither written nor removed, its state record
  stays as is, and its hooks do not run. Diff and deploy list it as
  `= skip <target>`, which alone does not prompt. Flip it off for one deploy
  to push repo changes; the target is then written in its mode.
- `directory: true` ensures the directory (and its parents) exists and applies
  `mode`. Only a directory tools created is tracked, and it is removed only
  while empty; parents and pre-existing directories are never removed. Other
  managed paths may live inside it. Inside `secretsDir` only mode `0751` (or
  none) is accepted.
- `onChange: "<shell command>"` (on `files:` entries and templates) runs via
  `/bin/sh -c` after the deploy creates, updates or chmods that entry, once per
  distinct command per section (a `dir:` walk runs it once however many files
  changed; templates run theirs after every phase). Unchanged deploys,
  removals and `tools diff` never run it; diff lists it as `run onChange`. A
  failing command fails the deploy, the written file stays, and the command is
  retried on each deploy until it succeeds or is no longer declared. Commands
  retried from an earlier deploy run first, then new ones in entry order
  (directory entries first); keep a check and the command it guards in one
  `onChange` (`a && b`). On a system entry it runs as root once the root
  phase has written everything before its first service section (`launchd`
  daemons, later systemd; `ROOT_SERVICES` in `tools/privilege.py`), as NixOS
  runs its triggers after activation and before units; root retries only
  commands system entries declare. Removing an entry does not run its hook.
  That is how changed `/etc` files are applied, e.g.:

  ```yaml
  files:
    - { source: etc/locale.gen, target: /etc/locale.gen, onChange: locale-gen }
    - source: etc/sysctl.d/90-local.conf
      target: /etc/sysctl.d/90-local.conf
      onChange: sysctl --system
    - source: etc/udev/rules.d/90-local.rules
      target: /etc/udev/rules.d/90-local.rules
      check: udevadm verify %s
      onChange: udevadm control --reload && udevadm trigger
    - source: etc/sysusers.d/local.conf
      target: /etc/sysusers.d/local.conf
      onChange: systemd-sysusers
    - source: etc/tmpfiles.d/local.conf
      target: /etc/tmpfiles.d/local.conf
      onChange: systemd-tmpfiles --create /etc/tmpfiles.d/local.conf
    - source: etc/ssh/sshd_config.d/local.conf
      target: /etc/ssh/sshd_config.d/local.conf
      check: sshd -t -f %s
      onChange: systemctl try-reload-or-restart sshd
  ```
- `check: "<shell command with %s>"` (on `source`/`target` entries, user or
  system) runs before new content is written: tools writes the content to a
  private temp file (0600, same basename), runs the command via `/bin/sh -c`
  with every `%s` replaced by that path (quoted), and writes the target only
  when it exits 0. On failure the old file stays, the entry fails (so its
  `onChange` does not run) and the deploy fails; the next deploy checks again.
  A chmod-only or unchanged deploy runs no check; `tools diff` lists it as
  `check first:` and never runs it. A check sees only the new file: one that
  depends on other files (an `Include`, a `source` line) is checked against
  what is on disk now. See "Sensitive Linux targets" below.
- `onUpdate: "<shell command>"` (on `files:` entries) runs only on
  `deploy --update` with `files` in scope, after the section converges, whether
  or not the entry changed: once per distinct command, however many entries or
  `dir:` files declare it. It is skipped when any entry declaring it was refused
  or failed to write, or when an `onChange` in the section failed. Plain deploy, `tools diff` and `watch` never run it.
  `tools diff` does not list it; the `deploy --update` preview does. A failing command fails the deploy; it is not kept
  pending and runs again on the next `--update`. Use it to drive an app's own
  plugin manager, with `onChange` installing what a new config declares.
- `restartUnits: [launchd:<label>]` (on user `files:` entries) restarts that
  launchd job whenever the entry's `onChange` would run, once that `onChange`
  (if any) succeeded, including a retry of one that failed earlier. Use it for
  a binary an `onChange` builds. `tools diff` shows the units under the
  entry's change row as `notify: <unit>`, and under the `~ run onChange` row
  of a retried `onChange`. See "restartUnits" under launchd.

  ```yaml
  files:
    - source: amethyst/amethyst.yml
      target: ~/.config/amethyst/amethyst.yml
      onChange: pkill -x Amethyst; open -a Amethyst
    - source: dotfiles/.config/nvim/lua/config/pack.lua
      target: ~/.config/nvim/lua/config/pack.lua
      onChange: nvim --headless +qa
      onUpdate:
        nvim --headless "+lua vim.pack.update(nil, { force = true })" +qa
    - target: ~/Screenshots
      directory: true
      mode: "0755"
  ```

- `vars` — placeholder values for every other section; see below.

### Sensitive Linux targets

tools keeps no generations and offers no rollback, so it stops before it
breaks: a change it cannot show is safe is refused, not applied. These targets
can leave a host unbootable, unreachable or locked out; give them a `check:`
when a checker exists, and deploy them on their own (`--only`) first:

| Target | Breaks | `check:` |
|---|---|---|
| bootloader (`/boot/loader/`, `/etc/kernel/cmdline`) | boot | none; keep a known-good entry |
| `/etc/mkinitcpio.conf(.d)`, initramfs | boot, LUKS unlock | `bash -n %s` (syntax only) |
| `/etc/fstab` | boot (emergency shell) | `findmnt --verify --tab-file %s` |
| `/etc/crypttab` | boot, LUKS unlock | none |
| `/etc/modprobe.d`, `/etc/modules-load.d` | boot, GPU, network | none |
| `/etc/ssh/sshd_config(.d)` | remote access | `sshd -t -f %s` |
| network (`/etc/NetworkManager/`, `/etc/nftables.conf`, resolv.conf) | remote access, DNS | `nft -c -f %s` (nftables) |
| `/etc/sudoers(.d)`, users, `/etc/shells`, PAM | admin access, login | `visudo -cf %s` (sudoers) |
| `/etc/pacman.conf`, pacman keyring | updates, installs | `pacman-conf --config %s` (exit on a bad file unverified) |

## Vars and placeholders

Resolved once, after all files and `--config` paths merge (per-host `vars`
win). String leaves only; mapping keys are never substituted.

```yaml
vars:
  dataDir: /Volumes/Data
  forgejoDir: ${dataDir}/forgejo # vars may reference vars
npm:
  packages:
    x: { postInstall: "echo $${HOME}" } # $${ is a literal ${
```

| Placeholder        | Resolves to                                       |
| ------------------ | ------------------------------------------------- |
| `${name}`          | `vars.name`; otherwise left as written            |
| `${env:NAME}`      | environment variable (unset is an error)          |
| `${sopsPath:NAME}` | path of the decrypted `sops.secrets.NAME` file    |
| `${sops:NAME}`     | the secret's value, only inside `templates` content |
| `$${`              | a literal `${`                                    |

- `name` is `[A-Za-z_][A-Za-z0-9_]*`; a string that is exactly `${name}` keeps the var's type.
- Anything else (`${API_KEY}`, `${1}`, `${FOO:-x}`, ...) passes through for the shell, claude, etc.
- The environment is read only via `${env:}`; its values are plain config, never secret.
- `links:`/`skills:` paths also expand `$VAR` from the environment; `sops`/`templates` paths expand `~` only.
- Unknown `${sops:}`/`${sopsPath:}` names are errors; an invalid `sops:` section is reported as such.

## Sops

One file per secret, decrypted with `sops` from `PATH` (or `binary:`).
Options follow sops-nix.

```yaml
sops:
  age:
    keyFile: ~/.config/sops/age/keys.txt
    sshKeyPaths: [~/.ssh/id_ed25519] # age1 recipients via in-process conversion; ssh-ed25519 only for the first readable key
    generateSshKey: true # default false
  secretsDir: ~/.local/state/tools/secrets # default; must be absolute after ~ expansion
  defaultSopsFile: secrets/default.yaml # relative to the first --config path; absolute and ~ work
  defaultSopsFormat: yaml # default
  # binary: /opt/homebrew/bin/sops
  # allowUserOwnedBinary: true # let sudo tools deploy run a binary that is not root-only
  secrets:
    externalDomain: {} # key defaults to the name
    aws/region: {} # nested key aws -> region; file <secretsDir>/aws/region
    dns-ip-1:
      key: nextDNS/IPs/0 # numeric segments index lists
      sopsFile: secrets/dns.yaml
      path: ~/.config/stubby/ip1
      mode: "0440" # default "0400"
      group: staff
      restartUnits: [launchd:org.example.stubby]
    ssh-key: { sopsFile: secrets/id.bin, format: binary } # whole file (or key: "")
    forgejo-jwt:
      generate: { length: 64, charset: alnum } # alnum | alpha | hex | urlsafe, or chars
```

- Each sops file is decrypted once per run, in memory; `tools diff` decrypts too and shows only path + action.
- Writes are atomic, mode/owner set before content; unchanged files are not rewritten.
- New dirs inside `secretsDir` are `0751` (as sops-nix); parents outside it use the normal umask.
- One failing secret doesn't stop the rest; its templates are blocked; the run exits non-zero.
- `generate` creates a value once and never overwrites; an existing untracked file is adopted as the value.
- Values must be strings (as sops-nix); quote numbers in the sops file. Numeric key segments index lists (`nextDNS/IPs/0`), as nix-config uses.
- An existing file with different content is replaced; one tools did not write, or that changed since, is moved aside first (see Ownership).
- One secret's path may not contain another's (`a` vs `a/b`).
- A whole-file secret (`key: ""`) is decrypted with input and output type set to its `format`, as sops-nix does.
- `age.generateSshKey: true` creates the first `sshKeyPaths` entry with
  `ssh-keygen -t ed25519` (no passphrase) when it does not exist, before
  anything decrypts, and logs its age recipient to add to `.sops.yaml`. An
  existing key is never touched. `tools diff` shows it as `+ generate ssh key`.
- An `sshKeyPaths` key that can't be read or converted is skipped with a warning, as in sops-nix. Conversion is done in Python with the same result as `ssh-to-age -private-key` (no external binary); only unencrypted OpenSSH ed25519 keys convert. The converted key is never written to disk.
- A secret or template whose `path` the user cannot write (nearest existing
  directory, as for `files` system entries), e.g. `/etc/credstore/token`, is a
  system path: `sudo tools deploy` writes it as root with its `owner`, `group`
  (default root) and `mode`, and removes it when dropped; the user run skips it
  and says when one is missing. Missing parent dirs are made with root's umask
  (systemd already ships `/etc/credstore` as `0700`). Root decrypts with the
  configured `age.keyFile` and `sshKeyPaths` (it can read the user's key;
  `/etc/ssh/ssh_host_ed25519_key` works too) with `HOME` set to root's, finds
  `sops` only in `/usr/bin:/bin:/usr/sbin:/sbin` (a `binary` must be root-only,
  unless `allowUserOwnedBinary: true` accepts another owner with a warning: then
  whoever can replace that binary, e.g. the user for brew's, runs code as root;
  it must still be an absolute path whose every component, symlink hops
  included, is owned by root or the invoking user, to a file only its owner can
  write, through directories no one else but wheel or admin can write, root-owned
  sticky ones like `/tmp` aside),
  and refuses paths under the user's home or in a directory a non-root user can
  change. A system template's `onChange` runs as root with root `files` hooks
  (see the root phase order). Root replaces an existing file another uid owns, or
  that a group or others may write beyond what is declared (new inode, same
  value for a generated secret), instead of chowning or chmodding it. A sops
  `binary` that is not root-only (and not allowed) fails only the secrets root
  would decrypt. A user
  template reading a generated system secret root has not written yet is a
  note, not a failure: `sudo tools deploy` renders it in a user pass after
  root's phase and before agents, `systemd` and `mgmt`, then writes
  `.tools-rendered` and restarts the system units it now owes. Once root's
  records hold the secret, a user who can't read it is a failure. Units read a credential with
  `LoadCredential=<name>` and `%d/<name>`.
  Default paths live in `secretsDir`, so system ones need an explicit `path`, or a
  `secretsDir` the user cannot write (root then writes its `.tools-rendered`).
  Files are persistent, not on a RAM disk: tools has no boot hook to re-render
  an emptied `/run`.
- `restartUnits: [launchd:<label>]` restarts that launchd job when the secret's content is rewritten (create, update or replace; a chmod alone does not). See "restartUnits" under launchd. `systemd:<unit>` / `systemd-user:<unit>` restart a system / user unit (see [systemd](#systemd)); other unit kinds only print `notify <unit> (changed: ...)`.

## Templates

Renders a file from YAML data or text. Options follow sops-nix templates.

```yaml
templates:
  app.ini: # path defaults to <secretsDir>/rendered/app.ini
    format: ini # raw (default) | yaml | json | toml | ini | env
    content:
      server: { DOMAIN: "git.${sops:externalDomain}", HTTP_PORT: 3000 }
      security: { INTERNAL_TOKEN_URI: "file:${sopsPath:forgejo-jwt}" }
    restartUnits: [launchd:org.example.forgejo]
  transmission:
    path: ~/.config/transmission/settings.json
    format: json
    content: { rpc-port: 9091, rpc-password: "${sops:transmission-password}" }
  caddyfile:
    path: ~/.config/caddy/Caddyfile
    file: templates/Caddyfile # raw text, relative to the first --config path; absolute and ~ work
```

- `content`: text for `raw`, mapping for `ini`/`env`/`toml`, mapping or list for `yaml`/`json`.
- `raw` content may also be a mapping of parts (`{10-base: "...", 50-host: "..."}`), joined in sorted key order, each ending in a newline. Mappings deep-merge across configs, so each one can add its own part; every config must use this form, since a string replaces the mapping.
- `env` values are shell single-quoted; `quote: false` writes `KEY=value`.
- `${sops:}` renders from the same decryption as `sops`, so diff and deploy agree.
- Default mode `0400`; `owner`/`group` and new dirs as in sops.
- An existing file with different content is replaced; one tools did not write, or that changed since, is moved aside first (see Ownership).
- `backup: false` overwrites such a file instead of moving it aside, and an earlier backup does not block it, as on `files:` entries. Use it for files an app rewrites when the config should always win (what the app wrote there is lost).
- With an invalid `sops:` section, templates without `path` are errors; there's no fallback to the default directory.
- Content is masked in diff/deploy output when it uses `${sops:}`, has `secrets: true`, was secret before, or looks like a key.
- `restartUnits` works as in sops: a rewritten file restarts each `launchd:<label>` job and `systemd:` / `systemd-user:` unit.
- `check: "<command with %s>"` validates the new content before it replaces the
  file: `%s` is the rendered temp file (same dir, final mode and owner), e.g.
  `caddy validate --adapter caddyfile --config %s` or `sshd -t -f %s`. A failing
  check keeps the old file and fails the deploy (output hidden for secret
  content); `restartUnits` and `onChange` do not fire. Runs as root for system
  templates; diff lists it and never runs it.

## Ownership (files, sops, templates)

- A path declared by two of `files`/`sops`/`templates`/`fetch`/`env` is refused by all of them. Moving a path between `files`, `sops`, `templates` and `fetch` moves its state record first (`~ move <path> (files -> templates)`), so the new section takes the file over in the same deploy; a file edited since tools wrote it keeps its old record and stays refused.
- Refused as well: symlinks managed by `links`, paths through them or inside
  their targets, skill copy dirs and the skills cache.
- Symlinked parents and case (on case-insensitive volumes) are normalized before comparing, so aliases match.
- A managed path may not be inside another one (for example, a secret named `rendered`).
- An unmanaged symlink at a target is never followed; it is moved aside like a file.
- Only tracked, unmodified files are removed; any invalid entry holds removals.
- Nothing is removed through a managed link.
- sops/templates state keeps device, inode and mtime, never values or hashes.
- A target whose content differs is replaced. If tools did not write it (untracked) or it changed since tools wrote it, it is first renamed to `<target>.tools`, keeping its mode, and the backup path is logged; a file tools wrote and nobody changed is replaced without a backup. This applies to `sops`, `templates`, `fetch`, `env` and `files:` entries with `backup: true`. A symlink at the target is never followed: the link itself is renamed. Backups are never removed by tools; when a `files:` entry is dropped and tools removes its target, `<target>.tools` is renamed back to `<target>` (`~ restore` in diff).
- Other `files:` entries are overwritten or left alone by their mode (see Config); `templates` entries with `backup: false` are overwritten.
- A target is moved aside at most once: if it needs replacing again while `<target>.tools` already exists, that entry fails (`!` in diff) and the file is left as is; other entries proceed. Remove the backup to let tools move it aside again.
- The replacement is written to a temp file first, so a failed write or download leaves the old file in place.
- `tools diff` shows such a write as `~ replace <target> (<reason>; old file moved aside to <target>.tools ...)`.
- Content tools did not write, or that changed since, is never shown, except a `files:` overwrite of a file tools wrote (see Config).
- `force:` was removed; setting it is a config error.
- State entries match declared paths by file identity, so a respelled path (alias, case) is the same entry.
- A tracked entry also records the file's device and inode; another file at that path (for example behind a repointed parent symlink) counts as untracked. A changed device number alone (APFS renumbers at mount) is accepted when the inode and mtime (or the `files:` hash) still match, and is re-recorded.
- `sops`/`templates` paths outside every `gitRepos` destination are written before `gitRepos` (so clones can use them); paths inside one, secrets whose `sopsFile` is inside one, templates using such a secret, then removals, after it. `tools diff` lists them in that order (`sops (after gitRepos)`).
- A path inside a `gitRepos` destination that is still not a checkout at write time (clone failed, section not run, or a plain directory; a `.git` file, as in linked worktrees and submodules, counts as a checkout) is refused, as is one where any enclosing destination is not a checkout.
- Ownership is re-checked after cloning, so a symlink a checkout brings in can't make two sections' paths collide unnoticed.
- `${sops:}` of a generated secret reads its file only while it is the file tools wrote.
- With config errors, `tools diff` lists the removals deploy holds (`~ hold`).

## Differences from nix-config/sops-nix

| Option / behaviour | sops-nix | tools | Why |
| --- | --- | --- | --- |
| Secrets location | `/run/secrets`, `~/.config/sops-nix/secrets` | `secretsDir` (`~/.local/state/tools/secrets`) | runs beside sops-nix during migration |
| `path` | symlink into the secrets dir | regular file written at `path` | no generation dirs to link into |
| `sops.placeholder.NAME` | Nix placeholder string | `${sops:NAME}` | no Nix evaluation |
| Template `content` | text only | text, or YAML data via `format` | services get their native format |
| `restartUnits` | restarts systemd units | `launchd:<label>` restarts that launchd job, `systemd:<unit>` / `systemd-user:<unit>` a system / user unit (see [systemd](#systemd)); other kinds print a notice | one config for macOS and Linux |
| `age.sshKeyPaths` | converted in-process | first readable key passed to `sops` (`SOPS_AGE_SSH_PRIVATE_KEY_FILE`, for `ssh-ed25519` recipients); every unencrypted ed25519 key also converted in-process (as `ssh-to-age`) into `SOPS_AGE_KEY` | `sops` only reads one SSH key, and only for `ssh-ed25519` recipients |
| Removal | old generations pruned | only tracked, unmodified files | never delete what tools didn't write |
| Ownership | none | one owner per path; no writes through symlinks | safety |
| Diff | n/a | path + action, content masked | no secrets in logs |
| `generate` | n/a | create-once random secrets | first-run app secrets |
| `owner` default | `root` (system module) | the user running tools; root for system paths | user-level tool |
| Untracked or changed file at `path`/template path | overwritten | moved aside to `<path>.tools`, then written | never lose hand-written files |

## Skills

`skills:` installs [Agent Skills](https://agentskills.io) (directories
containing `SKILL.md`) from git repos or local directories into every agent's
skills directory:

```yaml
skills:
  sources:
    anthropic:
      url: https://github.com/anthropics/skills
      ref: main          # optional branch, tag or commit
      subdir: skills     # optional
    mine:
      path: ./skills     # relative to the first --config path
  targets: [~/.agents/skills, ~/.codex/skills]
  enable:
    - anthropic/pdf
    - mine/*             # every skill in a source
    - skill: mine/claw-only
      targets: [~/.openclaw-skills]   # only here
      as: claw                        # optional install name
```

- Skill IDs are `<source>/<path to the dir holding SKILL.md>`; nested skills
  install flat as `<target>/<last path segment>/`.
- Git sources are cloned into `cacheDir` (default `~/.cache/tools/skills`),
  which tools owns outright. `diff` never touches the network: it previews
  first fetches and url/ref changes. A deploy only fetches an existing clone
  when its url, ref or subdir changed; new upstream commits on an unchanged ref
  need `deploy --update`, like `gitRepos` pulls.
- Ownership follows `files:`. An existing directory tools did not create is
  never overwritten, a copy modified since tools wrote it is neither updated
  nor removed, and removals only run when every source fetched and every
  entry resolved.
- The `linkTargets` option was removed and is now a config error; manage
  skill symlinks with `links:`.

## Links

`links:` manages symlinks:

```yaml
links:
  - source: ~/.agents/skills/jira   # what the link points at
    target: ~/.claude/skills/jira   # the symlink to create
```

- `~` and `$VARS` expand; both paths must be absolute afterwards and each
  target may appear once. Links get absolute targets; parent dirs are created.
- An existing file, directory or foreign symlink is never replaced. A symlink
  already pointing at the source (relative or absolute) is adopted silently.
- A missing source is skipped with a warning, so no dangling link is made.
- A tracked link is repointed or removed only while it still points where
  tools left it, and removals are held while any entry is invalid.

## curlShell

`curlShell:` runs `curl -fsSL <url> | <shell>` once per url. An entry is a
shell, or a mapping with `shell` and an optional `uninstall` command:

```yaml
curlShell:
  https://example.com/install.sh: bash
  https://example.com/other-install.sh:
    shell: bash
    uninstall: trash ~/.other ~/.local/bin/other
```

- A url is installed once and tracked in state; it runs again only after it is
  dropped from config and added back. There is no upgrade step.
- `uninstall` is recorded in state when the url installs, and kept current
  while the entry stays in config. When the entry is dropped, deploy runs the
  recorded command via `/bin/sh -c` and then forgets the url. A failing
  command fails the deploy and keeps the url tracked, so it is retried next
  deploy.
- A dropped url without a recorded `uninstall` is only released from state
  (whatever the script installed stays).
- `tools diff` shows `+ install <url>`, `- uninstall <url> (runs: <command>)`
  and `~ forget <url> (no uninstall; releases tracking)`.
- A malformed entry fails the section; nothing is installed or uninstalled
  until it is fixed.

## fetch

`fetch:` downloads files from https URLs, the nix `fetchurl` equivalent (a vim
spell file, a release binary with no brew formula):

```yaml
fetch:
  ~/.config/nvim/spell/uk.utf-8.spl: https://ftp.nluug.nl/vim/runtime/spell/uk.utf-8.spl
  ~/.local/bin/tool:
    url: https://example.com/tool-v1.2
    sha256: 3b0c...   # optional
    mode: "0755"      # quoted octal, default 0644
    restartUnits: [launchd:com.example.tool] # kickstarted when rewritten
  /Applications/Tool.app:
    url: https://example.com/tool-v1.2.zip
    sha256: 9f2a...   # of the download
    install: |        # like nix's installPhase
      ditto -x -k "$src" .
      mv dist/Tool.app "$out"
      codesign --force --deep -s - "$out"
```

- `install` is a shell script, run with `sh -e` once the download is verified
  against `sha256`. `$src` is the downloaded file, `$tmp` an empty scratch
  directory (the working directory) and `$out` a staging path beside the
  target that the script must create, as a file or a directory. On success
  `$out` is moved into place (the old target stays until then). A failing
  script, or one that leaves no `$out`, fails that entry and keeps the old
  target; other entries still run. Its output is shown only when it fails (or
  with `--verbose`).
- Only the inputs are tracked: state records `url`, `sha256`, the script text
  and the target's type (file or directory). The result is never hashed or
  read; plan, diff and deploy only `lstat` the target. The script runs again
  when `url` (unpinned), `sha256` or the script changes, when the target is
  missing, or on `deploy --update` without `sha256`. Edits inside the result
  are left alone. `mode` applies only to a file result, and only when given;
  otherwise the script's mode is kept.
- A target in state is owned. An untracked one is moved aside on first
  install (an install result is never adopted), as is a tracked one whose type
  changed. A dropped entry's target is removed, edited or not, unless its type
  changed.
- `restartUnits: [launchd:<label>]` works as in sops and templates: a fetch,
  update or replace (not a chmod) restarts that job; see "restartUnits" under
  launchd.

- A missing target is downloaded to a temp file beside it and renamed into
  place; parent directories are created. A file tools wrote and nobody changed
  is not downloaded again on a plain deploy; an edited one is moved aside and
  downloaded again. Without `sha256`, a changed `url` or
  `deploy --update` re-downloads it; with `sha256`, only a changed `sha256`
  does (a matching file is kept even if its `url` changes).
- With `sha256`, a download that does not match is not installed, and an
  untracked file that already matches is adopted without downloading.
- `keepUpdates: true` installs the file only when it is missing, for a file
  its app updates itself (a browser extension). An existing file is never
  replaced, also not on `--update`; delete it to get a fresh copy. Not with
  `install`.
- https only, redirects included; 60s network timeout. A failed download fails
  the deploy but not the other entries.
- Ownership of plain (non-`install`) entries follows `files:`: an untracked
  existing file, or one modified since tools wrote it, is moved aside and downloaded again (with `sha256`, an
  untracked file that already matches is adopted instead); a modified file is
  not removed, a dropped entry's file is removed, and removals wait while any
  entry is malformed.
- `tools diff` never touches the network or runs `install`: it shows
  `+ fetch <target> <- <url>` for missing files (with ` (install)` for a
  script), `~ fetch` for url/sha256/install changes,
  `~ replace <target> <- <url> (<reason>; old file moved aside to <target>.tools)`
  for untracked, edited or symlinked targets, and removals.

## Env

`env:` declares session environment variables and `PATH` entries, the
home-manager `home.sessionVariables` / `home.sessionPath` equivalent:

```yaml
env:
  vars:
    EDITOR: nvim
    HF_HOME: ${externalStoragePath}/.cache/huggingface
    UV_PYTHON_INSTALL_DIR: ~/.local/share/uv/python
  path:                           # prepended to PATH, first entry first
    - ~/.local/bin
  shells: [sh, fish, nu]          # default: all three
  dir: ~/.local/state/tools/env   # default
  launchd: false                  # macOS: also `launchctl setenv` each var
```

Deploy renders one snippet per shell into `dir`: `env.sh` (bash, zsh, dash),
`env.fish` and `env.nu`. Source it from the rc file:

```sh
# ~/.zshenv, ~/.bashrc, ~/.profile
[ -r ~/.local/state/tools/env/env.sh ] && . ~/.local/state/tools/env/env.sh
```

```fish
# ~/.config/fish/config.fish
test -r ~/.local/state/tools/env/env.fish; and source ~/.local/state/tools/env/env.fish
```

```nu
# config.nu; `source` is resolved at parse time, so the file must exist
source ~/.local/state/tools/env/env.nu
```

- Placeholders (`${var}`, `${env:NAME}`, `${sopsPath:NAME}`) resolve at load
  time as everywhere else. `${sops:NAME}` is a config error, and a value that
  looks like a secret (a PEM key, an `@VAR@` placeholder) is refused: the
  snippets are world-readable (0644) and every process inherits the values.
  Point at a file instead (`GH_TOKEN_FILE: ${sopsPath:gh-token}`).
- Values are written literally, quoted for each shell: `$HOME` stays `$HOME`.
  Only a leading `~` is expanded, at deploy time. Names are
  `[A-Za-z_][A-Za-z0-9_]*`; `PATH` is set through `path:`. Numbers become
  strings; booleans must be quoted. Control characters are rejected.
- `path:` entries must be absolute after `~` expansion and may not contain
  `:`. Sourcing moves each one to the front of `PATH` and drops duplicates, so
  re-sourcing (tmux, nested shells, macOS `path_helper`) never grows `PATH`.
- Deploy exports the same vars and `PATH` into its own process before any
  section runs, so `uv`, `npm` and the rest see them (e.g.
  `UV_PYTHON_INSTALL_DIR`). This happens whenever `env:` is valid, even under
  a `--scope` that excludes `env`; `tools diff` does not export.
- The snippets are tracked in state. Dropping a var rewrites them without it;
  dropping a shell from `shells:`, changing `dir:` or removing the section
  removes the files tools wrote, unless they were edited since (then they are
  released and left in place). Shells already running keep their environment
  until restarted. Any config error holds the whole section. A path another
  section (`files`, `templates`, `sops`) also claims is refused by both. A
  differing snippet tools did not write, or that was edited since, is moved
  aside first, as in Ownership.
- `launchd: true` (macOS) runs `launchctl setenv` for each var so GUI apps
  launched afterwards see it; `PATH` is not set this way. `launchctl` values
  do not survive logout or reboot: the diff compares against
  `launchctl getenv` and the next deploy sets them again. A var dropped from
  config (or `launchd: false`) is `unsetenv`-ed only while it still holds the
  value tools set. On other platforms the flag is a warning.

## Brew

macOS only. Keys (anything else is a config error and the whole section is
skipped):

```yaml
brew:
  taps: [user/homebrew-tap] # `user/homebrew-foo` == `user/foo`
  brews:
    - jq
    - user/tap/tool
    - name: forgejo # a mapping takes the name plus restartUnits
      restartUnits: [launchd:com.example.forgejo]
    - name: python # brews only: link true | overwrite, see below
      link: true
  casks: [kitty]
  masApps: { Pages: 409201541 } # name: App Store id, needs `mas`
  environment: { HOMEBREW_NO_ENV_HINTS: "1" }
  caskArgs: { no_quarantine: true } # adds --no-quarantine to cask installs
  trust:
    taps: [user/homebrew-tap] # `brew trust --tap`, Homebrew 6 tap trust
  onActivation:
    autoUpdate: false # false: HOMEBREW_NO_AUTO_UPDATE=1; true: unset it (metadata only)
    cleanup: zap # uninstall | zap; omit for ownership-only removal
```

`autoUpdate` only controls Homebrew's metadata refresh (`brew update`) before a
brew command; it never upgrades installed packages. Without `deploy --update`,
every brew command runs with `HOMEBREW_NO_INSTALL_UPGRADE=1`, so installing a
package does not upgrade one already installed. Homebrew still upgrades an
outdated dependency the new package requires, and then upgrades the installed
dependents of that dependency that are outdated and reinstalls those with broken
linkage, `--only` runs included; tracked brews whose version changed this way
owe their `restartUnits`. Not caught, so restart those units by hand: brews
outside an `--only` selection, dependents upgraded by `--only --update`, cask
installs, and a reinstall that keeps the same version. `environment` can
override this.
With `--update`, `brew upgrade` runs on the tracked formulae and casks and
`mas upgrade` on the tracked App Store apps.

A `brews` or `casks` item is a name, or a mapping with `name` and
`restartUnits` (see "restartUnits" under launchd); state, `--only`, cleanup and
ownership only ever use the name.

A `brews` mapping can also take `link`, like Brewfile `link:`: `true` or
`overwrite` (`brew link --overwrite`). Every deploy, after its removals (so an
old version it drops no longer owns the links), checks it with `brew info --json=v2 --formula` and links it when installed but
not linked (keg-only with `--force`, as `brew bundle` does). Use it for a formula that can arrive as a dependency while an older
version still owns its links, e.g. a new Python major and `bin/python3`.
`diff` shows the pending links.

A deploy runs brew twice: taps, installs and App Store apps first (before
everything that runs them: sops, git, node, uv, go, rust), removals, cleanup and
untaps after npm/uv/go/cargo, so a dropped runtime is still there while their
packages are removed.

Without `cleanup`, brew follows [State and ownership](#state-and-ownership):
deploy never queries live brew and removes only formulae, casks, taps, App Store
apps and trusted taps it recorded installing. Trusted taps it adds are untrusted
when dropped from config.

`onActivation.cleanup` is the explicit opt-in to remove what tools did **not**
install. On every deploy and diff it reads `brew leaves`, `brew tap`,
`brew info --json=v2 --installed` and, for configured packages not installed
yet, `brew deps` plus `brew info --cask` (cask requirements); then it also
removes:

- formulae in `brew leaves` that are neither in `brews` nor recorded in state
  (names, full names, aliases and old names all match; `mas` is kept while
  `masApps` is set or App Store apps are being removed);
- installed casks neither in `casks` nor recorded in state;
- dependency-only formulae nothing remaining needs (listed and removed
  explicitly instead of `brew autoremove`);
- taps neither in `taps`, `trust.taps` nor recorded in state that no remaining
  installed package comes from. `homebrew/core`, `homebrew/cask` and
  `homebrew/bundle` are never untapped (`homebrew/core` not even when dropped
  from `taps`; it is just forgotten from state).

Nothing a remaining formula or cask, or a pending install, depends on (runtime
formula deps, cask `depends_on` formulae and casks) is targeted. Removals run
one package per command with `HOMEBREW_NO_AUTOREMOVE=1`, casks then formulae,
dependents before their dependencies; taps go last. A refused removal fails the
deploy but does not block the rest. Without `cleanup`, owned removals stay one
`brew uninstall` batch followed by `brew autoremove`.

While a configured tap (in `taps`, or of a fully-qualified package) is not
tapped yet, its packages' dependencies can't be resolved, so cleanup is
deferred: diff shows `? cleanup deferred until tapped: ...` and the deploy that
adds the tap removes nothing extra; the next one does. A deferred or failed
cleanup still runs owned removals the way it does without `cleanup`.

`zap` additionally passes `--zap` to every cask uninstall, owned ones included,
deleting the app's preferences, caches and support files. App Store apps are
never removed by cleanup, only by ownership. Each such removal shows in
`tools diff` with `(not installed by tools)`. If brew cannot be queried, only
the cleanup removals are skipped (deploy reports failure) and diff shows
`? cannot plan cleanup`.

### Differences from nix-config

| Option                                                            | nix-darwin `homebrew`          | tools                                  |
| ----------------------------------------------------------------- | ------------------------------ | -------------------------------------- |
| no `cleanup`                                                      | `none`: never removes anything | removes what tools recorded installing |
| `cleanup: none`                                                   | accepted                       | config error; omit the key instead     |
| `autoUpdate` default                                              | `false`                        | brew's own default (auto-update on)    |
| `trust.taps` (nix-homebrew)                                       | never untrusted                | untrusted when dropped                 |
| `onActivation.upgrade`                                            | upgrades outdated packages     | `deploy --update` (tracked only)       |
| per-entry args, `global.*`, `extraConfig`, pinned taps            | supported                      | not supported                          |
## launchd

`agents` (user domain, `gui/<uid>`) and `daemons` (system domain). macOS only.
Agents mirror nix-config's home `local.launchd`, daemons its darwin one; see the differences below.
`tools deploy` manages agents; `sudo tools deploy` manages daemons as root, then agents
as the user (see "Running with sudo").

```yaml
launchd:
  labelPrefix: com.example # label = <labelPrefix>.<name> unless `label:` is set
  agents:
    notes-sync:
      command: notes-sync --watch
  daemons:
    caddy:
      waitForSecrets: true
      waitForPaths: [/Volumes/External]
      dataDir: /var/lib/caddy
      command: /opt/homebrew/bin/caddy run --config /var/lib/caddy/Caddyfile
      restartOn: [/var/lib/caddy/Caddyfile]
```

| Option | Default | Notes |
| --- | --- | --- |
| `command` / `programArguments` | — | exactly one; wrapper ends `exec <command>` (as nix) or `exec "$@"` |
| `waitForSecrets` | false | wait until `<sops.secretsDir>/.tools-rendered` exists (only the first render: the marker and secrets persist across reboots, so jobs start at boot on the last rendered secrets), for agents and daemons alike (tools' sops is user-scope; a daemon's `user` must be able to reach that dir); a config error when the sops section is invalid or declares no secrets |
| `waitForPath` / `waitForPaths` | — | wait until each path exists |
| `waitForMounts` | — | wait until each path is a mount point (its device differs from its parent's), so a leftover `/Volumes/<name>` directory does not pass |
| `dataDir`, `extraDirs` | — | `mkdir -p` at start; `extraDirs` also takes `{path, mode, owner, group}` (root daemons only) |
| `preStart` | — | shell run before the command |
| `keepAlive` | true | bool or `{successfulExit, crashed, pathState, ...}` |
| `runAtLoad` / `throttleInterval` | true / 10 | |
| `logDir` | `/tmp/agents/log/launchd` (agents), `/tmp/log/launchd` (daemons) | logs `<name>.log`, `<name>.error.log`; `stdoutPath`/`stderrPath` override; also settable for the whole section (`launchd.logDir`), a service's own `logDir` wins |
| `user` / `group` | — | daemons only; or `extraServiceConfig.UserName/GroupName`, not both |
| `bash` (section) | `/bin/bash` | shell that runs the wrapper; for daemons every path component (symlinks too) and the target must be root-owned, not group/world-writable; the plist gets the resolved target |
| `restartOn` | — | files hashed into state; a change (or a file appearing) runs `kickstart -k`; an unreadable file is logged and not tracked; for sops/templates/fetch files use their `restartUnits` (see below) |
| `restartOnChange` | true | false: write a changed plist but leave the running job |
| `disabled` | false | keep the plist, `launchctl disable` and boot out |
| `secrets` | false | plist `0600`, diff suppressed |
| `environment`, `workingDirectory`, `processType`, `nice`, `startInterval`, `startCalendarInterval`, `extraServiceConfig` | — | plist keys |

Behaviour:

- Wrapper, always (also for `programArguments`), as nix: `set -e`, `PATH=/bin:/usr/bin:$PATH`, `mkdir -p` + `chmod 755` logDir (not for daemons with a `user`), waits, dirs, `preStart`, `exec`.
- A section-level error (e.g. a bad `logDir`) holds every create, update and removal.
- A job whose program (an absolute first word of `command`, or `programArguments[0]`) does not exist is skipped with a warning and not started, e.g. when its package failed to install; it is created on the deploy after it appears. Not judged for a job with `preStart` or a first word the shell expands (`$`, backticks), nor while a `waitForPaths` entry or the program's volume is missing.
- The old `launchd.services`, `launchd.sudo` and per-job `domain` keys are config errors naming their replacement.
- The same label under `agents` and `daemons` is a config error.
- A label loaded from another plist is never booted out: a conflict error on create, forgotten with a warning on removal.
- Plists are compared parsed; a change is written atomically, then `bootout` + `bootstrap`. A job that isn't loaded gets loaded.
- Agent logs are pre-created by tools. Every daemon gets its missing `logDir` created as root, one root-only directory per component; with a user also `touch -h` and `chown -h user:group` (group default `staff`). Symlinked log paths are skipped.
- A missing `workingDirectory` is created at deploy, since launchd enters it before the wrapper runs: agents as the user; daemons as root only inside an existing `/var/lib` or `/Library/Application Support`, one root-only directory per component, with no symlink below that root. Otherwise a job that will be started is skipped (`! skip` in `tools diff`) until you create the directory; `disabled: true` still disables and unloads it.
- Paths only the wrapper uses (`waitForPath(s)`, `waitForMounts`, `dataDir`, `extraDirs`) keep `$NAME`/`${NAME}` for the job's shell to expand at runtime, as nix-config does; `~` is your home for agents and the job's `$HOME` for daemons. Other path options (`workingDirectory`, `logDir`, `stdoutPath`/`stderrPath`, `restartOn`, `keepAlive.pathState`) are read by launchd or tools from the plist or at deploy, so their `$VARS`/`~` expand at deploy from your environment; for a daemon running as another user (root included) they are rejected.
- `extraDirs` `mode`/`owner`/`group` are rejected unless the job is a root daemon: the wrapper's `chmod`/`chown` would fail under `set -e` and crash-loop the job.
- `disabled` is compared with launchd's live override (`print-disabled`), so changes made outside tools are corrected.
- Daemon log paths must be absolute, normalized, without `..`, under `/var/log` or the default `/tmp/log/launchd`. As root, a daemon's log dir (and each log file's parent) must not be a symlink, and every existing component must be root-owned and not group/world-writable, except a root-owned sticky ancestor such as `/tmp`, checked at plan and again at apply; missing components are created one `mkdir` at a time and each must come out a root-only directory. A failing daemon is not written or loaded; if it is `disabled: true`, it is still disabled and booted out (plist and logs left untouched).
- State records only steps that succeeded; a failed activation shows as `retry` in `tools diff`.
- `tools diff` lists every change deploy would make to tracked jobs: creates, updates, adoptions, loads, restarts, removals, and removals held by a config error (`! held: remove ...`).
- `launchd:`, `launchd.agents` or `launchd.daemons` that is not a mapping (e.g. `[]`, `false`) is a config error that holds every change; only an absent key means "no jobs" (a null one is a config error, see [Config](#config)).
- `tools status` shows one row per domain and label (configured agents and daemons, plus what this run's state tracks).
- Each domain has its own state (root's for daemons, the user's for agents): moving a job from `agents` to `daemons` is created as root and then removed from the user domain by the same `sudo tools deploy`.
- A plist tools didn't write is never replaced (an identical one is adopted) and never removed.
- Removal re-reads the plist and stops if it changed since tools wrote it; a disabled label is re-enabled first.
- An unreadable plist or a malformed state entry for a configured job holds that job and fails the deploy, with a fix hint.
- As root every daemon change is a fixed command run directly (`install`, `launchctl`, `rm`, log `mkdir`/`touch`/`chown`) on paths derived from the label or the checked logDir; tools never calls sudo.
- Daemon logs default to nix-config's `/tmp/log/launchd`. Inside sticky `/tmp`, a root-owned `log` and `log/launchd` can't be renamed or replaced by a local user, so the check above holds at deploy. `/tmp` is emptied at boot, though: root daemons' wrappers recreate it as root (daemons with a `user` skip the wrapper's `mkdir`), but a local user who creates `/tmp/log` first owns it, and `sudo tools deploy` then refuses those daemons until it is removed by hand. For a dir that must stay root-only across reboots, set `logDir` under `/var/log`.
- A missing daemon `workingDirectory` is created the same root-only way.

### restartUnits

`sops`/`templates`/`fetch` entries, user `files:` entries, `uv`/`go`/`cargo`/`npm`/`bun` packages and `brew` formulae and casks name the jobs that read or run them, as sops-nix's `restartUnits`:

```yaml
templates:
  forgejo-app-ini:
    path: ~/.local/state/tools/secrets/rendered/forgejo-app.ini
    content: { ... }
    restartUnits: [launchd:com.example.forgejo]
```

- A create, update or replace of the file (not a chmod) records the label as owed in the user's state; the launchd section then pays it. Content is compared in memory, so no hash of a secret is stored.
- `uv`/`go` packages owe it after each successful `uv tool install`/`go install` (a new package, a changed version, source or commit, and with `--update` a reinstall of an unpinned go package) and each successful `uv tool upgrade` under `--update`; neither tells whether the upgrade changed anything, so an unpinned package restarts its jobs on every `--update`, except a `uv` git source already at its source's commit, which is not upgraded (see `--update` above). `tools diff` shows the units under each `+ install`/`~ update` row as `notify: <unit>`.
- `cargo` packages owe it after each successful `cargo install` and `npm`/`bun` packages after a successful `npm install -g`/`bun install -g` batch (a new package, a changed version, source or commit, and with `--update` a reinstall of an unpinned package, so those restart their jobs on every `--update`); a failed batch owes nothing. `tools diff` shows the units under each `+ install`/`~ update` row as `notify: <unit>`.

```yaml
uv:
  packages:
    battery-monitoring:
      source: git+https://example.com/tools#subdirectory=packages/battery-monitoring
      restartUnits: [launchd:com.example.battery-monitoring-serve]
```
- `brew` formulae and casks owe it when a `brew install` puts them on the machine (after a failed batch, only the ones `brew list` shows landed) and, with `--update`, when `brew upgrade` changed their installed version (`brew list --versions` before and after; if either query fails, they owe it anyway). An unchanged package, or one that only gained `restartUnits`, owes nothing. `tools diff` shows the units under each `+ install` row as `notify: <unit>`.
- Agents: a loaded job is restarted with `kickstart -k`; one this run created, updated, loaded or re-enabled already started with the new file; a disabled one has nothing to restart. A failed kickstart, or a job held by an error, stays owed for the next deploy.
- Daemons: sops, templates, fetch, user files and packages (brew included) are user-scope, so they change during the user phase of `sudo tools deploy`. The user phase hands the labels to root, which kickstarts each one after the root phase, only if it is a configured, enabled daemon whose plist tools wrote and loaded, then clears the ones it handled from the user's state (a failed kickstart stays owed). A plain `tools deploy` keeps them owed and says so; `tools diff` lists them as `~ restart system/<label> (...; under sudo tools deploy)`.
- A label no configured job has is dropped with a warning (not while the launchd section has errors, or under `--only`).
- Prefer this to `restartOn` for files sops/templates/fetch/files write and for package binaries: a daemon's `restartOn` keeps a hash of secret content in state.

### Differences from nix-config

| Option | nix-config | tools | Why |
| --- | --- | --- | --- |
| domain | daemons only | `agents` (user) and `daemons` (system) | tools also manages agents; put jobs under `daemons` when migrating |
| label | `com.ivankovnatsky.<name>` | `labelPrefix` required | no personal default in a public tool |
| `enable` | per service, default false | listing a service enables it | YAML list is the switch |
| `waitForPath` | one path | also `waitForPaths` list | several secrets/volumes |
| `waitForSecrets` | `/run/secrets` (daemons), `~/.config/sops-nix/secrets` (agents) | `<sops.secretsDir>/.tools-rendered` for both | tools renders in place; deploy writes the marker once sops and templates rendered completely (`sops` and `templates` in scope, no `--only`; or with `launchd` in scope when state shows every secret and template written and present), as sops-nix switches `/run/secrets` after rendering |
| `waitForMounts` | — | waits for a mount point | `waitForPath` passes on a leftover empty mount dir |
| bash | `pkgs.bash` | `/bin/bash`, or `bash:` | stable path; root-owned for daemons |
| logDir `chmod 755` | can fail and kill the job | only when the job owns the dir and it is not a symlink | avoids a crash loop and root following a planted symlink |
| extraServiceConfig | can override anything | log paths checked; `Label`/`Program*` reserved | log-path safety |
| ownership | nix-darwin owns all plists | state; never touches foreign plists | safe migration |
| errors | eval fails | bad entry holds removals, deploy fails | partial apply stays honest |
| privilege | activation runs as root | daemons only via `sudo tools deploy`; root never writes in user space | same model as `darwin-rebuild` |
| extras | — | `restartOn`, `restartOnChange`, `disabled`, `secrets`, `tools diff` | |
| tools-only options | — | `programArguments`, `keepAlive` mapping, `stdoutPath`/`stderrPath`, `user`/`group`, `workingDirectory`, `processType`, `nice`, `startInterval`, `startCalendarInterval`, `extraDirs` mode/owner/group, numeric `environment` values (made strings) | plain plist keys or conveniences |
| foreign loaded label | n/a | never booted out (create or removal) | ownership |
| daemon logDir | `/tmp/log/launchd`; `mkdir`/`touch`/`chown` only with `UserName` | same default; root-owned, non-symlink dirs checked at plan and apply; `mkdir` for every daemon; `touch -h`/`chown -h` with a user | launchd opens logs as root before the wrapper |
| `workingDirectory` | not created | created at deploy (daemons only under the allowed roots) | launchd `chdir`s before the wrapper |
| section `logDir` | none (per service only) | `launchd.logDir` sets every job's default | one place for a log root |
| `$VARS`/`~` in plist and deploy-time paths | left literal in the plist | expanded at deploy; rejected for daemons running as another user | launchd never expands them; deploy-time expansion would use your env, not the job's |
| `~` in wrapper paths | literal (not expanded inside quotes) | your home (agents), job's `$HOME` (daemons) | |
| `extraDirs` mode/owner/group | not supported | root daemons only | non-root `chown` fails under `set -e` |
| disabled override | not managed | compared with live `print-disabled` | outside changes corrected |

## systemd

System units (`system`, `/etc/systemd/system`, managed by `sudo tools deploy`) and user units (`user`, `~/.config/systemd/user` or `$XDG_CONFIG_HOME/systemd/user`, managed by `tools deploy`). Linux hosts booted with systemd only (`/run/systemd/system`); elsewhere the section is skipped.

```yaml
systemd:
  system:
    caddy.service: # a packaged unit, changed by a drop-in
      dropIn: { Service: { LogsDirectory: caddy, Restart: on-failure } }
      enable: true
      restartOn: [/etc/caddy/Caddyfile]
      reload: true
    backup.service:
      unit: { Service: { Type: oneshot, ExecStart: /usr/local/bin/backup } }
    backup.timer:
      unit: { Timer: { OnCalendar: daily }, Install: { WantedBy: timers.target } }
      enable: true
    sleep.target: { mask: true }
  user:
    sync.service:
      unit: |
        [Service]
        ExecStart=%h/.local/bin/sync --watch
```

| Option | Default | Notes |
| --- | --- | --- |
| `unit` | — | the whole unit file at `<dir>/<name>`: a mapping of section -> key -> value, or unit-file text |
| `dropIn` | — | `<dir>/<name>.d/tools.conf`, same forms; for units a package ships |
| `enable` | false | `systemctl enable --now`; false (or the entry dropped) runs `disable --now`, only when tools enabled it |
| `mask` | false | `systemctl mask`; unmasked when dropped, only when tools masked it; no other keys |
| `restartOn` | — | files hashed into state; a change restarts the running unit (`.service`, `.socket`, `.timer` only) |
| `reload` | false | restartOn and restartUnits changes use `try-reload-or-restart` instead of `try-restart` |

Behaviour:

- Values: a list repeats the key (`ExecStart: ["", /bin/x]` resets, then sets), booleans become `true`/`false`. YAML reads `0077` as a number, so an integer `UMask` or `*Mode` value is a config error: quote it.
- Order per scope: verify, stop removed units (and running ones whose own unit file goes), `disable --now`, unmask, write and trash files, one `daemon-reload` (also when systemd reports `NeedDaemonReload`), mask, `reenable`, `enable --now` and restarts (sockets first), socket groups, `reset-failed` for trashed units.
- Sockets: the service a socket starts is systemd's (`systemctl show -p Triggers`), unless the deploy changes `Service=` or `Accept=` in the files systemd loads (the unit file, its template's, and all their drop-ins): then the value those files set afterwards, with `%i`/`%n`/`%N`/`%p`/`%j` expanded (`<name>.service` when none does). The files are read in systemd's search order, from `*.control`, transient and `generator.early` down to `generator.late`, with the template's, dash-prefix (`foo-.socket.d`) and `socket.d` drop-ins; a drop-in linked to `/dev/null` hides lower ones of its name. When `Service=` changes, tools stops the old service, which may still hold the listener, before restarting or enabling the socket, and starts it again afterwards when it is enabled (by the config or on its own in systemd); a service that is not enabled stays stopped. When a socket or its running service changes, tools stops the service, restarts its running sockets, then starts the service (systemd refuses to start a socket while its service runs); a socket newly enabled while its service runs is started the same way. If the service does not start again, the next deploy repeats the group, even when the service is not configured. `Accept=yes` sockets restart alone.
- Template units (`foo@.service`) take only `unit` and `dropIn`; enable or restart their instances by name.
- A written, changed or removed unit file or drop-in restarts the unit with `try-restart` (running units only); a unit enabled and started in the same run is not restarted again. `enable: true` on a unit `enable` can't change (static, indirect, generated, alias) does nothing.
- A file tools did not write is never replaced (an identical one is adopted; a file tools wrote that already holds the new content stays tools') and never removed. A removed file is trashed only while it still matches what tools wrote; an edited one is left and forgotten. Vendor units are never touched: use `dropIn`.
- Removal: `disable --now` (tools enabled it) or `stop` (tools wrote its unit file and no other file of that name sits below it), then trash, then `reset-failed`. When only tools' override or drop-in goes and a packaged unit remains (`/usr/lib/systemd`, `/run/systemd`, ...), the running unit is restarted onto it instead of stopped. An enabled unit whose package is gone is just forgotten.
- A unit already enabled or masked before tools is never disabled or unmasked by tools.
- A failed step marks the unit `pending`; the next deploy retries `enable --now` (also when it linked the unit but the start failed) or the restart (`restart` when the unit is now failed). A template's unit file change restarts only instances without a unit file of their own; its drop-in restarts all of them.
- A changed `[Install]` section of a unit tools enabled runs `systemctl reenable`, so its links follow.
- A symlinked `<name>.d` directory is refused.
- A config error anywhere in the section holds every change, removals included.
- Validated before writing: each unit whose file or drop-in changes is checked with `systemd-analyze verify`, its new files in a temp dir searched first (`SYSTEMD_UNIT_PATH`). A failure holds every change in that scope and keeps the old files; without `systemd-analyze` nothing is written. Template units (`foo@.service`) are not verified.
- Protected units (sshd, getty/autovt, resolved, NetworkManager, wpa_supplicant, tailscaled, dbus, logind, journald, udevd, user-sessions, sddm and the core targets) are never masked, stopped or disabled, even when tools wrote their unit file: dropping them only forgets them, with a warning. Their files are still updated, removed and restarted onto. A protected socket, or a socket whose running service is protected (e.g. `dbus.socket`), is not restarted, and when newly enabled it is only linked (no `--now`): its change takes effect after reboot, with a notice.
- An identical file found in place is adopted and, on removal, left where it was (forgotten, not trashed).
- As the user, `systemctl --user` gets `XDG_RUNTIME_DIR=/run/user/<uid>` when unset; without that directory (no session and no linger) user units fail with a hint. State records the unit directory; if it changes (`XDG_CONFIG_HOME`), user units are held until it is set back or the state is fixed. User timers that must run without a login need `loginctl enable-linger`.
- restartUnits: `systemd-user:<unit>` is restarted by the user run (also when a system `files:` entry owes it); `systemd:<unit>` (from user sections or system `files:`) by the root phase of `sudo tools deploy` (a plain `tools deploy` keeps it owed and says so). Units not running are settled without a restart; a name no configured unit has is dropped.
- `tools diff` lists each create, update (with the diff), adopt, stop, removal, (un)mask, enable, disable and restart.

## Defaults

`defaults:` reconciles macOS preference keys (skipped with a log line on other
platforms):

```yaml
defaults:
  user:                              # defaults write <domain> ...
    NSGlobalDomain:
      AppleKeyboardUIMode: 3
    com.apple.dock:
      autohide-delay: 1000.0         # float -> <real>; 1000 would be <integer>
    com.apple.HIToolbox:
      AppleEnabledInputSources:      # arrays and nested dicts are fine
        - InputSourceKind: Keyboard Layout
          KeyboardLayout ID: 252
    ~/Library/Preferences/ByHost/com.apple.controlcenter:  # same file as nix-darwin
      Weather: 2
  currentHost:                       # defaults -currentHost (<domain>.<UUID>.plist)
    com.example.app:
      k: 1
  system:                            # root only: sudo tools deploy --scope defaults
    /Library/Preferences/com.example.app:
      Enabled: true
  restart:                           # killall after a change in that domain
    com.apple.dock: Dock
    com.apple.finder: [Finder]
```

- Values are typed XML plists, compared type-strictly; equal keys are not
  rewritten. A key set to `null` is unmanaged (as in nix-darwin).
- One plist is one domain: `~/Library/Preferences/<name>` is `<name>`, `-g` and
  `.GlobalPreferences` (any case on case-insensitive volumes) are
  `NSGlobalDomain`, other paths resolve symlinks and on-disk case (folded on
  case-insensitive volumes); a bare name is its file in
  `~/Library/Preferences`. Two spellings of the same plist in one scope are a
  config error. `defaults` is always given the declared spelling; the resolved
  form only identifies the plist in config, state and `restart`, so a
  `restart` entry applies to every spelling of its plist. Identity is per
  scope: a currentHost bare name is its `ByHost` file, a currentHost path is
  `<path>.<UUID>`. A path whose symlink now leads to another plist is a new
  resource: the old plist is restored or deleted, the new one gets its own
  prior.
- `system` keys are written only by root (`sudo tools deploy --scope defaults`),
  which in turn never writes `user`/`currentHost` keys. As the user, `deploy`
  skips them with a note and `diff` previews them read-only; an unreadable
  plist is reported, never escalated. Runs under sudo and as your user keep
  separate state. Under sudo, `<domain>.plist` must not be a symlink and every
  existing ancestor must be root-owned and not group/world-writable (checked
  at plan and again before each write); otherwise that domain is an error.
- `restart` processes are killed once, after `dock:` too, only if a key in
  that domain changed.
- Any config error holds the whole section: no writes, restores or restarts.
- `persistent-apps`/`persistent-others` belong to `dock:`.
- After a run that changed `user` or `currentHost` keys, `activateSettings -u`
  runs once so running apps pick up the new values (`diff` lists it).

## Dock

`dock:` sets the Dock layout, like nix-config's dockutil module:

```yaml
dock:
  apps:                              # persistent-apps, in order
    - /System/Applications/Mail.app
    - spacer                         # also small-spacer, flexible-spacer
    - {spacer: small}
    - /Applications/Safari.app
  others:                            # persistent-others
    - path: ~/Downloads
      view: grid                     # auto | fan | grid | list
      display: stack                 # stack | folder
      sort: dateadded                # name | dateadded | datemodified | datecreated | kind
    - {url: "https://example.com", label: Example}
  restart: false                     # default, as dockutil --no-restart
```

- Only declared sections are managed; `apps: []` empties one, a bare `apps:`
  is a config error that holds the Dock. Comparison is by resolved path,
  spacer kind and the folder options you set. Tiles, folder defaults (auto, folder, date modified) and
  `/Applications` path resolution follow dockutil.
- A missing app keeps its live tile; a section with no existing paths is left
  untouched.

### Removal from config

Prior values are recorded on first write; `written` is saved before every
write and `confirmed` after it lands, so a crash always lands in one of these
rows:

| Live value on removal | Action |
| --- | --- |
| equals prior | forget |
| equals `written` or `confirmed`, prior recorded | restore prior (retried next deploy if it fails) |
| equals `written` or `confirmed`, no prior (unset before tools) | `defaults delete` the key or Dock section (retried next deploy if it fails) |
| anything else (changed or deleted by hand) | leave as is, forget |

Inside declared sections, `diff` lists every change deploy makes: keys
written, restored or deleted, and Dock tiles added, changed or removed
(including tiles added by hand).

### Differences from nix-config

| | nix-config | tools |
| --- | --- | --- |
| Writes | every key, every activation | only differing keys |
| Restart | nix-darwin `killall Dock` (wrapped to a no-op); dockutil `--no-restart` | none unless `restart` |
| Dock sections | both rebuilt from scratch | only declared sections |
| Missing app | dropped from Dock | live tile kept |
| Folder option change | not detected | rewrites the section |
| Removal | value left as is | restored or deleted (table above) |
| Config error | eval fails | section held |
| `diff` | none | per key, restarts listed once |

## settingsctl

`settingsctl:` drives settingsctl (`settings`, from `packages/settingsctl`) on
macOS only. Every command runs as `settings --no-state ...`, so settingsctl
neither reads nor writes `~/.local/state/settings`; what tools granted is
recorded only in `state.json` under `settingsctl`. As the user, `settings` runs
with `HOME` from the passwd entry and without `SUDO_*` variables. Every other
key is read first and set only when it differs; `diff` shows the commands
deploy would run and the current values.

```yaml
settingsctl:
  path: ~/.local/bin/settings                 # optional, see below
  fullDiskAccess: [kitty, Terminal]           # settings fulldiskaccess --enable / revoke
  accessibility: [Hammerspoon, kitty]         # settings accessibility enable / revoke
  loginItems: [Hammerspoon, LosslessSwitcher] # settings login add / remove
  appearanceInit: true    # settings appearance --init, once
  scalingInit: true       # settings scaling --init, while pending
  locationInit: true      # settings location --init, while off
  defaultBrowser: firefox # settings defaultbrowser set; macOS asks to confirm
  # root only: sudo tools deploy
  hostName: my-mac        # settings hostname set --host-name
  localHostName: my-mac   # ... --local-host-name (Bonjour)
  computerName: My Mac    # ... --computer-name
  timeZone: Europe/Helsinki   # settings timezone set
  # timeZoneFile: ${sopsPath:time-zone} # or: read the zone from a file
  sleep: { computer: never, display: 10, disk: never } # settings sleep set (pmset -a)
  remoteLogin: true       # settings remotelogin set on|off
```

- Reads use `settings <cmd> get --json`. A time zone linked to the declared
  one in tzdata is not drift, since automatic
  time zone may pick either. `timeZoneFile` reads the zone name from a file,
  such as a sops secret, instead of `timeZone` (setting both is an error). A
  missing file or one without a zone name leaves the time zone alone and fails
  that deploy. The zone itself still shows in diff and deploy output and in
  tools' records. Remote Login is on when `com.openssh.sshd` is
  enabled and loaded, off when it is neither.
- Host settings run in the sudo phase; root never runs the other keys. Without
  sudo, `deploy` and `diff` read them and print a note pointing at
  `sudo tools deploy --scope settingsctl`.
- Finding `settings`: `path` when set. Otherwise the user looks on `PATH`, then
  in `paths.uvBin`; root never uses its own `PATH` and looks in `paths.uvBin`,
  `~/.local/bin`, `/opt/homebrew/bin` and `/opt/homebrew/sbin` of the invoking
  user, failing when none has it. On a fresh machine run
  `tools deploy` once without sudo so `uv` installs it. Root then runs a
  binary the user can replace, as with any other command in this config.
- `appearanceInit` switches to dark mode once; tools records
  `appearanceInit: true` in `state.json` and later toggles are yours. Dropping
  the key forgets the record, so adding it back initialises again.
- `scalingInit` runs `settings scaling --init` (sets the built-in display to
  the model's mode) while `settings scaling --status --json` reports it
  pending; `initPending` is null when `--init` would skip for another reason
  (no built-in display read, unknown model). Once the status shows it done,
  `scalingInit: true` is recorded in `state.json`; an unknown status (also a
  `settings` too old for `--json`) then skips it, and runs it on every deploy
  while nothing is recorded. A run the status does not confirm drops the
  record. `deploy --update` runs it despite the record. Dropping the key
  forgets the record.
- `locationInit` runs `settings location --init`, which only reports, on every
  deploy while Location Services is off.
- `defaultbrowser` names no current browser for some apps (Chrome, seen
  2026-12). Then `defaultBrowser` is skipped when `settingsctl.previous`
  records tools wrote the declared browser and no read ever named it
  (`named: true` once one did, so an unnamed read after that is drift). A
  read naming another browser still sets it, a failed set drops the record,
  and `deploy --update` sets it again. Removing the key then restores the
  prior browser. A declined macOS prompt cannot be seen: `deploy --update`
  asks again.
- Lists are additive plus revoke. A privacy list with names not yet recorded
  reads the pane (`settings <pane> list --json`) and enables the configured
  names that are not on; fully recorded lists skip the pane. Login items are
  read with `settings login list --json` on every run and missing ones added with
  `settings login add`. A name matches any login item with that name; an app
  path matches only an item at that path, and a same-name item elsewhere (say a
  stale copy in `~/Applications/Home Manager Apps`) is removed first with
  `settings login remove <its path>`. A `settings` too old for `--json` lists
  names only, so paths match by name. A recorded name dropped from its list, or whose key or
  the whole section goes (`[]` counts as gone), is revoked: `settings
  fulldiskaccess revoke` turns it off, `settings accessibility revoke` removes
  it from the pane, `settings login remove` deletes the login item. Entries
  tools never recorded (added by hand) are never touched.
- settingsctl exits non-zero, failing the deploy, when the pane cannot be read
  or a listed app is missing or stays off. tools then reads the live list again
  and records what it shows granted; when that read fails, failed revokes stay
  recorded and failed applies record their targets. Apps not yet in a pane are
  added once by hand: `settings accessibility enable "NEW" --add-missing`
  (needs authentication).
- Without `settings` on the machine, `diff` reports it whenever a user key is
  declared, since deploy fails then. While records remain (even with the
  section removed) a missing `settings` fails the section and keeps them all
  (`!` in diff): keep it installed, and any `path:` it was found by, until
  the removal has run.
- Scalar keys (`hostName`, `localHostName`, `computerName`, `timeZone`, each
  `sleep` timer, `remoteLogin`, `defaultBrowser`) work like `defaults`: the
  first set records the value before it under `settingsctl.previous` (root's
  records under `system` for the host keys). When the key leaves config, that
  value is set again if the setting still holds what tools wrote. The record is
  forgotten when the setting already holds the prior value, was changed by
  hand, or the prior value cannot be set with `settings`: an unset host name,
  sleep timers that differed per power source, Remote Login that was half on,
  an uninstalled browser, a zone `settings` no longer knows. Remote Login is
  never turned off on restore, since that could cut off SSH: it stays on and
  the warning says how to turn it off by hand. A default browser restore is
  tried once (macOS asks to confirm it). A restore that fails fails that
  deploy once and is forgotten with a warning; a failed read keeps the record
  for the next deploy. Host name keys
  are restored one by one, so some may come back while others are forgotten.
  Keys tools set before it recorded prior values are no longer managed once
  they leave config and stay as they are. Host keys are restored only by
  `sudo tools deploy`; a plain `tools deploy` or `diff` says when some wait.
- Any config error holds the section.

## users

`users:` checks the uid and sets the login shell of macOS accounts, and creates
and deletes accounts it is asked to own. tools never renumbers accounts.

```yaml
users:
  jane:
    uid: 502                       # checked only
    shell: /opt/homebrew/bin/fish  # dscl . -create /Users/jane UserShell ...
  guest:
    uid: 600                       # required with create; 501 or higher
    shell: /bin/zsh                # required for every user
    create: true                   # create when missing
    trashHome: false               # on deletion rename /Users/guest to /Users/.guest.trash-TIME
```

- `shell` is required for every user; a user without it is a config error.
- Runs in the sudo phase, after system `files` (which may write `/etc/shells`).
  Without sudo, `deploy` and `diff` read the accounts and print a note pointing
  at `sudo tools deploy --scope users`.
- A uid that differs is reported and that user is skipped, shell included. A
  missing user without `create: true` fails the section.
- Only local accounts (`dscl .`) are changed; a user found only in another
  directory node fails the section.
- The shell must be listed in `/etc/shells` and be executable by that user, or
  the section fails and the shell is left as is. A shell not installed yet
  (brew runs in the user phase) is reported and skipped.
- `diff` checks the current `/etc/shells`, not one the same run's `files`
  section is about to write.
- `create: true` creates a missing account with `dscl .`: the given uid,
  primary group staff (20), `shell` (must be in `/etc/shells`) and home
  `/Users/NAME` made by `createhomedir`. It has no password (`Password *`,
  login disabled); tools never handles passwords, so set one yourself (`sudo passwd NAME`) if it should log in. Creation is
  refused, and the section fails, when the name or uid is taken or
  `/Users/NAME` already exists.
- Created accounts are recorded in root's state. Once one leaves config it is
  deleted with `dscl . -delete`; its home is kept unless `trashHome: true` was
  deployed while the entry was still in config. Then the home, if it is a
  directory owned by that uid in a `/Users` only root can write, is renamed in
  place to `/Users/.NAME.trash-YYYYMMDD-HHMMSS` (never deleted; refused if that
  path exists), made root-only (`root:wheel`, 0700, ACL cleared) so an account reusing the
  uid can't read it, and deploy prints a warning to delete it by hand. A recorded account whose uid changed, or that
  is no longer local, is reported and kept; one already gone is forgotten.
- Never deleted: accounts tools did not create, root, uid 0, uids below 501, the
  current user and `SUDO_USER`. Any other user that leaves config is left as is.
  Any config error holds the section.

### users on Linux

On Linux (not NixOS, whose activation owns accounts) the same section takes
`uid`, `shell`, `create`, `home`, `groups`, `linger`, `system` and
`createHome`; `trashHome` is an error there, and `system`/`createHome` are
errors on macOS.

```yaml
users:
  jane:
    uid: 1000
    shell: /usr/bin/fish       # usermod -s
    groups: [wheel, video]     # supplementary; gpasswd -a
    linger: true               # loginctl enable-linger
  guest:
    uid: 1001                  # required with create; 1000 or higher
    shell: /bin/bash
    create: true               # useradd -m -U, no password
    home: /home/guest          # create only; default /home/NAME
  immich:
    uid: 950                   # system users: 1 to 999
    shell: /usr/bin/nologin    # set explicitly; not checked against /etc/shells
    create: true               # useradd --system -U -M
    system: true
    home: /var/lib/immich      # written to passwd only
    # createHome: true         # make the home like a normal user's (useradd -m)
```

- `system: true` marks a service account, kept here with every other user.
  It needs `create: true` and is made with `useradd --system` and the given uid
  (below 1000), and created, recorded and deleted like other created
  accounts (retired uid, sessions check, `userdel` without `-r`). Its home is
  only written to passwd unless `createHome: true`, which applies the normal
  home rules and `-m`. Once tools has created it, its shell skips the
  `/etc/shells` check but must exist. App data folders are not part of this: write them as
  `/etc/tmpfiles.d` files with `files`.
- A system user is never an admin: `groups` may not list `wheel`, and an
  account tools' state records as a created system user never counts as a
  `wheel` member for the lockout guards, nor is protected by them. Every
  other account counts, whatever its uid.
- Groups and linger tools set are recorded in root's state and undone when
  they leave config (or the user does); `linger: false` disables linger either
  way. Memberships and linger set by hand stay. A missing group fails
  `deploy`; `diff` only warns.
- A created account that leaves config is deleted with `userdel` without `-r`;
  a lingering one gets `loginctl disable-linger` first and is deleted on a
  later deploy (its user manager counts as a session). Its home, mail spool and other files are
  never touched. Deletion is refused while the user has a login session
  (`loginctl list-sessions`) or when that check cannot run; userdel itself
  refuses while the user has processes. The record stays for the next deploy.
  Its uid is kept as retired (`retired: {uid: name}` in state): creating
  another name with that uid fails, so it cannot inherit the old files; the
  same name and uid coming back reuses the kept home (`useradd -M`). Two
  created accounts may not share a home, and every ancestor of a new home
  must be an existing root-owned directory no other account can write (never
  inside another account's home or a world-writable dir like `/tmp`).
- No rollback, so a possible lockout stops with an error: root, uids below
  1000 (except system users tools created), the current user, `SUDO_USER` and the last member of `wheel` are never
  deleted; the invoking user and a last member are never removed from
  `wheel`, the only group treated as admin. On distros that use `sudo`
  (Debian, Ubuntu) the guard does not protect that group.
- TODO: the deleted account's private-group gid is not reserved, so a later
  group may get it and with it group access to the kept files.
- TODO: group and linger records are keyed by name only, so a different
  account later given a managed name could lose groups or linger tools added
  to the old one.

## pacman

`pacman:` installs Arch Linux packages from the official repositories. Root
only: without sudo, `deploy` and `diff` print a note pointing at `sudo tools
deploy --scope pacman`. Ignored on macOS.

```yaml
pacman:
  packages:
    - base-devel
    - neovim
  protected:        # this machine's never-remove packages; names or globs
    - linux
    - openssh
```

- Under sudo, installs (and `--update`'s `-Syu`) run as root before the user
  phase, which may need what they install (npm, uv, go); removals run first in
  the root phase after it, before system `files` (pacman refuses to install a
  file that already exists unowned). A failed install skips pacman removals
  but not the other sections; the deploy exits non-zero.
- pacman's `error:` and `warning:` lines are shown even when it succeeds; an
  `error:` (e.g. a failed mkinitcpio hook, which still exits 0) fails the
  section.
- A plain deploy installs missing packages with `pacman -S --needed
  --noconfirm` from the sync databases as they are and never refreshes them
  (`-Sy` without `-u` is a partial upgrade, unsupported on Arch). While
  `pacman -Qu` lists upgrades not marked `[ignored]`, installs are refused:
  run `sudo tools deploy --update --scope pacman` (`pacman -Syu`, then the
  installs).
- A repository in `/etc/pacman.conf` without a sync database yet (a newly
  added `[multilib]`) can only be fetched by a full upgrade: `-Sy` alone is a
  partial upgrade. The diff shows the pending `pacman -Syu`, and deploy warns
  and asks `Type 'yes' to run a full system upgrade` before running it;
  `--update` pre-confirms, `--approve` does not. Any other answer, or no
  terminal, installs nothing and fails the section: while a database is
  missing pacman refuses `-Qu` and `-S`. Only repositories whose `Usage`
  includes `Sync` (the default) count. pacman runs before
  `files`, so a repository added to `pacman.conf` is picked up on the next
  deploy after the one that writes it.
- Names must be package names (`pacman -Slq`): groups and provided names are
  refused. A listed package already installed from anywhere, AUR included,
  counts as present.
- A listed package installed as a dependency is marked explicit (`-D
  --asexplicit`) and recorded; once it leaves config it is a dependency again.
  A listed package already explicit is never recorded, so never removed.
- A package tools installed that leaves config is marked a dependency, then
  removed with `pacman -Rs`, taking dependencies nothing else requires. One still
  required or optionally needed by another installed package stays (marked a
  dependency after the removal) and is forgotten. Changed config files are kept
  as `.pacsave`. Removals wait while a listed package is missing or could not
  be marked explicit.
- Stops before breaking (no generations to roll back to): protected packages
  are never removed or demoted, even when dropped from config: they are left
  installed and explicit, and forgotten with a warning. A removal whose `pacman
  -Rsp` preview would take one of them along is refused as a whole and fails
  the section.
- Protected packages come only from the machine's `protected:` list: tools has
  no built-in list, so each machine names what it needs to boot, log in or
  manage packages (kernel, bootloader, disk tools, sudo, sshd, network). Without
  `protected:`, nothing is protected. Entries are package
  names or `*` globs (`nvidia-*`); anything else, a bare `*` or a null
  list is a config error that holds the section. Included files' lists append.
- Signature, keyring and download errors stop the section with a hint; tools
  never passes `--overwrite` or `-dd` and never touches `SigLevel`.
- `IgnorePkg`, `IgnoreGroup`, `HoldPkg` and repositories like `[multilib]`
  live in `/etc/pacman.conf` (a system `files` entry, applied after pacman in
  the same run). With `--noconfirm` pacman refuses to remove a `HoldPkg`.
- AUR packages go in the `aur` section. One cleanup covers both: names listed
  in `aur` count as wanted here (marked explicit, never removed), and what
  `aur` builds is recorded here, so pacman's removals cover it; `aur` config
  errors hold removals.

## aur

`aur:` builds Arch Linux packages with makepkg, from the AUR or from a
PKGBUILD folder in the config, and installs them. Root only, like `pacman`;
ignored on macOS.

```yaml
aur:
  packages:
    - zsa-zapp                     # AUR repo of the same name
    - name: immich-server
      pkgbase: immich              # split package: the AUR repo it is built from
    - name: foo
      pin: 4b667f1                 # AUR git commit; only where an entry must not move
    - name: postgresql16
      path: machines/desktop/system/packages/aur/postgresql16   # PKGBUILD folder
```

- Entries build one at a time in config order, each installed before the next
  one builds: list an entry after the AUR packages it depends on. Entries from
  the same `pkgbase` or `path` build once.
- The invoking user (`SUDO_USER`) clones or fetches the AUR repo under
  `~/.cache/tools/aur` and runs `makepkg --cleanbuild --clean --nocheck`
  (makepkg refuses root); a `path` folder is copied there first and built from
  the copy. Root installs the repo packages makepkg
  checks for (the pkgbase's `depends` and `makedepends`) with `pacman -S
  --asdeps`, then the built packages with `pacman -U --needed`. A dependency
  only the AUR has fails the build with a hint: list it in `aur` first.
  `base-devel` and `git` must be in `pacman`.
- A plain deploy builds only entries not installed. `deploy --update` fetches
  the AUR (or reads the folder's PKGBUILD) and rebuilds an entry whose version
  differs from the installed one; `-git` entries rebuild on every `--update`.
  `diff --update` asks the AUR RPC for versions.
- Nothing builds while `pacman -Qu` lists upgrades: run `sudo tools deploy
  --update --scope pacman` first. Under sudo, builds run right after pacman's
  installs, before the user phase; a failed `pacman` install skips `aur`.
- No cleanup of its own: what it builds is recorded in `pacman`'s records and
  its names count as wanted there, so `pacman`'s removal step (even with
  `--scope pacman`) removes an entry that left both lists. Exactly the repo
  packages installed for a build are removed after it with `pacman -Rn`,
  except ones something installed needs or `protected` lists; a failure only
  warns.
- PKGBUILDs run as the user with network access: read each one, and use `pin`
  for an entry that must not change without review.

## plist

`plist:` sets single keys in plist files an app owns, such as a
`config.plist` under `~/Library/Application Support`. Use `defaults:` for
preference domains.

```yaml
plist:
  ~/Library/Application Support/com.nuebling.mac-mouse-fix/config.plist:
    General:showMenuBarItem: false # `:` separates nested dict keys
```

- Only declared keys change; the rest of the file, its format (XML or binary)
  and mode are kept. Values compare type-strictly, as in `defaults`.
- A file that does not exist yet is skipped (`diff` shows `= skip`): the app
  creates it on first launch and a later deploy sets the keys.
- The first write of a key records its prior value in state. A key that leaves
  config (or whose file leaves config) gets its prior value back, or is deleted
  if it did not exist before tools; `diff` shows `- restore` or `- delete`. A
  key changed by hand since tools wrote it, or whose file is gone, is left as
  is and forgotten. Runs as the user.

## ini

`ini:` sets single keys in INI-style files without owning the rest of the
file. Each file goes through a backend that knows its format; `kconfig` (KDE
rc files such as `kwinrc`, `kdeglobals`, `kxkbrc`, `plasma-localerc`) is the
only one so far.

```yaml
ini:
  kwinrc: # relative: under $XDG_CONFIG_HOME (~/.config)
    _backend: kconfig # optional; default: the first backend available here
    Windows:
      FocusPolicy: FocusFollowsMouse
    org.kde.kdecoration2:
      BorderSize: None
      BorderSizeAuto: false # stored as true/false; numbers as written
  plasma-org.kde.plasma.desktop-appletsrc:
    Containments: # a mapping is a nested group: [Containments][1][General]
      "1":
        General:
          wallpaperplugin: org.kde.image
  ~/.config/kxkbrc: # absolute and ~ paths work too
    Layout:
      LayoutList: us,ua
    TopKey: x # a scalar directly under the file is a root-group key
```

- A file maps groups to keys; a mapping inside a group is a nested group and a
  scalar directly under the file is a key of the root group. Values are bool,
  number or string, stored and compared as strings (`false`, `-0.65`). `1`
  and `"1"` are the same name, so declaring both is an error.
- `_backend` (directly under a file, reserved there) picks the backend. Without
  it the first available one is used: `kconfig` when `kreadconfig6` and
  `kwriteconfig6` are installed. A file with no backend available, or whose
  `_backend` is not available, fails the section (`diff` shows `?`). The
  backend that wrote a key is recorded in state and used to restore it.
- A file is known by its resolved path: a symlink and its target are one file
  (declaring both is an error) and tools writes through to the target.
- Every write and delete is read back. One that does not take fails the
  deploy. If the command refused, nothing is recorded; if it exited 0 but the
  value reads back different or not at all, the state record is kept, so the
  prior value is not lost.
- Ownership as in `plist`: the first write of a key records its prior value
  in state. A key that leaves config gets its prior value back, or is deleted
  if it did not exist before tools (`- restore`, `- delete` in `diff`). A key
  changed by hand since tools wrote it, or whose file is gone, is left as is
  and forgotten. Runs as the user.

### kconfig backend

- Uses `kreadconfig6` and `kwriteconfig6` (Plasma's kconfig); tools never
  edits rc files itself. `<default>` is the root group, so its keys go
  directly under the file. Group and key names must not start with `#` or
  `$`, contain `[`, `]`, `=`, `\` or newlines, or have surrounding spaces.
  Values must not contain carriage returns. Without `_backend`, names are
  checked by these rules.
- Only that file counts. Keys are read with `kreadconfig6` from a copy of it
  under a neutral name, so neither `/etc/xdg` defaults nor the system
  `kdeglobals` (which KConfig merges into `$XDG_CONFIG_HOME/kdeglobals`) are
  taken for your value. Only changed keys are written, with `kwriteconfig6`
  by absolute path (a relative name cascades `/etc/xdg`, and writing a value
  equal to the system default there is a no-op). Both run with `LC_ALL=C`, so
  a translated `key[xx]` line is never read in place of `key`.
- No `--notify` (KConfig ignores it for absolute paths): apps and Plasma see
  changes when they reload their config, after a restart or re-login, as with
  plasma-manager.
- A key missing from `$XDG_CONFIG_HOME/kdeglobals` whose system `kdeglobals`
  value already matches is left as is and not tracked: `kwriteconfig6` would
  not write it anyway (checked on Plasma 6).
- Deleting a `$XDG_CONFIG_HOME/kdeglobals` key that the system `kdeglobals`
  also sets leaves `key[$d]` in your file (KConfig's way to delete over a
  default), which hides the system value too.
- An immutable `[$i]` file, group, parent group or key makes the write fail.

## mgmt

`mgmt:` configures running services by running their standalone packages
(`packages/<service>-mgmt`, the same programs nix-config's `*-mgmt` modules
run). One sub-key per service; an absent section runs nothing.

```yaml
mgmt:
  jellyfin:
    baseUrl: http://127.0.0.1:8096
    apiKeyFile: /run/secrets/jellyfin-api-key
    bindAddress: 0.0.0.0
    libraries:
      - name: Movies
        type: movies
        paths: [/media/movies]
        automaticRefreshIntervalDays: 7
  beszel:
    baseUrl: https://beszel.@DOMAIN@ # @NAME@ filled from baseUrlFiles
    baseUrlFiles: { DOMAIN: /run/secrets/external-domain }
    emailFile: /run/secrets/beszel-email
    passwordFile: /run/secrets/beszel-password
    systems: [{ name: server, host: 127.0.0.1 }]
```

Full shapes for `arr` (radarr/sonarr/lidarr/prowlarr), `beszel`, `forgejo`,
`jellyfin`, `nextdns` and `syncthing` are in
[examples/config.yaml](examples/config.yaml).

Each service's config becomes that package's input, the way the nix-config
module builds it, and deploy runs:

| Service | Command |
| --- | --- |
| arr | `arr-mgmt sync --config-file F` |
| beszel | `beszel-mgmt sync --config-file F` |
| forgejo | `forgejo-mgmt sync --config-file F` |
| jellyfin | `jellyfin-mgmt sync --config-file F` |
| nextdns | `nextdns-mgmt update --name P --profile-file ... --var K=V --var-file K=PATH`, once per profile |
| syncthing | `syncthing-mgmt declarative --base-url U --config-xml <configDir>/config.xml --config-file F [--restart]` |

- `F` is a 0600 temp file removed after the run. It holds only paths and
  plain settings: secrets are `*File` paths the package reads itself (tools
  reads arr's only to hash them, see below); an inline secret key (`apiKey`,
  `password`, ...) is a config error.
- Every service but nextdns needs `baseUrl` (each arr app its own); forgejo
  also needs `forgejoBin`. There is no built-in default address or path.
- Relative `*File`, `configDir`, `baseUrlFiles` and `varsFiles` paths resolve
  against the config directory; `~` is expanded in those and in forgejo's
  `workPath`/`forgejoBin`.
- nextdns blocks TLDs as bare `denylist` entries (`{"id": "zip"}`; lowercase,
  Punycode for IDNs), as NextDNS does now. A profile file with the deprecated
  `security.tlds` is an error; `export` leaves it out.
- `<service>-mgmt` is looked up on `PATH`, then next to the running `tools`
  (where a `uv` section that installs the packages puts them).
- `tools diff` runs each package with `--dry-run`. A package exits 0 when it
  would change nothing (the service is left out of the preview) and 10 when
  it would (its output is shown as pending); any other exit is a failure.
  arr's masked secrets (passwords, API keys) can't be compared, so they are
  re-sent on every deploy without counting as pending.
- Deploy skips a service (or NextDNS profile) whose recorded fingerprint
  matches its input when its `--dry-run` exits 0; any other exit runs it.
  The fingerprint covers paths, not file contents: an edited profile or
  secret file is caught by the dry-run, not the fingerprint.
- arr's dry-run can't see its masked secrets, so arr is skipped, without a
  dry-run, only when its recorded salted hash (HMAC-SHA256 keyed by a random
  `mgmtSalt` kept in state) of the payload and the contents of every `*File`
  it names matches. A changed setting or secret file runs it (`tools diff`:
  `~ run (input changed since last apply)`); so does an unreadable `*File`,
  which records nothing to skip on. **Changes made in an arr app's UI are not
  reverted until `deploy --update`.**
- `deploy --update` runs every service; its preview lists those that would
  otherwise be skipped as `~ run again (--update)`.
- A config error or a failing package fails that service; the others still run.
- `onlySelected: true` on a service leaves it out of whole-section runs
  (`tools deploy`, `--scope mgmt`); it runs only with `--only mgmt:<service>`,
  e.g. from a login-only launchd agent while a periodic one runs the rest. Its
  config is still checked in every run.

State keeps one record per service and per NextDNS profile (`mgmt`: label
-> fingerprint of the package input, e.g. `"nextdns home": "sha256:..."`; arr:
the salted hash above), written when its sync succeeds. A record
whose service or profile is no longer in config shows as `~ forget` in
`tools diff` and is dropped on deploy; nothing is removed from the service
itself. A service with a config error keeps its records, and so does a
malformed section: `mgmt` that is not a mapping, or a `nextdns.profiles` that
is null or not a mapping, is an error, not an empty list; like a null service,
it holds the whole `mgmt` section until fixed. `--only mgmt:<service>`
keeps the records of every other service.
- What each service creates, updates or deletes is the package's behaviour;
  see its source.

## State and ownership

Deploy records what it installs in the state file and only ever removes what it
recorded — anything installed by hand is never touched (the one opt-in
exception is brew's [`onActivation.cleanup`](#brew)). Removing an entry from
config removes it from the system on the next deploy (`go` deletes the binary it
installed, `cargo` runs `cargo uninstall` and keeps the record for the next
deploy when `cargo` is not on `PATH`; `curlShell` entries without `uninstall`
only release tracking). Git checkout removal refuses to
delete repos with uncommitted, unpushed, stashed, or local-ref-only work.

The state file is JSON with one top-level key per section (`system` holds
root's records under sudo) and a `version`. A section that tracks one kind of
record is that record map (or list) itself, e.g. `"links": {"<path>": {...}}`,
`"launchd": {"<label>": {...}}`, `"gitRepos": ["<path>", ...]`; sections that
track several things keep named keys (`brew.casks`, `npm.packages` and
`npm.prefix`, `templates.installed` and `templates.awaitingRoot`). A state
written by an older tools is upgraded on load and saved in the current layout
by the next deploy; a state from a newer tools is refused.

Like terraform's `terraform.tfstate.backup`, a deploy that changes the state
first copies the state as it was before the deploy to `state.json.backup` next
to it (one copy, replaced by the next deploy that changes state; same owner and
`0600` mode). A failed deploy still saves what it did to `state.json`, so a
retry owns what it installed; restore the backup by hand to roll back.

Single config files tools manages are deleted outright when they leave
config, since their content lives in the config repo: `files`, `sops`,
`templates`, `fetch` files, `env` files, skill links, `go` binaries and launchd
plists. A `files`, `sops`, `templates`, `fetch` or
`env` file, or a launchd plist, edited since tools wrote it is not deleted:
tools warns, keeps it tracked and retries next deploy. `go` binaries, `fetch`
`install` results (checked by identity only) carry no
hash, so an in-place edit to them is deleted with them. Anything larger than one file (`gitRepos` checkouts,
`skills` copies, `fetch` directories) goes to the invoking user's Trash:
`/usr/bin/trash` on macOS (15+), `gio trash` or `trash-put` on Linux; with no
trash tool the removal fails and the entry stays tracked. Root never uses its
own Trash: under `sudo tools deploy` root-owned files (daemon plists) are
deleted outright under the same edited-file rule, and a `users` home with
`trashHome` is renamed beside itself for deletion by hand. Empty directories tools created are removed
directly. A hook (`onChange`, `onUpdate`, `postInstall`) that runs
`rm` gets a config warning suggesting `trash`. Package managers' own uninstalls
(`brew`, `npm`, `uv`, `bun`, `pi`, `cargo`, `flatpak`, `ollama rm`) and a
`curlShell` `uninstall` command are run as declared.

Every deploy (including each `watch` run) holds an exclusive lock on
`<stateFile>.lock` (0600) from reading the state to its last save, so
overlapping runs (`watch`, scheduled and manual deploys) never drop each
other's records; a second run logs `Waiting for another tools run to finish`
and waits. Under sudo, each phase takes the same lock in turn. `diff` and `status` only read and never wait. Saves go to
a unique temp file beside the state and are renamed into place.

## Security notes

- `curlShell` pipes remote scripts into a shell, and `brew` bootstrap runs the
  official Homebrew installer — both execute remote code you declared in config.
- `sops` and `templates` never log, diff or persist secret values; see their
  sections for exactly what is shown.
- A removed `sops` secret or rendered template is deleted outright, so no
  plaintext copy is left in the Trash.
- An MCP server already registered under a configured name is adopted when it
  is registered in the configured `scope` (default `user`): it is re-registered
  from config once (its live definition is not read), then re-registered when
  its config changes and removed when dropped from config. One registered in
  another scope cannot be removed there; it is left alone with a warning and
  remembered (`= skip` in diff) until the configured scope changes. Servers
  under other names are never touched.

## Packages

`packages/` holds standalone programs moved as is from nix-config (`*-mgmt`
reconcilers, `rebuild`, `reposync`, `settingsctl` and other scripts). They are
exposed through `overlays.default` and as `packages.<system>.<name>`, and are
not part of the `tools` CLI. See [packages/README.md](packages/README.md).

## Development

Day to day with [uv](https://docs.astral.sh/uv/) (no Nix needed):

```console
uv sync            # .venv with the locked deps and dev tools (ruff)
just test          # unit test suite
just lint          # ruff check + format check
```

Nix still builds the package that nix-config consumes; its Python deps are
read from `project.dependencies` in `pyproject.toml`. CI runs both paths.

```console
nix develop        # dev shell (see `just` targets inside)
nix flake check    # build + full unit test suite, plus settingsctl's tests
just release       # bump patch version, tag, GitHub release
```

## Bootstrap

Remote repo created:

```console
gh repo create ivankovnatsky/tools --private \
  --description "Declarative configuration manager"
```

An existing public repo is switched with:

```console
gh repo edit ivankovnatsky/tools --visibility private \
  --accept-visibility-change-consequences
```

Cloned locally:

```console
gh repo clone ivankovnatsky/tools
```

Local `main` branch initialized with an empty commit:

```console
git checkout -b main
git commit --allow-empty -S -m "Initial commit"
```
