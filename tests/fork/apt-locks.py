#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Offline test of the wait for other package runs -- python3 stdlib only, no
box needed (B248).

On a new machine Ubuntu's first unattended-upgrade can hold the apt locks
longer than the 10 minutes that setup waited; a migration then stopped in
setup, over SSH with the old box's mail off already. This test runs
wait_for_apt_locks (setup/functions.sh) and wait_local_updates
(tools/migrate-to-2604.sh) in bash, with stand-ins for python3 (the lock
test), pgrep and sleep, and checks:

  * they go on as soon as the locks are free, and say every five minutes
    that they still wait;
  * they give up after an hour, with a failure;
  * wait_local_updates also waits for an unattended-upgrade that holds no
    lock at the moment;
  * the migration waits before it asks whether to stop the old box, and
    again after the answer, before it stops it; it looks at the old box
    after every wait, and does not stop it while its own package updates
    run or during a backup there; the rehearsal waits before
    its time is taken, and the tool's own package installation waits;
  * the facts that both tools read (the migration on the old box) see a
    package run by its locks, also one started by hand, and the oneshot
    units of apt-daily while they run ("activating"); no lock file is no
    lock, no file is created or changed, no lock is kept, and without a
    working python3 the rest of the facts is still read; an old bash with a
    full /tmp changes nothing in that (B254).

  tests/fork/apt-locks.py

Exit code: 0 = all cases pass, 1 = a case failed (printed).
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
FAILED = []


def check(name, got, want):
	ok = got == want
	print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else ": want %r, got %r" % (want, got)))
	if not ok:
		FAILED.append(name)


def read(path):
	with open(os.path.join(HERE, "..", "..", path), encoding="utf-8") as f:
		return f.read()


def func(src, name):
	m = re.search(r"^(?:function )?%s(?:\(\))? \{.*?^\}\n" % re.escape(name), src, re.M | re.S)
	if not m:
		print("FAIL function %s not found" % name)
		sys.exit(1)
	return m.group(0)


FUNCS = read("setup/functions.sh")
MIGRATE = read("tools/migrate-to-2604.sh")
INPLACE = read("tools/upgrade-in-place-to-2604.sh")

# python3 (the lock test) fails LOCKED times, pgrep finds a run BUSY times.
STUBS = """
polls=0; busy=0; slept=0
python3() { cat > /dev/null; polls=$((polls + 1)); [ "$polls" -gt "$LOCKED" ]; }
pgrep() { busy=$((busy + 1)); [ "$busy" -le "$BUSY" ]; }
sleep() { slept=$((slept + $1)); }
say() { echo "$*"; }
die() { echo "DIED: $*"; exit 1; }
"""


def run(body, locked=0, busy=0):
	with tempfile.TemporaryDirectory() as d:
		p = subprocess.run(["bash", "-c", "set -euo pipefail\n" + STUBS + body + '\necho "went on after $slept s"\n'],
			stdin=subprocess.DEVNULL, capture_output=True, text=True, env=dict(os.environ, LOCKED=str(locked), BUSY=str(busy), TMPDIR=d))
	return p.returncode, p.stdout + p.stderr


setup = func(FUNCS, "wait_for_apt_locks") + "wait_for_apt_locks\n"
rc, out = run(setup)
check("setup, locks free: goes on at once, silent", (rc, out), (0, "went on after 0 s\n"))
rc, out = run(setup, locked=160)
check("setup, locked for 13 min 20 s: goes on then", (rc, "went on after 800 s" in out), (0, True))
check("setup: says that it waits, and still waits every 5 minutes",
	(out.count("Waiting for another package run"), re.findall(r"for (\d+) minutes now", out)), (1, ["5", "10"]))
rc, out = run(setup, locked=10**6)
check("setup, never free: gives up after an hour", (rc, "still locked after 60 minutes" in out, "went on" in out), (1, True, False))
check("setup: apt-get itself waits as long for the dpkg locks", "DPkg::Lock::Timeout=3600" in func(FUNCS, "apt_get_noninteractive"), True)

check("apt_locks_free is the same in both tools", func(MIGRATE, "apt_locks_free") == func(INPLACE, "apt_locks_free"), True)
local = func(MIGRATE, "apt_locks_free") + func(MIGRATE, "wait_local_updates") + "wait_local_updates\n"
rc, out = run(local)
check("migration, no package run: goes on at once, silent", (rc, out), (0, "went on after 0 s\n"))
rc, out = run(local, locked=80)
check("migration, locked for 13 min 20 s: goes on then",
	(rc, "went on after 800 s" in out, "nothing was stopped yet" in out, re.findall(r"for (\d+) min now", out)), (0, True, True, ["5", "10"]))
rc, out = run(local, busy=3)
check("migration, unattended-upgrade between two locks: waits for it", (rc, "went on after 30 s" in out), (0, True))
rc, out = run(local, locked=10**6)
check("migration, never free: gives up after an hour, nothing stopped",
	(rc, "DIED" in out, "Nothing was stopped yet" in out, "went on" in out), (1, True, True, False))

# phase_stop_old itself: updates start while the question is open.
STOP = """
section() { :; }; handle_old_queue() { :; }; session_check() { :; }
OLD_FROM=${OLD_FROM:-999999}; OLD_TO=${OLD_TO:-999999}; BAK_FROM=${BAK_FROM:-999999}; BAK_TO=${BAK_TO:-999999}
during() { [ "$slept" -ge "$1" ] && [ "$slept" -lt "$2" ]; }
read_old_facts() { OLD[APT_BUSY]=0; if during "$OLD_FROM" "$OLD_TO"; then OLD[APT_BUSY]=1; fi; }
wait_backup_done() { BACKUP_WAITED=; while during "$BAK_FROM" "$BAK_TO"; do BACKUP_WAITED=1; sleep 30; done; }
confirm() { echo "ASKED"; polls=0; LOCKED=$LATER; }
state_get() { :; }; state_set() { :; }; phase_mark_done() { :; }; wait_quiet() { :; }
stop_old_units() { echo "STOPPED after $slept s"; }
declare -A OLD=([ACTIVE_UNITS]=postfix.service); NET_BLOCKERS=(); ASSUME_YES=; SWITCH_OVER=; SKIP_NETWORK_CHECKS=; OLD_HOST=old
STATE_DIR=$TMPDIR
"""
pre = "".join(func(MIGRATE, f) for f in ("apt_locks_free", "wait_local_updates", "refuse_during_old_updates", "wait_until_idle", "phase_stop_old")) + STOP
for later, want in ((0, "STOPPED after 0 s"), (80, "STOPPED after 800 s")):
	rc, out = run("LATER=%d\n" % later + pre + "phase_stop_old\n")
	check("migration, updates that start while it asks (%d polls): stopped after them" % later, (rc, want in out, out.count("Waiting")), (0, True, 1 if later else 0))
rc, out = run("LATER=0\n" + pre + "phase_stop_old\n", locked=80)
check("migration, updates already running: waits before it asks", (rc, 0 < out.find("Waiting") < out.find("ASKED") < out.find("STOPPED")), (0, True))
rc, out = run("LATER=0\n" + pre + "NET_BLOCKERS=('port 25 is closed')\nphase_stop_old\n", locked=80)
check("migration, a network blocker: said at once, without the wait", (rc, "DIED" in out, "Waiting" in out), (1, True, False))
# The old box's own updates (seconds 300 to 5000) or backup start while the tool waits for this machine's.
for name, later, locked in (("before it asks", 0, 80), ("after the answer", 80, 0)):
	rc, out = run("LATER=%d OLD_FROM=300 OLD_TO=5000\n" % later + pre + "phase_stop_old\n", locked=locked)
	check("migration, the old box's updates start during the wait %s: not stopped" % name,
		(rc, "Package updates are running on the old box" in out, "STOPPED" in out), (1, True, False))
	rc, out = run("LATER=%d BAK_FROM=300 BAK_TO=1200\n" % later + pre + "phase_stop_old\n", locked=locked)
	check("migration, a backup on the old box starts during the wait %s: stopped after it" % name, (rc, "STOPPED after 1220 s" in out or "STOPPED after 1200 s" in out), (0, True))
rc, out = run("LATER=0 OLD_FROM=0 OLD_TO=5000\n" + pre + "phase_stop_old\n", locked=80)
check("migration, the old box's updates already running: said at once, without the wait", (rc, "Waiting" in out, "STOPPED" in out), (1, False, False))
reh = func(MIGRATE, "do_rehearsal")
check("rehearsal: waits before its setup run", 0 < reh.find("\twait_local_updates\n") < reh.find("\tprepare_machine\n"), True)
inst = func(MIGRATE, "install_packages")
check("the tool's own installation waits", 0 < inst.find("\twait_local_updates\n") < inst.find("apt-get"), True)

# The facts themselves (B254): read_old_facts and read_facts with the whole
# FACTS_SCRIPT, the lock files and mailinabox.conf in a directory of the test,
# and stand-ins in PATH for systemctl (is-active as systemd answers it),
# pgrep, timedatectl and, for a python3 that does not work, python3. FULL_TMP is
# a bash that, as before 5.1, needs a temporary file for a here-document, and
# cannot write one.
LOCKS = ("lib/dpkg/lock-frontend", "lib/dpkg/lock", "lib/apt/lists/lock", "cache/apt/archives/lock")
BIN = {
	"systemctl": """[ "$1" = is-active ] || exit 0
shift; quiet=; rc=3
if [ "$1" = --quiet ]; then quiet=1; shift; fi
for u; do
	s=inactive
	if [ "$u" = apt-daily-upgrade.service ]; then s=$UNIT; fi
	[ -n "$quiet" ] || echo "$s"
	if [ "$s" = active ]; then rc=0; fi
done
exit $rc
""",
	"pgrep": "exit $PGREP\n",
	"timedatectl": "exit 0\n",
}
BASH = shutil.which("bash")
FULL_TMP = {"bash": "trap '' XFSZ; ulimit -f 0; BASH_COMPAT=5.0; export BASH_COMPAT\nexec %s \"$@\"\n" % BASH}
HOLD = """import fcntl, sys
f = open(sys.argv[1], "r+")
fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
print("held", flush=True)
sys.stdin.read()
"""


def script_var(src, name):
	return re.search(r"^%s=.*?^EOF\n\)\"?\n" % name, src, re.M | re.S).group(0)


def facts(src, reader, arr, files=LOCKS, hold=None, unit="inactive", pgrep=1, python=None, stubs=None, then=""):
	# Returns (the facts that count here, output, the lock files are as before and free).
	with tempfile.TemporaryDirectory() as d:
		os.makedirs(os.path.join(d, "bin"))
		for name, text in dict(BIN, **({} if python is None else {"python3": "exit %d\n" % python}), **(stubs or {})).items():
			with open(os.path.join(d, "bin", name), "w", encoding="utf-8") as f:
				f.write("#!/bin/sh\n" + text)
			os.chmod(os.path.join(d, "bin", name), 0o755)
		for name in LOCKS:
			os.makedirs(os.path.dirname(os.path.join(d, name)), exist_ok=True)
		for name in files:
			with open(os.path.join(d, name), "w", encoding="utf-8") as f:
				f.write("as it was\n")
		with open(os.path.join(d, "mailinabox.conf"), "w", encoding="utf-8") as f:
			f.write("STORAGE_ROOT=%s/data\n" % d)
		body = "".join(script_var(src, v) for v in ("BACKUP_PIDS_SCRIPT", "FACTS_SCRIPT")) \
			+ "".join(func(src, f) for f in ("script_with_vars", "local_bash", "load_kv", "apt_locks_free", reader))
		for a, b in (("/var/lib/", "/lib/"), ("/var/cache/", "/cache/"), ("/etc/mailinabox.conf", "/mailinabox.conf")):
			body = body.replace(a, d + b)
		body = "set -euo pipefail\nsay() { echo \"$*\"; }; die() { echo \"DIED: $*\"; exit 1; }\n" \
			+ "remote_bash() { local_bash \"$@\"; }; check_old_values() { :; }; declare -A %s=()\n" % arr + body \
			+ (then or '%s\necho "BUSY=${%s[APT_BUSY]:-} BACKUP=${%s[BACKUP_RUNNING]:-missing}"\n' % (reader, arr, arr))
		holder = None
		if hold:
			holder = subprocess.Popen([sys.executable, "-I", "-c", HOLD, os.path.join(d, hold)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
			holder.stdout.readline()
		try:
			p = subprocess.run([BASH, "-c", body], capture_output=True, text=True, timeout=60,
				env=dict(os.environ, PATH=os.path.join(d, "bin") + ":" + os.environ["PATH"], UNIT=unit, PGREP=str(pgrep)))
		finally:
			if holder:
				holder.communicate()
		clean = True
		for name in LOCKS:
			path = os.path.join(d, name)
			if name not in files:
				clean = clean and not os.path.exists(path)
				continue
			with open(path, encoding="utf-8") as f:
				clean = clean and f.read() == "as it was\n"
			clean = clean and subprocess.run([sys.executable, "-I", "-c", HOLD, path], input="", capture_output=True, text=True).stdout == "held\n"
	m = re.search(r"BUSY=(\S*) BACKUP=([01])$", p.stdout, re.M)
	return (m.group(1) if m else "no facts: %r" % (p.stdout + p.stderr)), p.stdout + p.stderr, clean


p = subprocess.run(["sh", "-c", FULL_TMP["bash"], "sh", "-c", "cat <<< text"], stdin=subprocess.DEVNULL, capture_output=True, text=True)
check("facts: the stand-in for an old bash with a full /tmp cannot do a here-document", (p.returncode, p.stdout, "cannot create temp file" in p.stderr), (1, "", True))
for tool, src, reader, arr in (("migration", MIGRATE, "read_old_facts", "OLD"), ("in-place", INPLACE, "read_facts", "F")):
	r = facts(src, reader, arr)
	check("facts, %s: free locks, no package run; the files unchanged, no lock kept" % tool, (r[0], r[2]), ("", True))
	r = facts(src, reader, arr, files=())
	check("facts, %s: no lock files, no package run; none created" % tool, (r[0], r[2]), ("", True))
	for name in LOCKS:
		r = facts(src, reader, arr, hold=name)
		check("facts, %s: %s held by another process: a package run" % (tool, name), (r[0], r[2]), ("1", True))
	r = facts(src, reader, arr, files=LOCKS[1:2], hold=LOCKS[1])
	check("facts, %s: only an old dpkg's lock file, held: a package run" % tool, (r[0], r[2]), ("1", True))
	for unit, want in (("activating", "1"), ("active", "1"), ("deactivating", "1"), ("inactive", ""), ("failed", "")):
		check("facts, %s: apt-daily-upgrade.service %s" % (tool, unit), facts(src, reader, arr, unit=unit)[0], want)
	check("facts, %s: an unattended-upgrade process" % tool, facts(src, reader, arr, pgrep=0)[0], "1")
	for python, why in ((127, "missing"), (2, "too old"), (1, "broken")):
		check("facts, %s: python3 %s: the locks are not looked at, the rest is read" % (tool, why), facts(src, reader, arr, hold=LOCKS[0], python=python)[0], "")
	for hold, want in ((None, ""), (LOCKS[0], "1")):
		r = facts(src, reader, arr, hold=hold, stubs=FULL_TMP)
		check("facts, %s: an old bash and a full /tmp, %s" % (tool, "a lock held: a package run" if hold else "free locks: no package run"), (r[0], r[2]), (want, True))
	check("facts, %s: python3 missing: the units still count" % tool, facts(src, reader, arr, unit="activating", python=127)[0], "1")

# What the tools say then, with the real facts.
rc_out = facts(MIGRATE, "read_old_facts", "OLD", hold=LOCKS[0], then=func(MIGRATE, "refuse_during_old_updates") + "refuse_during_old_updates\necho STOPPED\n")[1]
check("migration, apt by hand on the old box: refused, nothing stopped",
	[x in rc_out for x in ("DIED", "Package updates are running on the old box", "by hand", "Nothing was stopped yet", "STOPPED")], [True] * 4 + [False])
rc_out = facts(INPLACE, "read_facts", "F", hold=LOCKS[0],
	then="quiesce_units() { :; }; state_get() { :; }; wait_backup_done() { echo STOPPED; exit 0; }\n" + func(INPLACE, "stop_mail") + "stop_mail\n")[1]
check("in-place, apt by hand: refused, nothing stopped",
	[x in rc_out for x in ("DIED", "Package updates are running", "by hand", "Nothing was stopped yet", "STOPPED")], [True] * 4 + [False])

if FAILED:
	print("%d failed" % len(FAILED))
	sys.exit(1)
print("all cases pass")
