#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Offline test that a second setup run finds its configuration files as the
first left them (B244, B246, and the order of the services in Postfix's
master.cf) -- python3 stdlib only, no box needed. With postconf(1) on the
machine it also runs setup's own commands on a copy of a master.cf:

  tests/fork/setup-rerun.py [MASTER.CF]    (default: Postfix's own template)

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


def read(p):
	with open(p, encoding="utf-8") as f:
		return f.read()


def editconf(path, *args):
	subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "editconf.py"), path, *args], check=True)


def editconf_indent(d):
	p = os.path.join(d, "nginx.conf")
	with open(p, "w") as f:
		f.write("http {\n\t# server_names_hash_bucket_size 64;\n\tssl_protocols TLSv1 TLSv1.1 TLSv1.2; # old\n\tssl_prefer_server_ciphers on;\n}\n")
	args = ("-s", "server_names_hash_bucket_size=128;", "ssl_protocols=TLSv1.2 TLSv1.3;")
	editconf(p, *args)
	first = read(p)
	check("editconf: the new line has the old one's indent", "\n\tssl_protocols TLSv1.2 TLSv1.3;\n" in first)
	check("editconf: the old line is a comment", "\n\t#ssl_protocols TLSv1 TLSv1.1 TLSv1.2; # old\n" in first)
	editconf(p, *args)
	check("editconf: a second run changes nothing", read(p) == first)
	p = os.path.join(d, "main.cf")
	with open(p, "w") as f:
		f.write("a = 1\nb = 2,\n  3\n#c = 4\n")
	editconf(p, "-w", "b=5", "c=6")
	check("editconf: lines without an indent as before", read(p), "a = 1\n#b = 2,\n#  3\nb=5\n#c = 4\nc=6\n")


def editconf_folded(d):
	p = os.path.join(d, "folded.cf")
	with open(p, "w") as f:
		f.write("a unix 1\nsmtps inet 1\n  -o x=1\n  -o y=1\nb unix 1\n")
	editconf(p, "-s", "-w", "smtps=inet 1\n  -o x=2")
	first = read(p)
	check("editconf: a folded setting is replaced", first, "a unix 1\n#smtps inet 1\n#  -o x=1\n#  -o y=1\nsmtps inet 1\n  -o x=2\nb unix 1\n")
	editconf(p, "-s", "-w", "smtps=inet 1\n  -o x=2")
	check("editconf: a second run leaves it where it is", read(p) == first)


def programs():
	src = read(os.path.join(ROOT, "setup/mail-postfix.sh"))
	m = re.search(r"^for f in sendlimit_common\.py.*?^done\n", src, re.S | re.M).group(0)
	check("the sending limit's programs are only written when they differ",
		0 < m.find("if ! cmp -s ") < m.find("install -m 0755"))


def master(d, template):
	src = read(os.path.join(ROOT, "setup/mail-postfix.sh"))
	loop = src.index("\nfor setting in ")
	calls = [m.start() for m in re.finditer(r"^tools/editconf\.py /etc/postfix/master\.cf", src, re.M)]
	check("port 25's options are set before editconf.py writes the services", len(calls) == 2 and loop < min(calls))
	if not shutil.which("postconf"):
		print("--   no postconf here: the run on a master.cf was skipped")
		return
	conf = os.path.join(d, "postfix")
	os.mkdir(conf)
	shutil.copy(template, conf + "/master.cf")
	with open(conf + "/main.cf", "w") as f:
		f.write("compatibility_level = 3.10\nsendlimit_submission_milters = inet:127.0.0.1:8891\n")
	# setup's own commands, in the order in which setup has them
	pieces = [(loop + 1, src.index("\ndone\n", loop) + 6)] + [(c, src.index("\n\n", c) + 1) for c in calls]
	part = "".join(src[a:b] for a, b in sorted(pieces))
	part = part.replace("tools/editconf.py /etc/postfix/master.cf", '"$PY" -I tools/editconf.py "$MAIL_CONFIG/master.cf"')
	env = dict(os.environ, MAIL_CONFIG=conf, PY=sys.executable, PATH=os.environ["PATH"] + ":/usr/sbin")
	seen = []
	for _ in range(3):
		subprocess.run(["bash", "-euc", part], cwd=ROOT, env=env, check=True)
		seen.append(read(conf + "/master.cf"))
	check("master.cf: a second run changes nothing", seen[1] == seen[0])
	check("master.cf: nor a third", seen[2] == seen[0])
	for s in ("smtp       inet", "smtps", "submission", "authclean", "127.0.0.1:10587"):
		check("master.cf: one active service %s" % s.split()[0],
			len(re.findall(r"^%s\s" % re.escape(s).replace(r"\ ", " ").replace("       ", r"\s+"), seen[0], re.M)), 1)
	out = subprocess.run(["postconf", "-Ph", "smtp/inet/smtpd_tls_exclude_ciphers"], env=env, capture_output=True, text=True).stdout.strip()
	check("master.cf: port 25 without DHE", out, "aNULL,RC4,kDHE")


def main():
	d = tempfile.mkdtemp()
	try:
		editconf_indent(d)
		editconf_folded(d)
		programs()
		master(d, sys.argv[1] if len(sys.argv) > 1 else "/usr/share/postfix/master.cf.dist")
	finally:
		shutil.rmtree(d)
	print("%d failed" % len(FAILED) if FAILED else "all passed")
	return 1 if FAILED else 0


if __name__ == "__main__":
	sys.exit(main())
