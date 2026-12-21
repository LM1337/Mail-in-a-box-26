#!/usr/bin/env python3
"""Offline test of the TLS settings that setup installs (v78-r2604.6).

Port 25 and HTTPS offer only what internet.nl's test and NCSC-NL's TLS
guidelines rate as sufficient or good. The smoke test tls-profile measures
that on a box; this test reads the files that setup installs, so that a
change of one place is seen without a box:

* conf/ffdhe3072.pem is the group ffdhe3072 of RFC 7919;
* the ciphers of nginx and of port 25 (the "high" list of setup/mail-postfix.sh
  less the exclusions of smtp/inet) are ECDHE with an AEAD cipher only;
* the signature algorithms of nginx and of conf/postfix-tls-server.cnf are the
  same, none with SHA-1 or SHA-224, and OpenSSL loads the section that
  master.cf names and refuses SHA-1 and SHA-224 with it, also at security
  level 0, which Postfix uses;
* the key exchange groups of both are the same, without the finite-field
  groups of TLS 1.3 and with the post-quantum one;
* all three services of the SMTP server name that file and section, and the
  SMTP client does not.

No box and no root needed. Usage: python3 -I tests/fork/tls-profile.py
Exit code 0 when every check passed.
"""
import os
import re
import socket
import subprocess
import sys
import tempfile
import time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
failed = []
count = 0


def check(name, ok, detail=""):
	global count
	count += 1
	print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok or not detail else ": %s" % detail))
	if not ok:
		failed.append(name)


def read(*path):
	with open(os.path.join(ROOT, *path), encoding="utf-8") as f:
		return f.read()


def openssl(*args, **kw):
	return subprocess.run(["openssl", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
	                      timeout=60, check=False, **kw)


def suites(cipherlist):
	# The TLS 1.2 suites that OpenSSL makes of a list: (name, key exchange, MAC).
	r = openssl("ciphers", "-v", "-s", "-tls1_2", cipherlist + ":@SECLEVEL=0")
	return re.findall(r"^(\S+)\s+\S+\s+Kx=(\S+)\s+Au=\S+\s+Enc=\S+\s+Mac=(\S+)", r.stdout.decode(), re.M)


def strict(cipherlist):
	s = suites(cipherlist)
	return bool(s) and all(kx == "ECDH" and mac == "AEAD" for _n, kx, mac in s), " ".join(n for n, _k, _m in s)


def free_port():
	with socket.socket() as s:
		s.bind(("127.0.0.1", 0))
		return s.getsockname()[1]


def handshake(cnf, section, tmp, *args):
	# A handshake with openssl s_server, which loads cnf as Postfix
	# does: the section that the application name points to.
	port = free_port()
	conf = os.path.join(tmp, "openssl.cnf")
	with open(conf, "w", encoding="utf-8") as f:
		# s_server has no option for the application name: its own is openssl_conf.
		f.write(re.sub(r"^%s\s*=" % re.escape(section), "openssl_conf =", cnf, flags=re.M))
	srv = subprocess.Popen(["openssl", "s_server", "-accept", "127.0.0.1:%d" % port, "-key", os.path.join(tmp, "key.pem"),
	                        "-cert", os.path.join(tmp, "cert.pem"), "-cipher", "ALL:@SECLEVEL=0", "-quiet"],
	                       env=dict(os.environ, OPENSSL_CONF=conf), stdin=subprocess.PIPE,
	                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
	try:
		for _ in range(100):
			try:
				socket.create_connection(("127.0.0.1", port), 1).close()
				break
			except OSError:
				time.sleep(0.05)
		r = openssl("s_client", "-connect", "127.0.0.1:%d" % port, *args, input=b"Q\n")
		return re.search(rb"Cipher is (ECDHE|TLS_)", r.stdout) is not None
	finally:
		srv.kill()
		srv.wait()


def main():
	r = openssl("pkeyparam", "-in", os.path.join(ROOT, "conf", "ffdhe3072.pem"), "-noout", "-text")
	check("conf/ffdhe3072.pem is the group ffdhe3072", re.search(rb"^GROUP: ffdhe3072$", r.stdout, re.M) is not None)
	dovecot = read("setup", "mail-dovecot.sh")
	check("Dovecot uses it", '"ssl_server_dh_file=/etc/dovecot/ffdhe3072.pem"' in dovecot
	      and "/etc/dovecot/ffdhe3072.pem < conf/ffdhe3072.pem" in dovecot)

	nginx = read("conf", "nginx-ssl.conf")
	ok, names = strict(re.search(r"^ssl_ciphers ([^;]+);", nginx, re.M).group(1))
	check("nginx: ECDHE with AEAD only", ok, names)
	check("nginx: no DH parameters of the box", not re.search(r"^\s*ssl_dhparam", nginx, re.M))
	nginx_sig = re.search(r"^ssl_conf_command SignatureAlgorithms ([^;]+);", nginx, re.M).group(1)

	postfix = read("setup", "mail-postfix.sh")
	high = re.search(r"^\ttls_high_cipherlist=(\S+)", postfix, re.M).group(1)
	excl = re.search(r'"smtp/inet/smtpd_tls_exclude_ciphers=([^"]+)"', postfix).group(1)
	ok, names = strict(high + "".join(":!" + e for e in excl.split(",")))
	check("port 25: ECDHE with AEAD only", ok, names)
	check("port 25 uses the list", re.search(r"^\tsmtpd_tls_ciphers=high ", postfix, re.M) is not None)
	check("port 25: TLS 1.2 and later", re.search(r'^\tsmtpd_tls_protocols="!SSLv2,!SSLv3,!TLSv1,!TLSv1\.1" ', postfix, re.M) is not None)
	check("465 and 587 keep DHE for old mail programs", any(kx == "DH" for _n, kx, _m in suites(high)))

	cnf = read("conf", "postfix-tls-server.cnf")
	sig = re.search(r"^SignatureAlgorithms = (\S+)$", cnf, re.M).group(1)
	check("nginx and Postfix sign with the same algorithms", sig == nginx_sig)
	check("none with SHA-1 or SHA-224", not re.search(r"SHA1|SHA224|MD5", sig, re.I))
	groups = re.search(r"^Groups = (.+)$", cnf, re.M).group(1)
	check("nginx and Postfix have the same groups", 'ssl_conf_command Groups "%s";\n' % groups in nginx)
	check("the groups: post-quantum first, none of finite fields", groups.startswith("?*X25519MLKEM768 ") and "ffdhe" not in groups)
	section = "postfix_server"
	opts = {"smtps": re.search(r'"smtps=inet .*?"', postfix, re.S), "submission": re.search(r'"submission=inet .*?"', postfix, re.S)}
	for svc, m in opts.items():
		check("%s names the file and the section" % svc, m is not None and "-o tls_config_file=/etc/postfix/tls-server.cnf\n" in m.group(0)
		      and "-o tls_config_name=%s\n" % section in m.group(0))
	check("smtp/inet names the file and the section", '"smtp/inet/tls_config_file=/etc/postfix/tls-server.cnf"' in postfix
	      and '"smtp/inet/tls_config_name=%s"' % section in postfix)
	check("main.cf (and so the SMTP client) does not", not re.search(r"^\ttls_config_(file|name)=", postfix, re.M))

	with tempfile.TemporaryDirectory() as tmp:
		openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=box.example.com", "-days", "2",
		        "-keyout", os.path.join(tmp, "key.pem"), "-out", os.path.join(tmp, "cert.pem"))
		tls12 = ("-tls1_2", "-cipher", "ECDHE-RSA-AES128-GCM-SHA256:@SECLEVEL=0", "-sigalgs")
		for name, algs, want in (("SHA-1", "RSA+SHA1", False), ("SHA-224", "RSA+SHA224", False),
		                         ("SHA-256", "RSA+SHA256:RSA-PSS+SHA256", True)):
			got = handshake(cnf, section, tmp, *tls12, algs)
			check("a server with the section %s a client with %s only" % ("serves" if want else "refuses", name), got == want)
		none = "openssl_conf = x\n[x]\n"
		# Without the section the same server signs with SHA-1: the refusal above
		# is the section's.
		check("a server without the section signs with SHA-1", handshake(none, section, tmp, *tls12, "RSA+SHA1"))
		for group, want in (("ffdhe2048", False), ("ffdhe3072", False), ("X25519MLKEM768", True), ("X25519", True),
		                    ("P-256", True), ("P-384", True)):
			got = handshake(cnf, section, tmp, "-tls1_3", "-groups", group)
			check("a server with the section %s TLS 1.3 with %s only" % ("serves" if want else "refuses", group), got == want)
		check("a server without the section serves ffdhe2048", handshake(none, section, tmp, "-tls1_3", "-groups", "ffdhe2048"))

	if failed:
		print("%d of %d checks FAILED" % (len(failed), count))
		return 1
	print("all %d checks passed" % count)
	return 0


sys.exit(main())
