"""Linux backend of `users`: login shell, supplementary groups, linger, opted-in accounts.

Config shape::

    users:
      jane:
        uid: 1000                  # checked only; a mismatch is reported
        shell: /usr/bin/fish       # usermod -s when it differs
        groups: [wheel, video]     # supplementary groups, added with gpasswd -a
        linger: true               # loginctl enable-linger / disable-linger
      guest:
        uid: 1001                  # required with create, at least 1000
        shell: /bin/bash           # required for every user
        create: true               # useradd -m -U when missing
        home: /home/guest          # create only; default /home/NAME
      immich:
        uid: 950                   # a system user needs a uid below 1000
        shell: /usr/bin/nologin    # system users skip the /etc/shells check
        create: true
        system: true               # useradd --system; never an admin
        home: /var/lib/immich      # not made unless createHome: true

Root only (`sudo tools deploy`); NixOS is skipped (its activation owns
accounts). A system user is created and deleted like the others; its home
is left alone unless `createHome: true`, and once recorded as created it
never counts as a wheel member for the lockout guards.

Groups and linger are undone only where tools did them: a group tools added
that leaves `groups` (or the user leaves config) is removed with gpasswd -d,
linger tools enabled is disabled once `linger` is dropped; `linger: false`
disables it either way. Memberships and linger set by hand stay.

A created account that leaves config is deleted with `userdel` without -r:
its home, mail spool and files are never touched. Deletion is refused while
the user has a login session (`loginctl list-sessions`), or when that check
cannot run; a lingering account gets disable-linger first and is deleted on a
later deploy. Its uid is recorded as retired
(`retired: {uid: name}`, kept like NixOS uid-map) and no other name may be
created with it, so a new account never inherits the old
files; the same name and uid coming back reuses the kept home. userdel
refuses while the user has running processes; the record stays and the next
deploy retries. Unrecorded accounts, root, uids below 1000, the current user,
SUDO_USER and the last member of wheel are never deleted, and the
invoking user or a last member is never removed from wheel: tools has
no rollback, so a change that could lock the user out stops with an error.
"""

import grp
import os
import pwd
import stat
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from tools import privilege
from tools.log import Color, log
from tools.user import users as base
from tools.util import run_command

USERADD = "/usr/sbin/useradd"
USERMOD = "/usr/sbin/usermod"
USERDEL = "/usr/sbin/userdel"
GPASSWD = "/usr/bin/gpasswd"
INSTALL = "/usr/bin/install"
LOGINCTL = "/usr/bin/loginctl"
PASSWD_FILE = "/etc/passwd"
LINGER_DIR = "/var/lib/systemd/linger"
NIXOS_MARKER = "/etc/NIXOS"
MIN_UID = base.LINUX_MIN_UID
SUDO_GROUPS = ("wheel",)


@dataclass
class Step:
    row: str
    argv: Optional[List[str]]
    record: Callable[[], None] = field(default=lambda: None)
    creates: Optional[str] = None  # account this step creates
    gate: Optional[str] = None  # a failed step skips later steps with the same gate
    recover: Optional[Callable[[], None]] = None  # runs when the step fails


@dataclass
class System:
    """Everything the planner reads; tests swap these for fakes."""

    getpwnam: Callable = pwd.getpwnam
    getpwuid: Callable = pwd.getpwuid
    getgrnam: Callable = grp.getgrnam
    getpwall: Callable = pwd.getpwall
    local_uid: Callable[[str], Optional[int]] = None
    lingering: Callable[[str], bool] = None
    lstat: Callable = os.lstat
    shells: Callable[[], List[str]] = None
    shell_error: Callable = None
    protected: Callable[[str, int], Optional[str]] = None
    sessions: Callable[[], List[Tuple[str, str]]] = None

    def __post_init__(self):
        self.sessions = self.sessions or sessions
        self.local_uid = self.local_uid or local_uid
        self.lingering = self.lingering or lingering
        self.shells = self.shells or base.read_shells
        self.shell_error = self.shell_error or base._shell_error
        self.protected = self.protected or (lambda n, u: base._protected(n, u, MIN_UID))


def local_uid(name: str, path: str = PASSWD_FILE) -> Optional[int]:
    """uid of name in /etc/passwd (the file useradd/usermod write), or None."""
    with open(path, encoding="utf-8") as f:
        for line in f:
            fields = line.rstrip("\n").split(":")
            if len(fields) >= 3 and fields[0] == name:
                return int(fields[2]) if fields[2].isdigit() else None
    return None


def lingering(name: str) -> bool:
    return os.path.exists(os.path.join(LINGER_DIR, name))


def sessions(run: Callable = run_command) -> List[Tuple[str, str]]:
    """(uid, user) of every login session; raises OSError when loginctl fails."""
    rc, stdout, stderr = run([LOGINCTL, "list-sessions", "--no-legend"])
    if rc != 0:
        raise OSError(f"loginctl list-sessions failed: {(stderr or stdout).strip() or rc}")
    return [tuple(f.split()[1:3]) for f in stdout.splitlines() if len(f.split()) >= 3]


def is_nixos() -> bool:
    return os.path.exists(NIXOS_MARKER)


def _records(state: Optional[Dict]) -> Dict:
    section = (state or {}).get("users")
    return section if isinstance(section, dict) else {}


def _dict(records: Dict, key: str) -> Dict:
    value = records.get(key)
    return value if isinstance(value, dict) else {}


def _list(records: Dict, key: str) -> List:
    value = records.get(key)
    return value if isinstance(value, list) else []


class Recorder:
    """Mutable view of state['users'] the steps write to on success."""

    def __init__(self, state: Optional[Dict]):
        """state None (diff, user mode): records go nowhere."""
        if state is None:
            self.users = {}
            return
        if not isinstance(state.get("users"), dict):
            state["users"] = {}
        self.users = state["users"]

    def _get(self, key, kind):
        value = self.users.get(key)
        if not isinstance(value, kind):
            value = self.users[key] = kind()
        return value

    def created(self) -> Dict:
        return self._get("created", dict)

    def groups(self) -> Dict:
        return self._get("groups", dict)

    def linger(self) -> List:
        return self._get("linger", list)

    def retired(self) -> Dict:
        return self._get("retired", dict)

    def add_group(self, name, group):
        have = self.groups().get(name)
        if not isinstance(have, list):
            have = self.groups()[name] = []
        if group not in have:
            have.append(group)

    def drop_group(self, name, group):
        have = self.groups().get(name)
        if isinstance(have, list) and group in have:
            have.remove(group)
        if not have:
            self.groups().pop(name, None)

    def set_linger(self, name, on):
        names = self.linger()
        if on and name not in names:
            names.append(name)
        if not on and name in names:
            names.remove(name)


def _exists(name: str, sys_: System):
    try:
        return sys_.getpwnam(name)
    except KeyError:
        return None


def _group(group: str, sys_: System):
    try:
        return sys_.getgrnam(group)
    except KeyError:
        return None


def plan_delete(spec: Dict, state: Optional[Dict], rec: Recorder, sys_: System, leaving=None):
    leaving = {} if leaving is None else leaving
    steps: List[Step] = []
    warnings: List[str] = []
    errors: List[str] = []
    for name, r in _dict(_records(state), "created").items():
        if name in spec:
            continue
        uid = r.get("uid") if isinstance(r, dict) else None
        home = r.get("home") if isinstance(r, dict) else None
        if isinstance(uid, bool) or not isinstance(uid, int) or not isinstance(home, str):
            errors.append(f"{name}: malformed state record; not deleting")
            continue
        pw = _exists(name, sys_)
        system = r.get("system") is True and (pw is None or _is_system(name, None, state, sys_))
        why = (base._protected(name, uid, 1) if system else sys_.protected(name, uid)) or (
            "is the last member of an admin group"
            if _last_admin(name, sys_, leaving, ignore=_system_accounts(spec, state, sys_))
            else None
        )
        if why:
            errors.append(f"{name}: {why}; never deleted")
            continue
        if pw is None:

            def forget(name=name, uid=uid):
                rec.created().pop(name, None)
                rec.retired()[str(uid)] = name
                rec.groups().pop(name, None)
                rec.set_linger(name, False)

            steps.append(Step(f"  - forget {name} (account already gone)", None, forget))
            continue
        if pw.pw_uid != uid:
            warnings.append(
                f"{name}: uid is {pw.pw_uid}, tools created it with {uid}; not deleting"
            )
            continue
        if sys_.local_uid(name) != uid:
            errors.append(f"{name}: not a local account; not deleting")
            continue
        if sys_.lingering(name):
            # A lingering user has a "manager" session (systemd 256+), so delete
            # only on a later deploy, once linger is off.
            steps.append(
                Step(
                    f"  - disable linger for {name} (account deleted on a later deploy)",
                    [LOGINCTL, "disable-linger", name],
                    lambda name=name: rec.set_linger(name, False),
                )
            )
            continue
        try:
            logged_in = any(u == name or s == str(uid) for s, u in sys_.sessions())
        except OSError as e:
            errors.append(f"{name}: cannot check login sessions ({e}); not deleting")
            continue
        if logged_in:
            errors.append(f"{name}: is logged in; not deleting")
            continue

        def deleted(name=name, uid=uid):
            rec.created().pop(name, None)
            rec.retired()[str(uid)] = name
            rec.groups().pop(name, None)
            rec.set_linger(name, False)

        for g in SUDO_GROUPS:
            leaving.setdefault(g, set()).add(name)
        steps.append(
            Step(
                f"  - delete account {name} (uid {uid}), keep home {home}",
                [USERDEL, name],
                deleted,
                gate=f"delete:{name}",
            )
        )
    return steps, warnings, errors


def _non_root_ancestor(path: str, sys_: System) -> Optional[str]:
    """First ancestor of path that is missing, not a real directory, not owned by
    root or writable by group/other, so no other account can swap the new home."""
    for parent in base._ancestors(path):
        try:
            st = sys_.lstat(parent)
        except OSError:
            return parent
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_uid != 0
            or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            return parent
    return None


def _home_reusable(path: str, uid: int, sys_: System) -> Optional[bool]:
    """None when path is missing, True when it is a dir owned by uid, else False."""
    try:
        st = sys_.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == uid


def _makes_home(entry: Dict) -> bool:
    return entry.get("system") is not True or entry.get("createHome") is True


def plan_create(spec: Dict, state: Optional[Dict], rec: Recorder, sys_: System, strict: bool):
    steps: List[Step] = []
    warnings: List[str] = []
    errors: List[str] = []
    # uids whose files may still be around: retired ones, plus every account tools
    # created (one that vanished from passwd is retired only when it is forgotten).
    retired = dict(_dict(_records(state), "retired"))
    for n, r in _dict(_records(state), "created").items():
        if isinstance(r, dict) and isinstance(r.get("uid"), int):
            retired.setdefault(str(r["uid"]), n)
    allowed: Optional[List[str]] = None
    homes: Dict[str, List[str]] = {}
    for name, entry in spec.items():
        if entry.get("create") and _makes_home(entry):
            home = os.path.realpath(entry.get("home", f"/home/{name}"))
            homes.setdefault(home, []).append(name)
    for name, entry in spec.items():
        if not entry.get("create"):
            continue
        pw = _exists(name, sys_)
        if pw is not None:
            made = _dict(_records(state), "created").get(name)
            if isinstance(made, dict) and made.get("uid") == pw.pw_uid and _makes_home(entry):
                home = made.get("home", "")
                reuse = _home_reusable(home, pw.pw_uid, sys_)
                if reuse is None and made.get("system") is True:
                    # createHome turned on after useradd --system -M; make it like -m.
                    bad = _non_root_ancestor(home, sys_)
                    if bad:
                        errors.append(
                            f"{name}: {bad} is not a root-owned directory only root can"
                            " write; not creating its home"
                        )
                        continue
                    argv = [INSTALL, "-d", "-m", "0700", "-o", str(pw.pw_uid)]
                    argv += ["-g", str(pw.pw_gid), home]
                    steps.append(Step(f"  + create home {home} for {name}", argv))
                elif reuse is not True:
                    errors.append(
                        f"{name}: home {made.get('home')} is missing or not owned by"
                        f" {name} (useradd failed part way?); create it by hand"
                    )
            continue
        uid = entry["uid"]
        try:
            other = sys_.getpwuid(uid)
            errors.append(f"{name}: uid {uid} is taken by {other.pw_name}; not creating")
            continue
        except KeyError:
            pass
        old = retired.get(str(uid))
        if old is not None and old != name:
            errors.append(
                f"{name}: uid {uid} belonged to removed account {old}, whose files may"
                " remain; pick another uid"
            )
            continue
        if sys_.local_uid(name) is not None:
            errors.append(f"{name}: name is taken in {PASSWD_FILE}; not creating")
            continue
        if _group(name, sys_) is not None:
            errors.append(f"{name}: group {name} already exists; not creating")
            continue
        missing = [g for g in entry.get("groups", []) if _group(g, sys_) is None]
        if missing:
            msg = f"{name}: no such group(s) {', '.join(missing)}; not creating"
            (errors if strict else warnings).append(msg)
            continue
        home = entry.get("home", f"/home/{name}")
        system = entry.get("system") is True
        reuse = None
        if _makes_home(entry):
            sharing = homes[os.path.realpath(home)]
            if len(sharing) > 1:
                errors.append(f"{name}: home {home} is also {', '.join(sharing)}'s; not creating")
                continue
            bad = _non_root_ancestor(home, sys_)
            if bad:
                errors.append(
                    f"{name}: {bad} is not a root-owned directory only root can write; not creating"
                )
                continue
            reuse = _home_reusable(home, uid, sys_)
            if reuse is False or (reuse and old != name):
                errors.append(f"{name}: {home} already exists; not creating")
                continue
        shell = entry["shell"]
        if not system and allowed is None:
            try:
                allowed = sys_.shells()
            except OSError as e:
                errors.append(f"{name}: cannot read {base.SHELLS_FILE}: {e}")
                allowed = []
                continue
        if not system and shell not in allowed:
            errors.append(f"{name}: shell {shell} is not listed in {base.SHELLS_FILE}")
            continue
        why = sys_.shell_error(shell, pwd.struct_passwd((name, "x", uid, -1, "", home, shell)))
        if why == "missing":
            warnings.append(f"{name}: shell {shell} is not installed yet; not creating")
            continue
        if why:
            errors.append(f"{name}: shell {shell} {why}; not creating")
            continue
        groups = list(entry.get("groups", []))
        argv = [USERADD] + (["--system"] if system else [])
        argv += ["-u", str(uid), "-U", "-s", shell, "-d", home]
        argv += ["-m"] if _makes_home(entry) and not reuse else ["-M"]
        if groups:
            argv += ["-G", ",".join(groups)]
        argv.append(name)
        how = "reuse kept home" if reuse else "home" if _makes_home(entry) else "home (not made)"

        def made(name=name, uid=uid, home=home, groups=groups, system=system):
            prior = rec.created().get(name)
            if isinstance(prior, dict) and isinstance(prior.get("uid"), int):
                rec.retired().setdefault(str(prior["uid"]), name)
            rec.created()[name] = {"uid": uid, "home": home, **({"system": True} if system else {})}
            rec.retired().pop(str(uid), None)
            for g in groups:
                rec.add_group(name, g)

        def partly_made(name=name, uid=uid, made=made):
            # useradd may fail after writing passwd (e.g. exit 12, home not made).
            pw = _exists(name, sys_)
            if pw is not None and pw.pw_uid == uid:
                made()

        kind = "system account" if system else "account"
        row = f"  + create {kind} {name} (uid {uid}, shell {shell}, {how} {home}, no password)"
        steps.append(
            Step(row, argv, made, creates=name, gate=f"create:{name}", recover=partly_made)
        )
    return steps, warnings, errors


def _in_admin_group(pw, sys_: System) -> bool:
    for g in SUDO_GROUPS:
        gr = _group(g, sys_)
        if gr is not None and (pw.pw_name in gr.gr_mem or pw.pw_gid == gr.gr_gid):
            return True
    return False


def _is_system(name: str, entry: Optional[Dict], state: Optional[Dict], sys_: System) -> bool:
    """True while tools created name with system: true, its live uid is that
    record's and below 1000, it is in no admin group, and its config entry (None
    once it left config) still says system: true. Only then are guards skipped."""
    r = _dict(_records(state), "created").get(name)
    pw = _exists(name, sys_)
    return (
        isinstance(r, dict)
        and r.get("system") is True
        and pw is not None
        and pw.pw_uid == r.get("uid")
        and 0 < pw.pw_uid < MIN_UID
        and not _in_admin_group(pw, sys_)
        and (entry is None or entry.get("system") is True)
    )


def _system_accounts(spec: Dict, state: Optional[Dict], sys_: System) -> set:
    """Configured accounts that count as system users (see _is_system)."""
    return {n for n, e in spec.items() if _is_system(n, e, state, sys_)}


def plan_shells(spec: Dict, state: Optional[Dict], sys_: System):
    # Shells (nologin) of system users tools created skip /etc/shells.
    ours = _system_accounts(spec, state, sys_)
    system = {n: e for n, e in spec.items() if n in ours}
    steps, warnings, errors = [], [], []
    for part, shells in (
        ({n: e for n, e in spec.items() if n not in system}, sys_.shells),
        (system, lambda: [e["shell"] for e in system.values()]),
    ):
        todo, w, e = base.plan(
            part,
            sys_.getpwnam,
            shells=shells,
            shell_error=sys_.shell_error,
            local=sys_.local_uid,
        )
        steps += [Step(row, [USERMOD, "-s", shell, name]) for row, name, shell in todo]
        warnings += w
        errors += e
    return steps, warnings, errors


def _uid_ok(name: str, entry: Dict, pw, state: Optional[Dict]) -> bool:
    """False when config or tools' create record names another uid: a same-named
    replacement account, whose groups and linger tools must not touch."""
    rec = _dict(_records(state), "created").get(name)
    if isinstance(rec, dict) and rec.get("uid") != pw.pw_uid:
        return False
    return "uid" not in entry or pw.pw_uid == entry["uid"]


def _last_admin(
    name: str, sys_: System, leaving=None, groups=SUDO_GROUPS, ignore=frozenset()
) -> bool:
    """True when name is the only existing non-root member (listed or by primary gid)
    of an existing wheel group left once the members in leaving ({group: names}
    already planned out) go. Accounts in ignore (tools' system users) never count."""
    for g in groups:
        gr = _group(g, sys_)
        if gr is None:
            continue
        listed = [_exists(m, sys_) for m in gr.gr_mem]
        accounts = [p for p in listed if p is not None]
        accounts += [p for p in sys_.getpwall() if p.pw_gid == gr.gr_gid]
        members = {p.pw_name for p in accounts if p.pw_uid != 0 and p.pw_name not in ignore}
        gone = (leaving or {}).get(g, set()) | {name}
        if name in members and not members - gone:
            return True
    return False


def _invoker_login() -> Optional[str]:
    try:
        return privilege.invoker().login
    except privilege.SudoUserError:
        return None


def plan_groups(
    spec: Dict,
    state: Optional[Dict],
    rec: Recorder,
    sys_: System,
    strict: bool,
    deleting=(),
    leaving=None,
):
    leaving = {} if leaving is None else leaving
    steps: List[Step] = []
    warnings: List[str] = []
    errors: List[str] = []
    recorded = _dict(_records(state), "groups")
    system_accounts = _system_accounts(spec, state, sys_)
    names = list(spec) + [n for n in recorded if n not in spec and n not in deleting]
    for name in names:
        entry = spec.get(name, {})
        want = entry.get("groups", [])
        had = recorded.get(name) if isinstance(recorded.get(name), list) else []
        pw = _exists(name, sys_)
        if pw is None:
            if had and name not in spec:
                steps.append(
                    Step(
                        f"  - forget groups of {name} (account gone)",
                        None,
                        lambda name=name: rec.groups().pop(name, None),
                    )
                )
            continue
        if not _uid_ok(name, entry, pw, state):
            continue
        if (want or had) and sys_.local_uid(name) != pw.pw_uid:
            errors.append(f"{name}: not a local account; groups not changed")
            continue
        for g in want:
            gr = _group(g, sys_)
            if gr is None:
                (errors if strict else warnings).append(f"{name}: no such group {g}")
                continue
            if name in gr.gr_mem or gr.gr_gid == pw.pw_gid:
                continue
            steps.append(
                Step(
                    f"  + add {name} to group {g}",
                    [GPASSWD, "-a", name, g],
                    lambda name=name, g=g: rec.add_group(name, g),
                )
            )
        for g in had:
            if g in want:
                continue
            gr = _group(g, sys_)
            if gr is None or name not in gr.gr_mem:
                steps.append(
                    Step(
                        f"  - forget group {g} of {name} (not a member)",
                        None,
                        lambda name=name, g=g: rec.drop_group(name, g),
                    )
                )
                continue
            admin = g in SUDO_GROUPS and name not in system_accounts
            if admin and _invoker_login() in (name, None):
                errors.append(
                    f"{name}: not removing the invoking user from {g} (sudo lockout);"
                    f" run gpasswd -d {name} {g} by hand"
                )
                continue
            if admin and _last_admin(name, sys_, leaving, (g,), system_accounts):
                errors.append(f"{name}: is the last member of {g}; not removing (sudo lockout)")
                continue
            leaving.setdefault(g, set()).add(name)
            steps.append(
                Step(
                    f"  - remove {name} from group {g}",
                    [GPASSWD, "-d", name, g],
                    lambda name=name, g=g: rec.drop_group(name, g),
                )
            )
    return steps, warnings, errors


def plan_linger(
    spec: Dict, state: Optional[Dict], rec: Recorder, sys_: System, deleting=(), creating=()
):
    steps: List[Step] = []
    recorded = [n for n in _list(_records(state), "linger") if isinstance(n, str)]
    names = list(spec) + [n for n in recorded if n not in spec and n not in deleting]
    for name in names:
        entry = spec.get(name, {})
        want = entry.get("linger")
        ours = name in recorded
        if want is None and not ours:
            continue
        pw = _exists(name, sys_)
        if pw is None and name in creating and want is True:
            steps.append(
                Step(
                    f"  + enable linger for {name}",
                    [LOGINCTL, "enable-linger", name],
                    lambda name=name: rec.set_linger(name, True),
                    gate=f"create:{name}",
                )
            )
            continue
        if pw is None or not _uid_ok(name, entry, pw, state):
            if ours and name not in spec:
                steps.append(
                    Step(
                        f"  - forget linger of {name} (account gone)",
                        None,
                        lambda name=name: rec.set_linger(name, False),
                    )
                )
            continue
        on = sys_.lingering(name)
        if want is True and not on:
            steps.append(
                Step(
                    f"  + enable linger for {name}",
                    [LOGINCTL, "enable-linger", name],
                    lambda name=name: rec.set_linger(name, True),
                )
            )
        elif want is not True and on and (want is False or ours):
            steps.append(
                Step(
                    f"  - disable linger for {name}",
                    [LOGINCTL, "disable-linger", name],
                    lambda name=name: rec.set_linger(name, False),
                )
            )
        elif want is not True and ours and not on:
            steps.append(
                Step(
                    f"  - forget linger of {name} (already off)",
                    None,
                    lambda name=name: rec.set_linger(name, False),
                )
            )
    return steps


def plan_all(
    spec: Dict, state: Optional[Dict], rec: Recorder, sys_: System, strict: bool
) -> Tuple[List[Step], List[str], List[str]]:
    """Deletes, creates, shells, groups, linger, in that order; reads only."""
    leaving: Dict[str, set] = {}
    steps, warnings, errors = plan_delete(spec, state, rec, sys_, leaving)
    # Recorded accounts that left config: deleted, or refused (e.g. a same-named
    # replacement); their groups and linger are never touched separately.
    deleting = {n for n in _dict(_records(state), "created") if n not in spec}
    for s, w, e in (
        plan_create(spec, state, rec, sys_, strict),
        plan_shells(spec, state, sys_),
        plan_groups(spec, state, rec, sys_, strict, deleting, leaving),
    ):
        steps += s
        warnings += w
        errors += e
    creating = {s.creates for s in steps if s.creates}
    steps += plan_linger(spec, state, rec, sys_, deleting, creating)
    return steps, warnings, errors


def _note_as_user(spec: Dict, state: Optional[Dict], sys_: System) -> None:
    if privilege.UNDER_SUDO:
        return
    steps, warnings, errors = plan_all(spec, state, Recorder(None), sys_, strict=False)
    changes = [s for s in steps if s.argv]
    if changes:
        log(f"users: {len(changes)} change(s) need root; {base.ROOT_HINT}", Color.YELLOW)
    for msg in warnings + errors:
        log(f"users: {msg}", Color.YELLOW)


def diff_users(
    raw,
    state: Optional[Dict] = None,
    root: Optional[bool] = None,
    sys_: Optional[System] = None,
) -> List[str]:
    if is_nixos():
        return []
    spec, errors = base.parse(raw, linux=True)
    if errors:
        return [f"  ! {err}" for err in errors]
    sys_ = sys_ or System()
    root = base._is_root() if root is None else root
    if not root:
        _note_as_user(spec, state, sys_)
        return []
    steps, warnings, errors = plan_all(spec, state, Recorder(None), sys_, strict=False)
    return [f"  ! {e}" for e in errors] + [f"  ? {w}" for w in warnings] + [s.row for s in steps]


def _apply(steps: List[Step], run: Callable) -> bool:
    ok = True
    failed = set()
    for step in steps:
        if step.gate is not None and step.gate in failed:
            continue
        if step.argv is None:
            step.record()
            continue
        rc, stdout, stderr = run(step.argv)
        if rc != 0:
            why = (stderr or stdout).strip() or f"exit {rc}"
            log(f"users: {step.row.strip()} failed: {why}", Color.RED)
            ok = False
            if step.gate is not None:
                failed.add(step.gate)
            if step.recover is not None:
                step.recover()
            continue
        step.record()
        log(f"users: {step.row.strip()}", Color.GREEN)
    return ok


def install_users(
    raw,
    state: Optional[Dict] = None,
    root: Optional[bool] = None,
    sys_: Optional[System] = None,
    run: Optional[Callable] = None,
) -> bool:
    if is_nixos():
        log("users: skipping, NixOS manages accounts", Color.YELLOW)
        return True
    spec, errors = base.parse(raw, linux=True)
    for err in errors:
        log(f"users: {err}", Color.RED)
    if errors:
        return False
    sys_ = sys_ or System()
    root = base._is_root() if root is None else root
    if not root:
        _note_as_user(spec, state, sys_)
        return True
    run = run or run_command
    success = True
    if state is None:
        if any(e.get("create") for e in spec.values()):
            log("users: no state to record created accounts in; not creating", Color.RED)
            return False
        state = {}
    rec = Recorder(state)
    steps, warnings, errors = plan_all(spec, state, rec, sys_, strict=True)
    for msg in warnings:
        log(f"users: {msg}", Color.YELLOW)
    for msg in errors:
        log(f"users: {msg}", Color.RED)
    success &= not errors
    return _apply(steps, run) and success
