#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Offline test of the restore of tools/migrate-to-2604.sh --from-backup (B241)
-- python3 stdlib and bash only, no box needed.

duplicity 3 restores only into an empty directory. The tool restored into
$STORAGE_ROOT itself, where its own marker already was, so --from-backup never
worked with Ubuntu 26.04's duplicity. This test runs phase_restore, taken from
the tool, with a stand-in for duplicity that refuses such a directory in the
same way, and checks that the data arrives

  * with the marker, and with lost+found of a disk of its own, in place;
  * after a restore that was interrupted, with what it left behind;
  * after an interruption while the entries were moved up, or after that and
    before the phase was done, without a second restore.

  tests/fork/restore-from-backup.py

Exit code: 0 = all cases pass, 1 = a case failed (printed).
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = open(os.path.join(HERE, "..", "..", "tools", "migrate-to-2604.sh"), encoding="utf-8").read()
FAILED = []

DUPLICITY = r"""#!/bin/bash
# As duplicity 3.0.6.3: "restore ... URL TARGET", exit code 11 for a target
# that exists and is not empty, with --force or without.
target=${*: -1}
echo restore >> "$T/calls"
if [ -e "$target" ] && [ -n "$(ls -A "$target")" ]; then echo "Restore destination $target is not empty" >&2; exit 11; fi
[ -d "$TMPDIR" ] || exit 1
mkdir -p "$target/mail/mailboxes" "$target/ssl"
echo mails > "$target/mail/mailboxes/m"
if [ -n "${KILLED:-}" ]; then exit 130; fi
echo key > "$target/ssl/k"; echo x > "$target/.hidden"; echo v > "$target/mailinabox.version"
chmod 750 "$target"
"""

STUBS = r"""
say() { :; }; warn() { echo "WARN $*"; }; section() { :; }
die() { echo "DIE $*"; exit 1; }
state_get() { cat "$T/state-$1" 2> /dev/null || true; }
state_set() { printf %s "$2" > "$T/state-$1"; }
phase_mark_done() { echo "done $1" >> "$T/calls"; }
write_marker() { echo "$2" > "$1/$MARKER"; }
backup_passphrase() { echo pass; }
backup_dir_open() { BACKUP_DIR=$STORAGE_ROOT/backup; }
backup_dir_close() { :; }
STORAGE_ROOT=$T/user-data STATE_DIR=$T STORAGE_USER=$(id -un) BACKUP_KEY=$T/key FROM_BACKUP=file:///x
export T
"""


def check(name, got, want):
	ok = got == want
	print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else ": want %r, got %r" % (want, got)))
	if not ok:
		FAILED.append(name)


def tree(d):
	return sorted(os.path.relpath(os.path.join(p, f), d) for p, _, fs in os.walk(d) for f in fs)


def run(d, extra=""):
	m = re.search(r"^phase_restore\(\) \{.*?^\}\n", SRC, re.S | re.M)
	consts = "\n".join(re.findall(r"^(?:MARKER|RESTORE_DIR)=.*$", SRC, re.M)) + "\n"
	p = subprocess.run(["bash", "-c", "set -euo pipefail\nT=%s\n" % d + consts + STUBS + extra + m.group(0) + "phase_restore\n"],
		capture_output=True, text=True, env=dict(os.environ, PATH=d + "/bin:" + os.environ["PATH"]))
	calls = open(d + "/calls").read().split("\n")[:-1] if os.path.exists(d + "/calls") else []
	return p.returncode, p.stdout + p.stderr, calls


WANT = [".hidden", ".migrate-to-2604", "backup/secret_key.txt", "mail/mailboxes/m", "mailinabox.version", "ssl/k"]


def case(name, prepare=None, before="", want_calls=("restore", "done restore")):
	d = tempfile.mkdtemp()
	try:
		os.makedirs(d + "/bin")
		os.makedirs(d + "/user-data")
		for f, content in (("bin/duplicity", DUPLICITY), ("key", "k" * 43 + "\n"), ("user-data/.migrate-to-2604", "backup:x\n"), ("state-TARGET_OWNER", "backup:x")):
			with open(os.path.join(d, f), "w") as fh:
				fh.write(content)
		os.chmod(d + "/bin/duplicity", 0o755)
		if prepare:
			prepare(d)
		if before:
			rc, out, _ = run(d, before)
			check(name + ": the first run stops", rc != 0, True)
			os.unlink(d + "/calls")
		rc, out, calls = run(d)
		check(name + ": ends well", (rc, out), (0, ""))
		check(name + ": everything in place, nothing else", tree(d + "/user-data"), WANT)
		check(name + ": calls", calls, list(want_calls))
		check(name + ": mode of the directory as in the backup", oct(os.stat(d + "/user-data").st_mode & 0o777), "0o750")
		check(name + ": no directory left", [f for f in os.listdir(d + "/user-data") if "restore" in f] + [f for f in os.listdir(d) if f == "duplicity-tmp"], [])
	finally:
		shutil.rmtree(d)


def main():
	case("fresh")
	case("disk of its own", prepare=lambda d: os.mkdir(d + "/user-data/lost+found"))
	case("restore interrupted", before="export KILLED=1\n")
	# mv fails at the second entry: some are up, the rest is not.
	case("move interrupted", before='n=0\nmv() { n=$((n + 1)); [ "$n" -lt 2 ] || return 1; command mv "$@"; }\n', want_calls=("done restore",))
	# Everything is in place, but the run stops before the phase is done; also
	# with the empty directory still there.
	case("stopped before the end", before="write_marker() { exit 1; }\n", want_calls=("done restore",))
	case("stopped before the directory was removed", before='rm() { [ "${*: -1}" != "$T/user-data/$RESTORE_DIR" ] || [ ! -e "$T/state-RESTORED_INTO" ] || exit 1; command rm "$@"; }\n', want_calls=("done restore",))
	print("%d failed" % len(FAILED) if FAILED else "all passed")
	return 1 if FAILED else 0


if __name__ == "__main__":
	sys.exit(main())
