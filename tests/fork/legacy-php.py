#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Offline test of the old PHP for the Nextcloud upgrade steps and of what
belongs to it in setup and in the tools (B239, B240, B242) -- python3 stdlib
and bash only, no box needed. The shell functions are taken from the scripts
and run with stand-ins for apt-get, dpkg and the like. It checks:

  * setup/nextcloud.sh and both tools name the same packages, and the check in
    the tools (legacy_php_check) is the same text in both;
  * install_legacy_php lets libpcre2 come from deb.sury.org only while it
    installs, also when that fails, and runs before the old code is removed;
  * sury_packages_to_ubuntu recognises the builds of deb.sury.org by all three
    forms of their versions, leaves the allow-list and Ubuntu's packages
    alone, keeps the "automatically installed" marks, and does nothing when
    apt would remove a package;
  * legacy_php_check asks only for Nextcloud 26 to 31, blocks when the
    packages do not fit, only warns without the package lists, and removes its
    directory;
  * the in-place tool, started again from a download after setup stopped, goes
    on with the release of the download, not with the setup that failed;
  * apt_get_quiet configures a package that was left half-configured and
    repeats the command once, and only then.

  tests/fork/legacy-php.py [--live]

With --live it also asks the real repositories (about 25 MB of package lists)
whether the packages can be installed on Ubuntu 26.04 today.

Exit code: 0 = all cases pass, 1 = a case failed (printed).
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
FAILED = []


def check(name, got, want=True):
	ok = got == want
	print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else ": want %r, got %r" % (want, got)))
	if not ok:
		FAILED.append(name)


def read(path):
	with open(os.path.join(ROOT, path), encoding="utf-8") as f:
		return f.read()


def func(src, name):
	m = re.search(r"^(?:function )?%s(?:\(\))? \{.*?^\}\n" % name, src, re.S | re.M)
	if not m:
		check("%s found" % name, False)
		sys.exit(1)
	return m.group(0)


def var(src, name):
	return re.search(r"^%s=(\"[^\"]*\"|\S+)" % name, src, re.M).group(1).strip('"')


def bash(script, stubs=None, env=None):
	"""Run SCRIPT with the stand-ins STUBS (name -> bash code) first in PATH."""
	d = tempfile.mkdtemp()
	try:
		for name, code in (stubs or {}).items():
			with open(os.path.join(d, name), "w") as f:
				f.write("#!/bin/bash\n" + code)
			os.chmod(os.path.join(d, name), 0o755)
		p = subprocess.run(["bash", "-c", "set -euo pipefail\n" + script], capture_output=True, text=True,
			env=dict(os.environ, PATH=d + ":" + os.environ["PATH"], T=d, **(env or {})))
		calls = ""
		if os.path.exists(d + "/calls"):
			with open(d + "/calls") as f:
				calls = f.read()
		return p.returncode, p.stdout + p.stderr, calls, sorted(os.listdir(d))
	finally:
		shutil.rmtree(d)


FUNCS = read("setup/functions.sh")
SYSTEM = read("setup/system.sh")
NC = read("setup/nextcloud.sh")
TOOLS = {n: read("tools/" + n) for n in ("upgrade-in-place-to-2604.sh", "migrate-to-2604.sh")}
VERS = "PHP_VER=%s\nPHP_LEGACY_VER=%s\n" % (var(FUNCS, "PHP_VER"), var(FUNCS, "PHP_LEGACY_VER"))


def lists():
	for name, src in TOOLS.items():
		for v in ("LEGACY_PHP_LIBS", "LEGACY_PHP_MODULES"):
			check("%s: %s as in setup/nextcloud.sh" % (name, v), var(src, v), var(NC, v))
		for v in ("PHP_VER", "PHP_LEGACY_VER"):
			check("%s: %s as in setup/functions.sh" % (name, v), var(src, v), var(FUNCS, v))
	a, b = (func(src, "legacy_php_check") for src in TOOLS.values())
	check("legacy_php_check is the same in both tools", a == b)
	pin = re.search(r"^Package: (php-common .*)$", SYSTEM, re.M).group(1)
	check("the tools' pins have the allow-list of setup/system.sh",
		pin.replace("{", "").replace("}", "") in a)
	inst = func(NC, "InstallNextcloud")
	check("PHP is installed before the download (which would stay in /tmp) and before the old code is removed",
		0 < inst.find("install_legacy_php\n") < inst.find("$(mktemp -d)") < inst.find("rm -rf /usr/local/lib/owncloud\n"))
	check("the libraries go back after the old PHP is purged",
		0 < NC.find('purge "php${PHP_LEGACY_VER}*"') < NC.find("\nsury_packages_to_ubuntu\n"))
	check("setup/system.sh removes left pins before it moves packages back",
		0 < SYSTEM.find('rm -f "$SURY_LEGACY_PINS"') < SYSTEM.find("\nsury_packages_to_ubuntu\n") < SYSTEM.find("\napt_get_quiet upgrade\n"))


def install():
	pre = VERS + "SURY_LEGACY_PINS=$T/pins\n" + "\n".join(re.findall(r"^LEGACY_PHP_\w+=.*$", NC, re.M)) + "\n" + func(NC, "install_legacy_php")
	pre += 'mkdir -p "$T/w/tools"; printf "#!/bin/sh\\n" > "$T/w/tools/editconf.py"; chmod 755 "$T/w/tools/editconf.py"; cd "$T/w"\n'
	rc, out, calls, files = bash(pre + 'apt_install() { echo "$*" >> "$T/calls"; cat "$T/pins" >> "$T/calls"; }\ninstall_legacy_php\n')
	check("install: ends well", rc, 0)
	check("install: all modules", calls.split("\n")[0].split(), ["php8.2-" + m for m in var(NC, "LEGACY_PHP_MODULES").split()])
	check("install: libpcre2 allowed while apt runs", "Package: libpcre2-*\nPin: origin packages.sury.org\nPin-Priority: 500\n" in calls)
	check("install: the pins are gone afterwards", "pins" in files, False)
	rc, out, calls, files = bash(pre + 'apt_install() { exit 100; }\ninstall_legacy_php\necho went on\n')
	check("install fails: setup stops with apt's exit code", (rc, "went on" in out), (100, False))
	check("install fails: the pins are gone", "pins" in files, False)
	pre = func(NC, "needs_legacy_php")
	got = [v for v in ("", "25.0.1", "26.0.13.1", "27.1.11.3", "31.0.9", "32.0.3", "33.0.0", "34.0.1")
		if bash("CURRENT_NEXTCLOUD_VER='%s'\n%sneeds_legacy_php\n" % (v, pre))[0] == 0]
	check("steps with the old PHP", got, ["26.0.13.1", "27.1.11.3", "31.0.9"])


def to_ubuntu():
	installed = """ii php-common 2:108+debsuryorg26.04.1+1
ii php8.5-imap 3:1.0.3-4+debsuryorg26.04.1+1
ii php8.2-cli 8.2.37-1+debsuryorg26.04.1+1
ii libpcre2-8-0 10.49-1+debsuryorg26.04.1+1
ii libgd3 2.3.3-17+debsuryorg26.04.1+php+2
ii libgd-tools 2.3.3-13+0~20260101.23+ubuntu26.04~1.gbp1a2b3c
ii php8.5-xml 8.5.1-1+ubuntu26.04.1+deb.sury.org+1
ii libpcre2-posix3 10.46-1ubuntu0.1
rc php8.0-cli 8.0.30-1+ubuntu24.04.1+deb.sury.org+1
ii only-sury 1-1+debsuryorg26.04.1+1
"""
	stubs = {
		"dpkg-query": "cat <<'X'\n%sX\n" % installed,
		"apt-cache": """echo "$2 | 99-1+debsuryorg26.04.1+1 | https://packages.sury.org/php resolute/main amd64 Packages"
[ "$2" = only-sury ] || { echo "$2 | 10.46-1ubuntu0.1 | http://archive resolute-security/main amd64 Packages"
echo "$2 | 10.46-1build1 | http://archive resolute/main amd64 Packages"; }
""",
		"apt-get": 'if [ -n "${REMV:-}" ]; then echo "Remv some-package"; fi\n',
		"apt-mark": 'if [ "$1" = showauto ]; then echo libgd3; else echo "mark $*" >> "$T/calls"; fi\n',
	}
	pre = VERS + func(FUNCS, "sury_packages_to_ubuntu") + 'apt_get_quiet() { echo "apt $*" >> "$T/calls"; }\nhide_output() { "$@"; }\n'
	# T is only set for the script; the stand-ins get it from there.
	rc, out, calls, _ = bash("export T\n" + pre + "sury_packages_to_ubuntu\n", stubs)
	check("back to Ubuntu: exactly the builds that are not on the allow-list", calls.split("\n")[0],
		"apt install --allow-downgrades libpcre2-8-0=10.46-1ubuntu0.1 libgd3=10.46-1ubuntu0.1 libgd-tools=10.46-1ubuntu0.1 php8.5-xml=10.46-1ubuntu0.1")
	check("back to Ubuntu: automatic packages stay automatic", calls.split("\n")[1:], ["mark auto libgd3", ""])
	rc, out, calls, _ = bash("export T REMV=1\n" + pre + "sury_packages_to_ubuntu\n", stubs)
	check("back to Ubuntu: nothing when apt would remove packages", (rc, calls, "To do it by hand" in out), (0, "", True))
	rc, out, calls, _ = bash("export T\n" + pre + "sury_packages_to_ubuntu\necho end\n", dict(stubs, **{"dpkg-query": "echo 'ii libc6 2.43-2ubuntu2'\n"}))
	check("back to Ubuntu: nothing to do", (rc, calls, out), (0, "", "end\n"))
	src = TOOLS["upgrade-in-place-to-2604.sh"]
	rc, out, _, _ = bash(func(src, "sury_packages") + "sury_packages\n", stubs)
	check("the upgrade tool finds the same builds", out.split(),
		["php-common", "php8.5-imap", "php8.2-cli", "libpcre2-8-0", "libgd3", "libgd-tools", "php8.5-xml", "only-sury"])


def tool_check():
	src = TOOLS["migrate-to-2604.sh"]
	pre = VERS + "\n".join(re.findall(r"^LEGACY_PHP_\w+=.*$", src, re.M)) + "\n" + func(src, "legacy_php_check").replace("/var/tmp/", "$T/dir-")
	pre += 'export T\nsay() { echo "SAY $*"; }\nwarn() { echo "WARN $*"; }\nblocker() { echo "BLOCKER $*"; }\n'
	apt = """echo "$*" >> "$T/calls"
case " $* " in
	*" update "*) [ -z "${NO_LISTS:-}" ] || { echo "E: Failed to fetch"; exit 100; } ;;
	*) case "$*" in *" -s "*) ;; *) echo "not a simulation" >> "$T/calls" ;; esac
		if [ -n "${NO_FIT:-}" ]; then cat "$T/apt$NO_FIT"; exit 100; fi ;;
esac
"""
	# What apt 2.4 and apt 3.2 say (shortened).
	messages = '''cat > "$T/apt2" << 'X'
The following packages have unmet dependencies:
 php8.2-cli : Depends: libpcre2-8-0 (>= 10.47) but 10.46-1ubuntu0.1 is to be installed
E: Unable to correct problems, you have held broken packages.
X
cat > "$T/apt3" << 'X'
The following packages have unmet dependencies:
 php8.2-cli : Depends: libedit2 (>= 2.11-20080614-4) but it is not going to be installed
              Depends: libpcre2-8-0 (>= 10.47) but it is not going to be installed
E: Unable to satisfy dependencies. Reached two conflicting assignments:
   1. php8.2-cli:amd64=8.2.37-1+debsuryorg26.04.1+1 is selected for install
   2. php8.2-cli:amd64 Depends libpcre2-8-0 (>= 10.47)
      but none of the choices are installable:
      - libpcre2-8-0:amd64=10.49-1+debsuryorg26.04.1+1 is not selected for install
X
'''
	stubs = {"apt-get": apt, "dpkg": "echo amd64\n"}
	for v in ("", "25.0.1", "32.0.3", "34.0.1", "x"):
		rc, out, calls, _ = bash(pre + "legacy_php_check '%s'\n" % v, stubs)
		check("tool, Nextcloud %r: nothing to ask" % v, (rc, out, calls), (0, "", ""))
	for v in ("26.0.13.1", "31.0.9"):
		rc, out, calls, files = bash(pre + "legacy_php_check %s\n" % v, stubs)
		check("tool, Nextcloud %s: fits" % v, (rc, out.startswith("SAY PHP 8.2 for Nextcloud: can be installed"), "not a simulation" in calls), (0, True, False))
		check("tool, Nextcloud %s: leaves nothing" % v, [f for f in files if f.startswith("dir-")], [])
	for v, reason in (("2", " php8.2-cli : Depends: libpcre2-8-0 (>= 10.47) but 10.46-1ubuntu0.1 is to be installed"),
			("3", "   2. php8.2-cli:amd64 Depends libpcre2-8-0 (>= 10.47)")):
		# blocker goes on with --check, else it ends the tool.
		for how, stop in (("with --check", ""), ("without", 'blocker() { echo "BLOCKER $*"; exit 1; }\n')):
			rc, out, calls, files = bash("export NO_FIT=%s\n" % v + messages + pre + stop + "legacy_php_check 27.1.11.3\n", stubs)
			check("tool, apt %s %s: packages do not fit: a blocker with the reason, nothing left" % (v, how),
				(rc, out.startswith("BLOCKER PHP 8.2"), reason in out.split("\n"), "libedit2" in out, [f for f in files if f.startswith("dir-")]),
				(1 if stop else 0, True, True, False, []))
	rc, out, calls, files = bash("export NO_LISTS=1\n" + pre + "legacy_php_check 27.1.11.3\n", stubs)
	check("tool: no package lists: only a warning", (rc, out.startswith("WARN Could not check"), "BLOCKER" in out), (0, True, False))


def goes_on():
	src = TOOLS["upgrade-in-place-to-2604.sh"]
	pre = func(src, "resolve_fork_dir") + '''
DEFAULT_SOURCE=src DEFAULT_TAG=new-release RESUMED=${RESUMED:-} STATE_DIR=$T
state_get() { case "$1" in FORK_DIR) echo /root/mailinabox ;; esac; }
is_fork_dir() { :; }
phase_is_done() { [ "$1" = setup ] && [ -n "${SETUP_DONE:-}" ]; }
update_fork_dir() { echo "update $*"; }
resolve_fork_dir; echo "$MIAB_DIR"
'''
	stay = "/root/mailinabox\n"
	for name, env, want in (
			("from a download: with its release", {"UPGRADE_REEXEC": "1"}, "update /root/mailinabox new-release src\n" + stay),
			("from a download with TAG=", {"UPGRADE_REEXEC": "1", "TAG": "x"}, "update /root/mailinabox x src\n" + stay),
			("from the copy in the state directory: as it is", {}, stay),
			("after a reboot: as it is", {"UPGRADE_REEXEC": "1", "RESUMED": "1"}, stay),
			("setup has finished: as it is", {"UPGRADE_REEXEC": "1", "SETUP_DONE": "1"}, stay)):
		check("upgrade that stopped, %s" % name, bash(pre, env=env)[:2], (0, want))


def marks():
	# The packages of phase_prepare_release that go back to Ubuntu's versions.
	src = TOOLS["upgrade-in-place-to-2604.sh"]
	m = re.search(r"^\t+auto=\$\(apt-mark.*?^\t+if \[ -n \"\$auto\" \].*?$", src, re.S | re.M)
	stub = 'if [ "$1" = showauto ]; then echo "asked ${*:2}" >> "$T/calls"; echo libgd3; else echo "mark $*" >> "$T/calls"; fi\n'
	rc, _, calls, _ = bash('export T\nwarn() { :; }\napt_get() { echo "apt $*" >> "$T/calls"; }\npins=(libgd3:amd64=1 php-common=2)\n' + m.group(0) + "\n", {"apt-mark": stub})
	check("upgrade tool: packages it moves back keep their automatic mark", (rc, calls),
		(0, "asked libgd3:amd64 php-common\napt --allow-downgrades install libgd3:amd64=1 php-common=2\nmark auto libgd3\n"))
	rc, out, _, _ = bash(func(src, "old_libraries_in_use") + "old_libraries_in_use\n")
	check("upgrade tool: counts the processes with replaced libraries", (rc, out.strip().isdigit()), (0, True))


def retry():
	pre = "".join(func(FUNCS, f) for f in ("hide_output", "apt_get_quiet", "apt_get_noninteractive")) + "wait_for_apt_locks() { :; }\nexport T\n"
	apt = 'echo "apt-get ${*: -1}" >> "$T/calls"\nif [ "$(grep -c apt-get "$T/calls")" -le "${FAIL:-0}" ]; then echo boom; exit 100; fi\n'
	dpkg = """if [ "$1" = --audit ]; then [ -z "${HALF:-}" ] || echo "php8.5-fpm is only half configured"; exit 0; fi
echo "dpkg ${*: -2}" >> "$T/calls"\n[ -z "${BROKEN:-}" ] || exit 1\n"""
	stubs = {"apt-get": apt, "dpkg": dpkg, "systemctl": "exit 0\n"}
	for name, env, want in (
			("apt works: called once", "", (0, "apt-get upgrade\n")),
			("half-configured: configured, then repeated", "FAIL=1 HALF=1", (0, "apt-get upgrade\ndpkg --configure -a\napt-get upgrade\n")),
			("another failure: not repeated", "FAIL=1", (100, "apt-get upgrade\n")),
			("cannot be configured: setup stops", "FAIL=1 HALF=1 BROKEN=1", (1, "apt-get upgrade\ndpkg --configure -a\n")),
			("fails again: setup stops", "FAIL=2 HALF=1", (100, "apt-get upgrade\ndpkg --configure -a\napt-get upgrade\n"))):
		rc, out, calls, _ = bash(("export %s\n" % env if env else "") + pre + "apt_get_quiet upgrade\necho went on\n", stubs)
		check("apt: " + name, (rc, calls), want)
		check("apt: %s: setup %s" % (name, "goes on" if want[0] == 0 else "does not go on"), "went on" in out, want[0] == 0)


def live():
	src = TOOLS["upgrade-in-place-to-2604.sh"]
	pre = VERS + "\n".join(re.findall(r"^LEGACY_PHP_\w+=.*$", src, re.M)) + "\n" + func(src, "legacy_php_check")
	rc, out, _, _ = bash(pre + 'say() { echo "SAY $*"; }\nwarn() { echo "WARN $*"; }\nblocker() { echo "BLOCKER $*"; }\nlegacy_php_check 27.1.11.3\n')
	print(out.rstrip())
	check("live: PHP 8.2 can be installed on Ubuntu 26.04 today", out.startswith("SAY "))


def main():
	lists()
	install()
	to_ubuntu()
	tool_check()
	goes_on()
	marks()
	retry()
	if sys.argv[1:] == ["--live"]:
		live()
	print("%d failed" % len(FAILED) if FAILED else "all passed")
	return 1 if FAILED else 0


if __name__ == "__main__":
	sys.exit(main())
