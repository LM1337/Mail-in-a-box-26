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
    its time is taken, and the tool's own package installation waits.

  tests/fork/apt-locks.py

Exit code: 0 = all cases pass, 1 = a case failed (printed).
"""

import os
import re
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
			capture_output=True, text=True, env=dict(os.environ, LOCKED=str(locked), BUSY=str(busy), TMPDIR=d))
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

if FAILED:
	print("%d failed" % len(FAILED))
	sys.exit(1)
print("all cases pass")
