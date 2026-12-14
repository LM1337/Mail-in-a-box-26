#!/usr/bin/env python3
"""
Offline test of duplicity's temporary directory (management/backup.py,
B228) -- python3 stdlib only, no box and no duplicity. duplicity is not
run: a stand-in for utils.shell records each command and its environment.
Run as an ordinary user: "root's own" is this user here
(utils.ROOT_DIR_OWNER, as in tests/fork/storage-dirs.py), and the paths
below / that backup.py opens one directory at a time (the temporary
directory /var/lib/mailinabox/backup-tmp and the saved status) start at a
directory of the test (backup.FS_ROOT).

  * every duplicity call (collection-status, full, remove-older-than and
    cleanup of the nightly backup, verify, restore, the status query) gets
    TMPDIR=/var/lib/mailinabox/backup-tmp, not the system's /tmp and not a
    path in STORAGE_ROOT (the storage user could replace a directory
    there), and nothing is made in STORAGE_ROOT/backup; --volsize stays 250;
  * --duplicity-command prints the same TMPDIR and no other new variable;
  * backup-tmp is made with mode 0700 by its owner; an existing one of
    root's own gets 0700; a group- or other-writable one, a file, a symbolic
    link in its place, and a group-writable or linked /var/lib/mailinabox
    above it are refused: the nightly backup stops with the reason before it
    stops a service or runs duplicity, and a link's target is neither
    changed nor cleaned up;
  * the saved status (the same opener) still gets its directory, mode 0700;
  * at the start of the nightly backup, duplicity-*-tempdir directories in
    which nothing has changed for long (two days here) are removed, without
    following a link in them; a recent one, an old one with a file changed
    just now, a link and a file with that name, and other entries stay.

  tests/fork/backup-tempdir.py

Exit code: 0 = all cases pass, 1 = a case failed (printed).
"""

import contextlib
import io
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
MGMT = os.path.abspath(os.path.join(HERE, "..", "..", "management"))
sys.path.insert(0, MGMT)


class Anything(types.ModuleType):
	def __getattr__(self, name):
		if name.startswith("__"):
			raise AttributeError(name)
		return Anything(name)

	def __call__(self, *a, **k):
		return None


rtyaml = types.ModuleType("rtyaml")
rtyaml.load = lambda text: json.loads(text)
rtyaml.dump = lambda obj: json.dumps(obj, indent=1) + "\n"
sys.modules["rtyaml"] = rtyaml
for name in ("dateutil", "dateutil.parser", "dateutil.relativedelta", "dateutil.tz", "exclusiveprocess"):
	sys.modules[name] = Anything(name)

import utils  # noqa: E402
utils.ROOT_DIR_OWNER = os.getuid()
import backup  # noqa: E402

FAILED = []


def check(name, cond, detail=""):
	print("%s %s%s" % ("PASS" if cond else "FAIL", name, (": " + detail) if detail and not cond else ""))
	if not cond:
		FAILED.append(name)


CALLS = []


def shell(method, cmd_args, env=None, trap=False, **kw):
	CALLS.append((list(cmd_args), dict(env or {})))
	if method == "check_output":
		return (0, "") if trap else ""
	return (0, None) if trap else 0


os.umask(0o022)
BASE = tempfile.mkdtemp(prefix="backup-tempdir-")
ROOT = os.path.join(BASE, "user-data")
BACKUP = os.path.join(ROOT, "backup")
SYSTEM = os.path.join(BASE, "system")  # stands for /
VARMIAB = os.path.join(SYSTEM, "var", "lib", "mailinabox")
TMP = os.path.join(VARMIAB, "backup-tmp")
OUTSIDE = os.path.join(BASE, "outside")
ENV = {"STORAGE_ROOT": ROOT, "STORAGE_USER": "user-data"}
OLD = time.time() - 2 * 86400

HAS_FS_ROOT = hasattr(backup, "FS_ROOT")  # not before the fix: no case may then open the real /var/lib
backup.FS_ROOT = SYSTEM
backup.shell = shell
backup.load_environment = lambda: ENV
backup.Lock = lambda **k: types.SimpleNamespace(forever=lambda: None)
backup.wait_for_service = lambda *a, **k: None
OPEN_STATUS_DIR = backup._open_status_dir


def no_status_dir(create):
	raise OSError("no status directory in this test")


backup._open_status_dir = no_status_dir


def write(path, text="x"):
	with open(path, "w", encoding="utf-8") as f:
		f.write(text)


def read(path):
	with open(path, encoding="utf-8") as f:
		return f.read()


def fresh():
	shutil.rmtree(BASE)
	os.makedirs(os.path.join(BACKUP, "encrypted"))
	os.chmod(BACKUP, 0o755)
	write(os.path.join(BACKUP, "secret_key.txt"), "A" * 60 + "\n")
	os.chmod(os.path.join(BACKUP, "secret_key.txt"), 0o600)
	os.makedirs(VARMIAB)
	os.makedirs(OUTSIDE)


def nightly():
	# perform_backup(): (exit code, its output); the calls are in CALLS.
	CALLS.clear()
	out = io.StringIO()
	code = 0
	with contextlib.redirect_stdout(out):
		try:
			backup.perform_backup(False)
		except SystemExit as e:
			code = e.code
	return code, out.getvalue()


def duplicity_calls():
	return [(cmd, env) for cmd, env in CALLS if cmd[:1] == ["/usr/bin/duplicity"]]


def all_get_tmp(calls):
	return bool(calls) and all(env.get("TMPDIR") == TMP for _, env in calls)


def age(path):
	# Sets the time of path and of everything below it to OLD (deepest first).
	for top, dirs, files in os.walk(path, topdown=False):
		for n in files + dirs:
			os.utime(os.path.join(top, n), (OLD, OLD), follow_symlinks=False)
	os.utime(path, (OLD, OLD), follow_symlinks=False)


def refused(what):
	# get_duplicity_env_vars() raises with the reason, and the nightly backup
	# stops with it before it stops a service or runs duplicity.
	try:
		backup.get_duplicity_env_vars(ENV)
		raised = None
	except Exception as e:
		raised = str(e)
	check(what + ": refused, with the path", raised is not None and TMP in raised, repr(raised))
	code, out = nightly()
	services = [cmd for cmd, _ in CALLS if cmd[:1] == ["/usr/sbin/service"]]
	check(what + ": the nightly backup stops with the reason", code == 1 and TMP in out, repr((code, out)))
	check(what + ": no service stopped, duplicity not run", not services and not duplicity_calls(), repr(CALLS))


# The nightly backup and the other duplicity calls.
fresh()
code, out = nightly()
calls = duplicity_calls()
actions = [cmd[1] for cmd, _ in calls]
check("the nightly backup runs", code == 0 and actions == ["collection-status", "full", "remove-older-than", "cleanup"], repr((code, out, actions)))
check("each duplicity call of the nightly backup gets TMPDIR=/var/lib/mailinabox/backup-tmp", all_get_tmp(calls), repr([env.get("TMPDIR") for _, env in calls]))
tmpdirs = {env.get("TMPDIR") or "" for _, env in calls}
check("the path given to duplicity is not in STORAGE_ROOT",
	bool(tmpdirs) and all(t and os.path.commonpath([os.path.realpath(t), os.path.realpath(ROOT)]) != os.path.realpath(ROOT) for t in tmpdirs), repr(tmpdirs))
check("nothing new in STORAGE_ROOT/backup", sorted(os.listdir(BACKUP)) == ["encrypted", "secret_key.txt"], repr(sorted(os.listdir(BACKUP))))
full = calls[1][0] if len(calls) > 1 else []
check("--volsize unchanged", "--volsize" in full and full[full.index("--volsize") + 1] == "250", repr(full))
check("the passphrase is passed as before", all(env.get("PASSPHRASE") == "A" * 60 for _, env in calls))

CALLS.clear()
backup.run_duplicity_verification()
check("verify gets TMPDIR", all_get_tmp(duplicity_calls()), repr(CALLS))
CALLS.clear()
backup.run_duplicity_restore(["--file-to-restore", "mail", os.path.join(BASE, "restored")])
check("restore gets TMPDIR", all_get_tmp(duplicity_calls()), repr(CALLS))
CALLS.clear()
backup.backup_status(ENV)
check("the status query gets TMPDIR", all_get_tmp(duplicity_calls()), repr(CALLS))

out = io.StringIO()
with contextlib.redirect_stdout(out):
	backup.print_duplicity_command()
exports = dict(line[len("export "):].split("=", 1) for line in out.getvalue().splitlines() if line.startswith("export "))
check("--duplicity-command prints TMPDIR", shlex.split(exports.get("TMPDIR", "''")) == [TMP], repr(out.getvalue()))
check("--duplicity-command prints no other new variable", sorted(exports) == ["PASSPHRASE", "TMPDIR"], repr(sorted(exports)))

# The directory itself.
fresh()
backup.get_duplicity_env_vars(ENV)
st = os.lstat(TMP) if os.path.lexists(TMP) else None
check("backup-tmp is made: a directory of root's own, mode 0700",
	st is not None and stat.S_ISDIR(st.st_mode) and st.st_uid == utils.ROOT_DIR_OWNER and stat.S_IMODE(st.st_mode) == 0o700, repr(st))
fresh()
os.mkdir(TMP, 0o755)
os.chmod(TMP, 0o755)
backup.get_duplicity_env_vars(ENV)
check("an existing backup-tmp of root's own gets mode 0700", stat.S_IMODE(os.lstat(TMP).st_mode) == 0o700, oct(os.lstat(TMP).st_mode))
for mode in (0o775, 0o777):
	fresh()
	os.mkdir(TMP)
	os.chmod(TMP, mode)
	refused("backup-tmp with mode %o" % mode)
	check("backup-tmp with mode %o: mode left as it is" % mode, stat.S_IMODE(os.lstat(TMP).st_mode) == mode, oct(os.lstat(TMP).st_mode))
fresh()
write(TMP)
refused("a file as backup-tmp")
fresh()
os.chmod(VARMIAB, 0o775)
refused("a group-writable /var/lib/mailinabox")
check("a group-writable /var/lib/mailinabox: no backup-tmp made in it", not os.path.lexists(TMP), repr(os.listdir(VARMIAB)))

# Symbolic links: not followed, not cleaned up.
fresh()
os.chmod(OUTSIDE, 0o755)
os.mkdir(os.path.join(OUTSIDE, "duplicity-old-tempdir"))
write(os.path.join(OUTSIDE, "duplicity-old-tempdir", "mktemp-1"))
age(os.path.join(OUTSIDE, "duplicity-old-tempdir"))
os.symlink(OUTSIDE, TMP)
refused("a symbolic link as backup-tmp")
check("a symbolic link as backup-tmp: its target unchanged",
	os.path.islink(TMP) and stat.S_IMODE(os.stat(OUTSIDE).st_mode) == 0o755
	and os.path.exists(os.path.join(OUTSIDE, "duplicity-old-tempdir", "mktemp-1")), repr(os.listdir(OUTSIDE)))
fresh()
os.rmdir(VARMIAB)
os.symlink(OUTSIDE, VARMIAB)
refused("a symbolic link as /var/lib/mailinabox")
check("a symbolic link as /var/lib/mailinabox: nothing made in its target", os.listdir(OUTSIDE) == [], repr(os.listdir(OUTSIDE)))

# The saved status, opened by the same code.
fresh()
try:
	fd = OPEN_STATUS_DIR(create=True) if HAS_FS_ROOT else None
except OSError as e:
	fd = None
	print("  (%s)" % e)
if fd is not None:
	os.close(fd)
st = os.lstat(os.path.join(VARMIAB, "backup-status")) if os.path.lexists(os.path.join(VARMIAB, "backup-status")) else None
check("the status directory is still made, mode 0700", st is not None and stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o700, repr(st))

# Leftovers of a killed duplicity.
fresh()
os.mkdir(TMP, 0o700)
victim = os.path.join(OUTSIDE, "victim")
write(victim, "keep me")
os.mkdir(os.path.join(OUTSIDE, "linked"))
write(os.path.join(OUTSIDE, "linked", "file"), "keep me")


def make(name, files=(), link_to=None):
	p = os.path.join(TMP, name)
	os.mkdir(p)
	for n in files:
		write(os.path.join(p, n), "volume")
	if link_to:
		os.symlink(link_to, os.path.join(p, "link"))
	return p


stale = make("duplicity-k3j2_x1-tempdir", ("mktemp-a1-1", "mktemp-a1-2"), link_to=victim)
os.mkdir(os.path.join(stale, "sub"))
write(os.path.join(stale, "sub", "f"))
age(stale)
stale2 = make("duplicity-zz-tempdir", ())
age(stale2)
fresh_one = make("duplicity-new1-tempdir", ("mktemp-b1-1",))
busy = make("duplicity-busy-tempdir", ("mktemp-c1-1", "mktemp-c1-2"))
age(busy)
os.utime(os.path.join(busy, "mktemp-c1-2"))  # a volume written just now
other = make("other-dir", ("x",))
age(other)
write(os.path.join(TMP, "keep.txt"))
write(os.path.join(TMP, "duplicity-file-tempdir"))
os.symlink(os.path.join(OUTSIDE, "linked"), os.path.join(TMP, "duplicity-link-tempdir"))
for n in ("keep.txt", "duplicity-file-tempdir", "duplicity-link-tempdir"):
	os.utime(os.path.join(TMP, n), (OLD, OLD), follow_symlinks=False)

code, out = nightly()
left = sorted(os.listdir(TMP))
check("leftovers: the nightly backup runs", code == 0 and len(duplicity_calls()) == 4, repr((code, out)))
check("leftovers: old duplicity-*-tempdir directories removed", not os.path.lexists(stale) and not os.path.lexists(stale2), repr(left))
check("leftovers: a link in a removed one not followed", os.path.isfile(victim) and read(victim) == "keep me")
check("leftovers: a recent one stays", os.path.isdir(fresh_one), repr(left))
check("leftovers: an old one with a file changed just now stays", os.path.isdir(busy) and len(os.listdir(busy)) == 2, repr(left))
check("leftovers: other entries stay", os.path.isdir(other) and os.path.isfile(os.path.join(TMP, "keep.txt"))
	and os.path.isfile(os.path.join(TMP, "duplicity-file-tempdir")), repr(left))
check("leftovers: a link with that name stays, its target unchanged",
	os.path.islink(os.path.join(TMP, "duplicity-link-tempdir")) and os.path.isfile(os.path.join(OUTSIDE, "linked", "file")), repr(left))

shutil.rmtree(BASE)
if FAILED:
	print("%d case(s) failed" % len(FAILED))
	sys.exit(1)
print("all cases passed")
