#!/usr/bin/env python3
"""
Offline test of management/tls_key.py, the tool that replaces the box's TLS
key without a gap for DANE -- python3 with the cryptography and idna
modules, no box needed. Run as an ordinary user: "root's own" is this user
here (utils.ROOT_DIR_OWNER), $STORAGE_ROOT and the tool's state directory
(tls_key.FS_ROOT) are directories of the test, and the test stands in for
what needs a box: the DNS answers (the box's validating resolver and each
authoritative name server), certbot (a test CA that signs the CSR's key),
openssl verify (a certificate of the test CA counts as valid), the
restarts of Postfix and Dovecot, nginx's update, the DNS update, the port
probes (each port presents the key that its service loaded at its last
restart), the clock and the lock (exclusiveprocess). The same key bytes give
the same key object (loading a key checks it, which takes long).

  * prepare: makes ssl_private_key_next.pem (RSA 3072, 0600) without
    leaving a temporary file, remembers it, updates DNS and says what
    comes next, with the records to add for External DNS; uses a next key
    that is there (an EC key) unchanged; refuses with the reason while a
    previous key is kept, for a next file that stage 1 would not publish
    or that is the current key, for an unusable current key, and never
    overwrites a next file that appears meanwhile;
  * the wait: not seen on all name servers, seen too recently (the
    earliest time), seen long enough, a TTL other than a day (twice that),
    a name server that does not answer (not confirmed, the first sighting
    kept) and one that answers without the record (the wait starts
    again), TLSA records that are not validated or not there (no wait, it
    says so), a lookup that fails (refused), the state file missing (the
    wait starts at the next sighting), --no-wait (no name server asked,
    the risk named);
  * switch with a self-signed certificate (one for the next key is made),
    with certificates from the CA (all granted; the box's name refused:
    nothing switched; another name refused: it keeps its certificate
    through the previous key; a second run requests only what is missing),
    the box's name that the box cannot provision (the instructions, csr,
    install-cert and its refusals, then the switch), and the proof on the
    ports (a port with another key: exit 2 and the way back);
  * interruptions after each file operation of the switch (the hard link,
    the rename, the new link, the post-install step, a service that does
    not restart), also with the state file lost or the hard link turned
    into a copy by a restore, and the repair by the next run;
  * back: the previous key current again, the key switched to staged again
    with its first sighting (a later switch needs no new wait), after a
    switch and after one that did not finish; refused without a previous
    key, with a next key staged, without a certificate of the previous key
    (csr --previous and install-cert then supply one), and with only a
    self-signed one on a box whose certificate is from a CA (unless
    --accept-self-signed), and when a name server answers without the
    previous key's record while the records are validated (unless
    --no-wait); stopped before or after each file operation, with prepare
    refusing, switch let through once the files moved and abort dropping a
    way back that moved nothing, and the next back finishing; a back whose
    services fail, followed by the switch it offers;
  * abort (before the switch; also after the first step; refused after
    the keys moved), which updates nginx when it named the next key file
    for another name;
  * the nightly step: silent on a box without staged keys, the first
    sighting silently, the notice once when the wait is over (not while a
    previous key is kept: a next key staged by hand then no longer keeps
    the previous key for ever), a record
    that a name server lost, an interrupted switch, new certificates of
    the current key for the names on the previous key, the previous key
    removed only when nothing needs it and twice the TTL has passed, and a
    name that cannot get a certificate (named once, the key kept);
  * the certificate link that is no link (a copy): status names it, switch
    refuses, nightly goes on;
  * a box without staged keys: every command says so and changes nothing;
  * hostile cases: ssl/ replaced by a link or by a directory of another
    owner, a link or a directory in place of a key file, the state
    directory replaced by a link.

  tests/fork/tls-key.py [CASE ...]

Without a name all cases run, one after the other (about two minutes); the
names (CASES at the end) let parts of them run side by side.

Exit code: 0 = all cases pass, 1 = a case failed (printed).
"""

import contextlib
import datetime
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
MGMT = os.path.abspath(os.path.join(HERE, "..", "..", "management"))
sys.path.insert(0, MGMT)

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, rsa  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402

PRIMARY = "box.example.com"


class Anything(types.ModuleType):
	def __getattr__(self, name):
		if name.startswith("__"):
			raise AttributeError(name)
		return Anything(name)

	def __call__(self, *a, **k):
		return None


# --- stand-ins for modules that need a box

for name in ("rtyaml", "dns", "dns.resolver", "dateutil", "dateutil.parser", "dateutil.relativedelta", "dateutil.tz"):
	sys.modules[name] = Anything(name)

LOCKS = []
BUSY = [False]


class CannotAcquireLock(Exception):
	pass


class Lock:
	def __init__(self, *a, name=None, die=False):
		self.name, self.die = name, die

	def forever(self):
		if BUSY[0]:
			if self.die:
				print("Another process is already running.")
				sys.exit(1)
			raise CannotAcquireLock("busy")
		LOCKS.append(self.name)


exclusiveprocess = types.ModuleType("exclusiveprocess")
exclusiveprocess.Lock, exclusiveprocess.CannotAcquireLock = Lock, CannotAcquireLock
sys.modules["exclusiveprocess"] = exclusiveprocess

WEB = ["box.example.com", "example.com", "www.example.com", "other.org"]
ELSEWHERE = set()     # names with a custom A record elsewhere
WRONG_DNS = set()     # names whose A record does not lead to the box
SERVICES = {}         # service -> the TLSA value of the key it presents
WEB_UPDATES = []
DNS_UPDATES = []

web_update = types.ModuleType("web_update")
web_update.get_web_domains = lambda env, exclude_dns_elsewhere=True, include_www_redirects=True, include_auto=True: \
	[d for d in WEB if not (exclude_dns_elsewhere and d in ELSEWHERE)]


NGINX = {}  # name -> the key file that nginx's configuration names for it
NGINX_DOWN = [False]


def do_web_update(env, without_key_file=None):
	# As nginx would take the configuration that web_update writes: every
	# name gets the pair of get_domain_ssl_files; a key file that is gone,
	# or a certificate of another key, makes nginx refuse the reload (the
	# old configuration stays in use).
	WEB_UPDATES.append(1)
	certs = sslc.get_ssl_certificates(env, without_key_file)
	config = {}
	for d in WEB:
		c = sslc.get_domain_ssl_files(d, certs, env)
		if not os.path.exists(c["private-key"]) or pair_tlsa(c["certificate"], c["private-key"]) is None:
			raise subprocess.CalledProcessError(1, ["/usr/sbin/service", "nginx", "reload"])
		config[d] = c["private-key"]
	NGINX.clear()
	NGINX.update(config)
	if not NGINX_DOWN[0]:  # a reload does not start it
		SERVICES["nginx"] = pair_tlsa(LINK, KEY)
	return "web updated\n"


web_update.do_web_update = do_web_update
sys.modules["web_update"] = web_update

status_checks = types.ModuleType("status_checks")
status_checks.normalize_ip = lambda ip: ip
status_checks.query_dns = lambda domain, rtype, *a, **k: "198.51.100.9" if domain in WRONG_DNS else "192.0.2.1"
sys.modules["status_checks"] = status_checks

dns_update = types.ModuleType("dns_update")
dns_update.get_dns_zones = lambda env: [["example.com", "example.com.txt"], ["other.org", "other.org.txt"]]


def do_dns_update(env):
	DNS_UPDATES.append(1)
	return "updated DNS: example.com\n"


dns_update.do_dns_update = do_dns_update
sys.modules["dns_update"] = dns_update
mailconfig = types.ModuleType("mailconfig")
mailconfig.get_mail_domains = lambda env, users_only=False: {"example.com"}
sys.modules["mailconfig"] = mailconfig

import utils  # noqa: E402
utils.ROOT_DIR_OWNER = os.getuid()
import ssl_certificates as sslc  # noqa: E402
import tls_key  # noqa: E402

FAILED = []


def call(fn, *a, **k):
	# fn's result, or ("exception", repr) when it raised: a case fails then
	# instead of ending the test.
	try:
		return fn(*a, **k)
	except Exception as e:
		return ("exception", repr(e))


def check(name, got, want):
	if got != want:
		FAILED.append(name)
		print(f"FAIL {name}\n  want: {want!r}\n  got:  {got!r}")
	else:
		print(f"ok   {name}")


# --- keys, the test CA, the box's storage

def rsa_key(bits=2048):
	return rsa.generate_private_key(public_exponent=65537, key_size=bits)


def key_pem(key):
	return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def tlsa_of(key_or_public):
	pub = key_or_public.public_key() if hasattr(key_or_public, "private_bytes") else key_or_public
	spki = pub.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
	return "3 1 1 " + hashlib.sha256(spki).hexdigest()


CA_KEY = rsa_key()
CA_NAME = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test CA")])
CA_CERT = (x509.CertificateBuilder().subject_name(CA_NAME).issuer_name(CA_NAME).public_key(CA_KEY.public_key())
	.serial_number(1).not_valid_before(datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))
	.not_valid_after(datetime.datetime(2036, 1, 1, tzinfo=datetime.timezone.utc))
	.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(CA_KEY, hashes.SHA256()))


def issue(public_key, names, days=90, self_signed_key=None, cn=True):
	start = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)
	subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])] if cn and len(names[0]) <= 64 else [])
	b = (x509.CertificateBuilder().subject_name(subject).public_key(public_key).serial_number(x509.random_serial_number())
		.not_valid_before(start).not_valid_after(start + datetime.timedelta(days=days)))
	if self_signed_key:
		cert = b.issuer_name(subject).sign(self_signed_key, hashes.SHA256())
		return cert.public_bytes(serialization.Encoding.PEM)
	cert = b.issuer_name(CA_NAME).add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False).sign(CA_KEY, hashes.SHA256())
	return cert.public_bytes(serialization.Encoding.PEM) + CA_CERT.public_bytes(serialization.Encoding.PEM)


# Loading a private key checks it (about 0.1 s for RSA 3072), and the tool
# and the stand-ins read the same few key files hundreds of times: the same
# bytes give the same key object here.
_real_load_key = serialization.load_pem_private_key
_loaded = {}


def _load_key_once(data, password=None, *a, **k):
	if password is not None or a or k:
		return _real_load_key(data, password, *a, **k)
	if data not in _loaded:
		_loaded[data] = _real_load_key(data, None)
	return _loaded[data]


serialization.load_pem_private_key = _load_key_once

CURRENT = rsa_key()
OTHER = rsa_key()

os.umask(0o022)

TMP = tempfile.mkdtemp(prefix="tls-key-")
ROOT = os.path.join(TMP, "user-data")
SSL = os.path.join(ROOT, "ssl")
SYSTEM = os.path.join(TMP, "system")
STATE = os.path.join(SYSTEM, "var", "lib", "mailinabox", "tls-key", "state.json")
OUTSIDE = os.path.join(TMP, "outside")
ENV = {"STORAGE_ROOT": ROOT, "PRIMARY_HOSTNAME": PRIMARY, "PUBLIC_IP": "192.0.2.1"}
KEY, NEXT, PREV, LINK = (os.path.join(SSL, n) for n in ("ssl_private_key.pem", "ssl_private_key_next.pem", "ssl_private_key_prev.pem", "ssl_certificate.pem"))
utils.load_environment = lambda: ENV
tls_key.FS_ROOT = SYSTEM


def write(path, data, mode=0o600):
	os.makedirs(os.path.dirname(path), exist_ok=True)
	with open(path, "wb") as f:
		f.write(data if isinstance(data, bytes) else data.encode())
	os.chmod(path, mode)


def read(path):
	with open(path, "rb") as f:
		return f.read()


def fresh(ca=False):
	# A box as setup leaves it (a self-signed certificate), or with
	# certificates of the CA for all its web names (ca).
	shutil.rmtree(TMP)
	for d in (SSL, OUTSIDE, os.path.join(SYSTEM, "var", "lib")):
		os.makedirs(d)
	os.chmod(SSL, 0o755)
	write(KEY, key_pem(CURRENT))
	if ca:
		name = "box.example.com-20270315-11111111.pem"
		# Issued a month ago: they run out before the ones the test gets now
		# (which get_ssl_certificates prefers, as on a box).
		write(os.path.join(SSL, name), issue(CURRENT.public_key(), ["box.example.com", "example.com", "www.example.com"], 60), 0o644)
		write(os.path.join(SSL, "other.org-20270315-22222222.pem"), issue(CURRENT.public_key(), ["other.org"], 60), 0o644)
	else:
		name = PRIMARY + "-selfsigned-20261215.pem"
		write(os.path.join(SSL, name), issue(CURRENT.public_key(), [PRIMARY], 365, self_signed_key=CURRENT), 0o644)
	os.symlink(os.path.join(SSL, name), LINK)
	ELSEWHERE.clear()
	WRONG_DNS.clear()
	CA_FAIL.clear()
	CA_CALLS.clear()
	CA_CN[0] = True
	RESTARTS.clear()
	DNS_UPDATES.clear()
	WEB_UPDATES.clear()
	FAIL_RESTART.clear()
	ASKED.clear()
	BUSY[0] = False
	for s in ("postfix", "dovecot", "nginx"):
		SERVICES[s] = tlsa_of(CURRENT)
	NGINX.clear()
	NGINX_DOWN[0] = False
	DNSCFG.update(dnssec="validated", servers=[("ns1.box.example.com", ["192.0.2.1"]), ("ns2.box.example.com", ["192.0.2.1"])],
		answers={}, ttl=86400, validates=True, ds=True, alias_zones={})
	CLOCK[0] = T0


def link_tlsa():
	with open(os.path.realpath(LINK), "rb") as f:
		return tlsa_of(x509.load_pem_x509_certificate(f.read()).public_key())


# --- the box's services, certbot, openssl verify

RESTARTS = []
FAIL_RESTART = set()


def pair_tlsa(cert_path, key_path):
	# The TLSA value of the pair a service loads from these paths, or None
	# when the key and the certificate do not match (or cannot be read).
	try:
		cert = x509.load_pem_x509_certificate(read(os.path.realpath(cert_path)))
		key = serialization.load_pem_private_key(read(key_path), None)
	except Exception:
		return None
	t = tlsa_of(cert.public_key())
	return t if t == tlsa_of(key) else None


def fake_shell(method, cmd, *a, **k):
	if cmd[0] == "openssl" and cmd[1] == "verify":
		cert = x509.load_pem_x509_certificate(read(cmd[-1]))
		return (0, cmd[-1] + ": OK\n") if cert.issuer == CA_NAME else (2, "error 20 at 0 depth lookup: unable to get local issuer certificate")
	if cmd[0] == "/bin/systemctl" and cmd[1:] == ["is-active", "--quiet", "nginx.service"]:
		return 3 if NGINX_DOWN[0] else 0
	if cmd[:1] == ["/usr/sbin/service"]:
		if cmd[1:] == ["nginx", "start"]:
			NGINX_DOWN[0] = False
		if cmd[1] in FAIL_RESTART:
			raise subprocess.CalledProcessError(1, cmd)
		RESTARTS.append(cmd[1])
		# Postfix and Dovecot read ssl_certificate.pem and
		# ssl_private_key.pem. Dovecot does not start with a pair that does
		# not match; Postfix starts and offers no TLS.
		SERVICES[cmd[1]] = pair_tlsa(LINK, KEY)
		if SERVICES[cmd[1]] is None and cmd[1] == "dovecot":
			raise subprocess.CalledProcessError(1, cmd)
		return 0
	raise AssertionError(f"unexpected command {cmd}")


sslc.shell = fake_shell
utils.shell = fake_shell

CA_CALLS = []
CA_FAIL = set()
CSRS = []
CA_CN = [True]  # False: the CA issues certificates without a Common Name (B233)


def fake_certbot(args, stderr=None):
	domains = args[args.index("-d") + 1].split(",")
	CA_CALLS.append(domains)
	failing = [d for d in domains if d in CA_FAIL]
	if failing:
		raise subprocess.CalledProcessError(1, args, output=("The CA refused " + ", ".join(failing) + ".\n").encode())
	csr = x509.load_pem_x509_csr(read(args[args.index("--csr") + 1]))
	CSRS.append(csr)
	write(args[args.index("--fullchain-path") + 1], issue(csr.public_key(), domains, cn=CA_CN[0]), 0o644)
	return b"Successfully received certificate.\n"


sslc.subprocess.check_output = fake_certbot

# --- DNS

T0 = 1_900_000_000.0
CLOCK = [T0]
tls_key.now = lambda: CLOCK[0]
tls_key.sleep = lambda s: None
DNSCFG = {}
ASKED = []


def fake_validated(qname):
	d = DNSCFG["dnssec"]
	if isinstance(d, BaseException):
		raise d
	if d == "absent":
		return ("absent", [], None)
	return (d, published(), 300)


def published():
	return sorted(s["tlsa"] for s in sslc.get_tls_key_states(ENV) if s["publish"])


def fake_ask(address, qname, rdtype="TLSA", timeout=5):
	ASKED.append(address)
	a = DNSCFG["answers"].get(address, "box")
	if a == "box":
		return {"values": published(), "ttl": DNSCFG["ttl"]}
	if a == "silent":
		return {"error": "no answer (Timeout)"}
	if isinstance(a, dict):
		return dict(a)
	return {"values": sorted(a), "ttl": DNSCFG["ttl"]}


REAL_DNS_ASK = tls_key.dns_ask
tls_key.dns_validated_lookup = fake_validated


def fake_validates():
	v = DNSCFG["validates"]
	if isinstance(v, BaseException):
		raise v
	return v


def fake_has_ds(zone):
	v = DNSCFG["ds"]
	if isinstance(v, BaseException):
		raise v
	return v


tls_key.dns_resolver_validates = fake_validates
tls_key.dns_zone_has_ds = fake_has_ds
def fake_servers(name):
	# The box's zone, or the zone of an alias's target (DNSCFG["alias_zones"]).
	if name == PRIMARY:
		return ("example.com", DNSCFG["servers"])
	z = DNSCFG.get("alias_zones", {}).get(name)
	if z is None:
		raise RuntimeError(f"no zone for {name}")
	return z


tls_key.dns_authoritative_servers = fake_servers
tls_key.dns_ask = fake_ask
PORT_SERVICE = {25: "postfix", 587: "postfix", 465: "postfix", 993: "dovecot", 995: "dovecot", 443: "nginx"}
def fake_probe(port, starttls, server_name):
	t = SERVICES[PORT_SERVICE[port]]
	if t is None:
		raise ConnectionError("no TLS")
	return t


tls_key.probe = fake_probe


def run(*argv):
	buf = io.StringIO()
	with contextlib.redirect_stdout(buf):
		try:
			code = tls_key.main(list(argv))
		except SystemExit as e:
			code = e.code
		except Exception as e:
			code = "exception " + repr(e)
	return code, buf.getvalue()


def state():
	try:
		return json.loads(read(STATE))
	except FileNotFoundError:
		return None


def snapshot():
	# What ssl/ and the state directory hold: name -> (kind, mode, content
	# hash or link target).
	snap = {}
	for base in (SSL, os.path.dirname(STATE)):
		if not os.path.isdir(base):
			continue
		for dirpath, dirnames, filenames in os.walk(base):
			for n in dirnames + filenames:
				p = os.path.join(dirpath, n)
				st = os.lstat(p)
				if os.path.islink(p):
					snap[p] = ("link", os.readlink(p))
				elif os.path.isdir(p):
					snap[p] = ("dir", oct(st.st_mode & 0o777))
				else:
					snap[p] = ("file", oct(st.st_mode & 0o777), hashlib.sha256(read(p)).hexdigest()[:12], st.st_ino)
	return snap


def side_effects():
	return (list(CA_CALLS), list(RESTARTS), len(DNS_UPDATES), len(WEB_UPDATES))


def key_tlsa(path):
	return tlsa_of(serialization.load_pem_private_key(read(path), None))


def wait_over(ttl=86400):
	# Sighting recorded now, then the clock past twice the TTL.
	run("status")
	CLOCK[0] += 2 * ttl + 60


# --- prepare

def case_prepare():
	fresh()
	code, text = run("prepare")
	files = sorted(os.listdir(SSL))
	nxt = serialization.load_pem_private_key(read(NEXT), None) if os.path.exists(NEXT) else None
	check("prepare: makes the next key, RSA 3072, mode 0600, no temporary file left",
		(code, nxt and nxt.key_size, oct(os.stat(NEXT).st_mode & 0o777) if nxt else None, [f for f in files if f.startswith(".")]),
		(0, 3072, "0o600", []))
	st = state() or {}
	check("prepare: remembers the key and when it was made, updates DNS, names its record and the switch",
		((st.get("next") or {}).get("tlsa") == key_tlsa(NEXT), (st.get("next") or {}).get("prepared"), len(DNS_UPDATES),
			key_tlsa(NEXT) in text, "tls_key.py switch" in text),
		(True, T0, 1, True, True))
	check("prepare: takes the provisioning's lock", LOCKS[-1], sslc.PROVISIONING_LOCK_NAME)
	before = read(NEXT)
	code, text = run("prepare")
	check("prepare again: the next key is used as it is", (code, read(NEXT) == before, "Using the next key that is there already" in text), (0, True, True))

	fresh()
	eckey = ec.generate_private_key(ec.SECP384R1())
	write(NEXT, key_pem(eckey))
	before = read(NEXT)
	code, text = run("prepare")
	check("prepare with an EC key staged by the administrator: used unchanged, its record published",
		(code, read(NEXT) == before, "EC secp384r1 384 bits" in text, tlsa_of(eckey) in text, len(DNS_UPDATES)), (0, True, True, True, 1))

	fresh()
	DNSCFG["servers"] = [("ns1.provider.example", ["198.51.100.53"]), ("ns2.provider.example", ["198.51.100.54"])]
	DNSCFG["answers"] = {"198.51.100.53": [tlsa_of(CURRENT)], "198.51.100.54": [tlsa_of(CURRENT)]}
	code, text = run("prepare")
	check("prepare with External DNS: the records to add at the provider, exactly",
		(code, "External DNS" in text, f"_25._tcp.{PRIMARY}. TLSA {key_tlsa(NEXT)}" in text, f"_443._tcp.{PRIMARY}. TLSA {key_tlsa(NEXT)}" in text),
		(0, True, True, True))

	DNSCFG["answers"] = {a: {"values": [tlsa_of(CURRENT)], "ttl": 86400, "via": "_dane.other.net"} for a in ("198.51.100.53", "198.51.100.54")}
	code, text = run("prepare")
	check("prepare with External DNS and an alias at _25._tcp: the record to add belongs at the alias's target",
		(code, f"  _dane.other.net. TLSA {key_tlsa(NEXT)}" in text, f"_25._tcp.{PRIMARY}. TLSA" in text, f"_443._tcp.{PRIMARY}. TLSA {key_tlsa(NEXT)}" in text),
		(0, True, False, True))

	fresh()
	code, text = run("prepare")
	waits = "The switch waits until all" in text
	fresh()
	DNSCFG["dnssec"] = "unvalidated"
	code, text = run("prepare")
	check("prepare, no sender checks DANE: the switch may run at any time, no word of a wait (which it names otherwise)",
		(code, "may run at any time" in text, "The switch waits until all" in text, waits), (0, True, False, True))

	for name, make, want in (
			("a previous key is kept", lambda: write(PREV, key_pem(OTHER)), "A previous key is still kept"),
			("the next file is group-readable", lambda: write(NEXT, key_pem(OTHER), 0o640), "group or other accounts may read it"),
			("the next file is the current key", lambda: write(NEXT, key_pem(CURRENT)), "holds the current key"),
			("the current key file is a link", lambda: (os.rename(KEY, os.path.join(OUTSIDE, "k.pem")), os.symlink(os.path.join(OUTSIDE, "k.pem"), KEY)), "it is a symbolic link"),
			("a link in place of the next key", lambda: (write(os.path.join(OUTSIDE, "n.pem"), key_pem(OTHER)), os.symlink(os.path.join(OUTSIDE, "n.pem"), NEXT)), "it is a symbolic link"),
			("a directory in place of the next key", lambda: os.mkdir(NEXT), "it is not a regular file"),
			("a link in place of the previous key", lambda: (write(os.path.join(OUTSIDE, "p.pem"), key_pem(OTHER)), os.symlink(os.path.join(OUTSIDE, "p.pem"), PREV)), "it is a symbolic link")):
		fresh()
		make()
		snap = snapshot()
		code, text = run("prepare")
		check(f"prepare refuses, {name}: the reason, nothing changed, DNS not updated",
			(code, want in text, snapshot() == snap, len(DNS_UPDATES)), (1, True, True, 0))

	# A next file that appears while the key is made is not overwritten.
	fresh()
	real = tls_key.SslDir.write_file

	def racing(self, name, data, mode, replace):
		write(NEXT, key_pem(OTHER))
		return real(self, name, data, mode, replace)
	tls_key.SslDir.write_file = racing
	try:
		code, text = run("prepare")
	finally:
		tls_key.SslDir.write_file = real
	check("prepare: a next file that appears meanwhile is not overwritten, no temporary file left",
		(code, key_tlsa(NEXT) == tlsa_of(OTHER), "nothing was overwritten" in text, [f for f in os.listdir(SSL) if f.startswith(".")]), (1, True, True, []))


# --- the wait

def case_wait():
	fresh()
	run("prepare")
	nxt = key_tlsa(NEXT)
	# Not seen: a name server still serves only the current record.
	DNSCFG["answers"] = {"192.0.2.2": [tlsa_of(CURRENT)]}
	DNSCFG["servers"] = [("ns1.box.example.com", ["192.0.2.1"]), ("ns2.example.net", ["192.0.2.2"])]
	snap = snapshot()
	code, text = run("switch")
	check("wait, not seen on all name servers: refused, the server named, nothing switched, no first sighting",
		(code, "not confirmed: ns2.example.net" in text, os.path.exists(NEXT), (state()["next"] or {}).get("first_seen"), CA_CALLS),
		(1, True, True, None, []))
	# Seen now (both serve it): too early.
	DNSCFG["answers"] = {}
	code, text = run("switch")
	earliest = tls_key.when(T0 + 2 * 86400)
	check("wait, seen just now: refused with the earliest time (twice the TTL), the first sighting remembered",
		(code, f"until {earliest}" in text, state()["next"]["first_seen"]), (1, True, T0))
	CLOCK[0] = T0 + 86400
	code, text = run("switch")
	check("wait, seen a day ago: still refused", (code, f"until {earliest}" in text, os.path.exists(NEXT)), (1, True, True))
	# A name server that does not answer: not confirmed, the sighting kept.
	DNSCFG["answers"] = {"192.0.2.2": "silent"}
	CLOCK[0] = T0 + 2 * 86400 + 60
	code, text = run("switch")
	check("wait, a name server does not answer: refused (not confirmed), the first sighting kept",
		(code, "not confirmed: ns2.example.net" in text, state()["next"]["first_seen"]), (1, True, T0))
	# One that answers without the record: the wait starts again.
	DNSCFG["answers"] = {"192.0.2.2": [tlsa_of(CURRENT)]}
	run("status")
	check("wait, a name server answers without the record: the first sighting forgotten", state()["next"]["first_seen"], None)
	DNSCFG["answers"] = {}
	run("status")
	check("wait, served again: the clock starts again", state()["next"]["first_seen"], CLOCK[0])
	CLOCK[0] += 2 * 86400 + 60
	code, text = run("switch")
	check("wait, seen long enough: the switch runs", (code, key_tlsa(KEY), os.path.exists(NEXT)), (0, nxt, False))

	# A TTL other than a day: twice that.
	fresh()
	DNSCFG["ttl"] = 300
	run("prepare")
	run("status")
	CLOCK[0] += 500
	code, text = run("switch")
	check("wait, TTL 300: refused before 600 s", (code, f"until {tls_key.when(T0 + 600)}" in text), (1, True))
	CLOCK[0] = T0 + 601
	code, text = run("switch")
	check("wait, TTL 300: the switch runs after 600 s", code, 0)

	# Not validated, or no TLSA record: nothing to wait for.
	for kind, want in (("unvalidated", "not DNSSEC-validated"), ("absent", "there is no TLSA record in DNS")):
		fresh()
		DNSCFG["dnssec"] = kind
		DNSCFG["servers"] = [("ns1.provider.example", ["198.51.100.53"])]
		DNSCFG["answers"] = {"198.51.100.53": "silent"}
		run("prepare")
		code, text = run("switch")
		check(f"wait, TLSA records {kind}: the switch runs at once and says why", (code, want in text, "nothing to wait for" in text), (0, True, True))

	# Not validated, but the resolver does not validate at all: only when the
	# zone has no DS record is there nothing to wait for.
	for validates, ds, ready, want in (
			(False, True, False, "cannot be told"),
			(RuntimeError("SERVFAIL"), True, False, "cannot be told"),
			(False, RuntimeError("timeout"), False, "cannot be told"),
			(False, False, True, "has no DS record")):
		fresh()
		DNSCFG.update(dnssec="unvalidated", validates=validates, ds=ds)
		DNSCFG["servers"] = [("ns1.provider.example", ["198.51.100.53"])]
		DNSCFG["answers"] = {"198.51.100.53": "silent"}
		run("prepare")
		code, text = run("switch")
		check(f"wait, records without AD, resolver validates: {validates!r}, zone has DS: {ds!r}: " + ("switches, says why" if ready else "refused, cannot be told"),
			(code, want in text, key_tlsa(KEY) != tlsa_of(CURRENT)), (0 if ready else 1, True, ready))
	# No TLSA record through the resolver, but the name servers serve them
	# (a negative answer in its cache): no shortcut, the normal wait.
	fresh()
	DNSCFG["dnssec"] = "absent"
	run("prepare")
	code, text = run("switch")
	check("wait, no TLSA record through the resolver but at the name servers: no shortcut, refused until twice the TTL",
		(code, "until" in text, "nothing to wait for" in text), (1, True, False))

	# A CNAME at _25._tcp whose target lies in another provider's zone: the
	# target's own name servers are asked; one of them without the record
	# holds the switch back; target servers that cannot be found too.
	alias = {"alias": "_dane.other.net.", "alias_ttl": 300, "error": "_25._tcp.box.example.com is an alias (CNAME) of _dane.other.net., which this name server does not answer for (the answer is not authoritative)"}
	for label, target_answers, ready in (("all serve the next key's record", ["box", "box"], True),
			("one of them lacks it", ["box", "old"], False),
			("they cannot be found", None, False)):
		fresh()
		DNSCFG["servers"] = [("ns1.provider.example", ["198.51.100.53"])]
		DNSCFG["answers"] = {"198.51.100.53": alias}
		if target_answers is not None:
			DNSCFG["alias_zones"] = {"_dane.other.net": ("other.net", [("ns1.other.net", ["203.0.113.5"]), ("ns2.other.net", ["203.0.113.6"])])}
			for addr, a in zip(("203.0.113.5", "203.0.113.6"), target_answers):
				DNSCFG["answers"][addr] = [tlsa_of(CURRENT)] if a == "old" else a
		run("prepare")
		CLOCK[0] += 2 * 86400 + 60
		_c, status_text = run("status")  # a sighting, if any, is now; the switch then waits again
		CLOCK[0] += 2 * 86400 + 60
		code, text = run("switch")
		check(f"wait, a CNAME to another provider's zone, its name servers: {label}: " + ("confirmed, the switch runs" if ready else "not confirmed, refused")
			+ ("; status lists them" if target_answers else ""),
			(code, "ns1.other.net (for _dane.other.net) (203.0.113.5)" in status_text), (0 if ready else 1, bool(target_answers)))

	# The target is an alias into a third zone: its name servers decide; one
	# that leads back to the first is an error, not an endless loop.
	for label, last, ready in (("whose name servers serve the record", "box", True), ("whose name server lacks it", "old", False), ("that leads back", "loop", False)):
		fresh()
		DNSCFG["servers"] = [("ns1.provider.example", ["198.51.100.53"])]
		DNSCFG["alias_zones"] = {"_dane.other.net": ("other.net", [("ns1.other.net", ["203.0.113.5"])]), "_dane.third.org": ("third.org", [("ns1.third.org", ["203.0.113.9"])])}
		DNSCFG["answers"] = {"198.51.100.53": alias, "203.0.113.5": dict(alias, alias="_dane.third.org."),
			"203.0.113.9": {"box": "box", "old": [tlsa_of(CURRENT)], "loop": alias}[last]}
		run("prepare")
		_c, status_text = run("status")
		CLOCK[0] += 2 * 86400 + 60
		code, text = run("switch")
		check(f"wait, a CNAME to an alias into a third zone {label}: " + ("confirmed, the switch runs" if ready else "refused"),
			(code, "an alias of _dane.third.org" in status_text, "lead back to _dane.other.net" in status_text), (0 if ready else 1, last != "loop", last == "loop"))

	# Cannot be told (no AD and no proof, or a lookup that fails): the full
	# wait, which is safe either way; the remark stays as a note.
	for label, cfg in (("the TLSA lookup fails", {"dnssec": RuntimeError("SERVFAIL")}),
			("no AD, a resolver that does not validate, DS records", {"dnssec": "unvalidated", "validates": False, "ds": True}),
			("no AD, the root lookup fails", {"dnssec": "unvalidated", "validates": RuntimeError("timeout"), "ds": True})):
		fresh()
		run("prepare")
		DNSCFG.update(cfg)
		CLOCK[0] += 86400
		code, text = run("switch")
		check(f"wait, {label}: refused before twice the TTL, with the note", (code, "cannot be told" in text, "until" in text, os.path.exists(NEXT)), (1, True, True, True))
		CLOCK[0] += 86400 + 60
		code, text = run("switch")
		check(f"wait, {label}: after the full wait the switch runs, the note in its output", (code, "full wait applies" in text, ports_ok(text)), (0, True, True))
	fresh()
	run("prepare")
	DNSCFG.update(dnssec="unvalidated", validates=RuntimeError("timeout"), ds=True)
	code, text = run("status")
	check("status, the root lookup fails: says that the check failed, not that the resolver does not validate",
		("the check whether it validates" in text, "it does not validate" in text), (True, False))

	# The state file lost (a moved box): the wait starts at the next sighting.
	fresh()
	run("prepare")
	run("status")
	os.unlink(STATE)
	CLOCK[0] = T0 + 3 * 86400
	code, text = run("switch")
	check("wait, state file missing: the sighting now, refused until twice the TTL from now",
		(code, state()["next"]["first_seen"], f"until {tls_key.when(T0 + 5 * 86400)}" in text), (1, T0 + 3 * 86400, True))

	# Whatever else goes wrong with one server's answer only counts as no
	# answer of that server.
	fresh()
	run("prepare")
	tls_key.dns_ask = lambda *a, **k: (_ for _ in ()).throw(ValueError("odd answer"))
	try:
		results = {c: run(c) for c in ("status", "switch", "nightly")}
	finally:
		tls_key.dns_ask = fake_ask
	check("an answer that cannot be read: status, switch and nightly do not end with it",
		([r[0] for r in results.values()], "no usable answer (ValueError: odd answer)" in results["status"][1]), ([0, 1, 0], True))

	# --no-wait: no name server asked, the risk named.
	fresh()
	run("prepare")
	del ASKED[:]
	code, text = run("switch", "--no-wait")
	check("--no-wait: switches without asking the name servers, names the risk",
		(code, ASKED, "defers its mail" in text, key_tlsa(KEY) != tlsa_of(CURRENT)), (0, [], True, True))


# --- the switch

def ports_ok(text):
	return all(f"port {p}: the new key" in text for p in (25, 587, 465, 993, 995, 443))


def case_switch_self_signed():
	fresh()
	run("prepare")
	nxt = key_tlsa(NEXT)
	wait_over()
	code, text = run("switch")
	check("switch, self-signed: done, every port presents the new key", (code, ports_ok(text)), (0, True))
	check("switch, self-signed: the keys moved (current = next, previous = old), the next file gone",
		(key_tlsa(KEY), key_tlsa(PREV), os.path.exists(NEXT)), (nxt, tlsa_of(CURRENT), False))
	cert = x509.load_pem_x509_certificate(read(os.path.realpath(LINK)))
	check("switch, self-signed: the link leads to a new self-signed certificate of the new key, in ssl/",
		(tlsa_of(cert.public_key()), cert.issuer == cert.subject, os.path.dirname(os.path.realpath(LINK)) == SSL), (nxt, True, True))
	check("switch, self-signed: Postfix and Dovecot restarted, nginx and DNS updated, no CA asked",
		(sorted(set(RESTARTS)), len(DNS_UPDATES) >= 2, len(WEB_UPDATES) >= 1, CA_CALLS), (["dovecot", "postfix"], True, True, []))
	st = state()
	check("switch, self-signed: remembered as done, the previous key with the time of the switch",
		(st["switch"]["proof"], st["switch"]["to"], st["prev"]["tlsa"], st["prev"]["since"], "next" in st), ("ok", nxt, tlsa_of(CURRENT), CLOCK[0], False))
	code, text = run("switch")
	check("switch again after it was done: nothing to do", (code, "Nothing to do" in text), (0, True))
	code, text = run("prepare")
	check("prepare after the switch: refused while the previous key is kept", (code, "A previous key is still kept" in text), (1, True))


def case_switch_ca():
	fresh(ca=True)
	run("prepare")
	nxt = key_tlsa(NEXT)
	wait_over()
	code, text = run("switch")
	check("switch, CA: the certificates requested for the next key, grouped by zone", (code, sorted(sorted(c) for c in CA_CALLS)),
		(0, [["box.example.com", "example.com", "www.example.com"], ["other.org"]]))
	cert = x509.load_pem_x509_certificate(read(os.path.realpath(LINK)))
	check("switch, CA: the link leads to the CA's certificate of the new key, every port presents it",
		(tlsa_of(cert.public_key()), cert.issuer == CA_NAME, ports_ok(text)), (nxt, True, True))
	certs = sslc.get_ssl_certificates(ENV)
	check("switch, CA: the other names use certificates of the new key", certs["other.org"]["private-key"], KEY)

	# The box's name is refused by the CA: nothing switched.
	fresh(ca=True)
	run("prepare")
	wait_over()
	CA_FAIL.add(PRIMARY)
	snap_link = os.readlink(LINK)
	code, text = run("switch")
	check("switch, CA refuses the box's name: refused, the keys and the link unchanged, the CA's answer shown",
		(code, key_tlsa(KEY), os.path.exists(NEXT), os.path.exists(PREV), os.readlink(LINK) == snap_link, "The CA refused box.example.com" in text, RESTARTS),
		(1, tlsa_of(CURRENT), True, False, True, True, []))
	# Second run: only what is missing is requested (other.org got its certificate).
	CA_FAIL.clear()
	del CA_CALLS[:]
	code, text = run("switch")
	check("switch again after a partial failure: only the missing certificate is requested, then the switch",
		(code, CA_CALLS, ports_ok(text)), (0, [["box.example.com", "example.com", "www.example.com"]], True))

	# Another name is refused: the switch goes on, that name keeps its old certificate.
	fresh(ca=True)
	run("prepare")
	wait_over()
	CA_FAIL.add("other.org")
	code, text = run("switch")
	certs = sslc.get_ssl_certificates(ENV)
	check("switch, CA refuses another name: switched, that name named and served through the previous key",
		(code, "other.org: The CA refused other.org." in text, certs["other.org"]["private-key"], key_tlsa(PREV)), (0, True, PREV, tlsa_of(CURRENT)))

	# A group of several names refused: certbot's answer once, with the names.
	fresh(ca=True)
	run("prepare")
	wait_over()
	WEB.append("mail.other.org")
	try:
		write(os.path.join(SSL, "mail.other.org-20270315-33333333.pem"), issue(CURRENT.public_key(), ["mail.other.org", "other.org"], 60), 0o644)
		CA_FAIL.add("mail.other.org")
		code, text = run("switch")
	finally:
		WEB.remove("mail.other.org")
	check("switch, CA refuses a group of two names: its answer printed once, with both names",
		(code, text.count("The CA refused mail.other.org."), "  other.org, mail.other.org: The CA refused mail.other.org." in text or "  mail.other.org, other.org: The CA refused mail.other.org." in text),
		(0, 1, True))

	# The box's name cannot be provisioned (its DNS leads elsewhere): the by-hand path.
	fresh(ca=True)
	run("prepare")
	wait_over()
	WRONG_DNS.add(PRIMARY)
	snap = snapshot()
	code, text = run("switch")
	check("switch, the box's name cannot be provisioned: refused with the instructions, no CA asked, nothing changed but the sighting",
		(code, "tls_key.py csr" in text, "tls_key.py install-cert" in text, CA_CALLS, {k: v for k, v in snapshot().items() if k != STATE} == {k: v for k, v in snap.items() if k != STATE}),
		(1, True, True, [], True))
	code, csr_text = run("csr", "extra.example.com")
	csr = x509.load_pem_x509_csr(csr_text.encode())
	names = sorted(csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName))
	check("csr: a request with the next key for the names of the current certificate and the extra ones",
		(code, tlsa_of(csr.public_key()) == key_tlsa(NEXT), names), (0, True, ["box.example.com", "example.com", "extra.example.com", "www.example.com"]))
	issued = os.path.join(OUTSIDE, "issued.pem")
	write(issued, issue(CURRENT.public_key(), [PRIMARY]), 0o644)
	code, text = run("install-cert", issued)
	check("install-cert: a certificate of another key refused", (code, "not for the next key" in text), (1, True))
	write(issued, issue(csr.public_key(), [PRIMARY], self_signed_key=serialization.load_pem_private_key(read(NEXT), None)), 0o644)
	code, text = run("install-cert", issued)
	check("install-cert: a self-signed certificate refused", (code, "SELF-SIGNED" in text), (1, True))
	write(issued, issue(csr.public_key(), names), 0o644)
	code, text = run("install-cert", issued)
	installed = [n for n in os.listdir(SSL) if n.startswith("box.example.com-") and n not in ("box.example.com-20270315-11111111.pem",)]
	check("install-cert: the CA's certificate of the next key put into ssl/ under its usual name", (code, len(installed)), (0, 1))
	do_web_update(ENV)
	check("install-cert: as it says, nginx serves it for the other names it covers at its next update, through the next key file; the box's name keeps the current one",
		("nginx serves it for example.com, extra.example.com, www.example.com" in text, NGINX.get("example.com"), NGINX.get(PRIMARY)), (True, NEXT, KEY))
	code, text = run("switch")
	check("switch after install-cert: the box's name not requested, the switch done",
		(code, [c for c in CA_CALLS if PRIMARY in c], ports_ok(text)), (0, [], True))

	# A certificate of the next key that is there already: not requested
	# again unless the nightly renewal would renew it (14 days or less left).
	for days, requested in ((21, False), (12, True)):
		fresh(ca=True)
		run("prepare")
		nxt_pub = serialization.load_pem_private_key(read(NEXT), None).public_key()
		write(os.path.join(SSL, "other.org-next.pem"), issue(nxt_pub, ["other.org"], days), 0o644)
		wait_over()
		code, text = run("switch")
		check(f"switch, other.org has a certificate of the next key with {days - 1} days left: " + ("requested again (the renewal's 14 days)" if requested else "not requested again"),
			(code, any("other.org" in c for c in CA_CALLS)), (0, requested))

	# A CA that issues certificates without a Common Name (B233): the nightly
	# provisioning and the switch install them.
	fresh()
	CA_CN[0] = False
	ret = sslc.provision_certificates(ENV, limit_domains=None)
	cert = x509.load_pem_x509_certificate(read(os.path.realpath(LINK)))
	check("provisioning, a CA without CN (B233): installed under the first name, the box's name uses it",
		([r["result"] for r in ret if isinstance(r, dict) and r.get("result") != "skipped"], cert.issuer == CA_NAME, len(cert.subject),
			os.path.basename(os.path.realpath(LINK)).startswith("box.example.com-")),
		(["installed", "installed"], True, 0, True))
	run("prepare")
	wait_over()
	code, text = run("switch")
	cert = x509.load_pem_x509_certificate(read(os.path.realpath(LINK)))
	check("switch, a CA without CN (B233): the certificates of the next key installed, the switch done",
		(code, tlsa_of(cert.public_key()) == key_tlsa(KEY), len(cert.subject), ports_ok(text)), (0, True, 0, True))

	# A first name of more than 64 characters (B234): the request goes out
	# with an empty subject and all names as Subject Alternative Names.
	fresh()
	long_name = "a" * 55 + ".example.com"
	key = serialization.load_pem_private_key(read(KEY), None)
	installed = []
	del CSRS[:]
	ret = sslc.request_certificates(ENV, [[long_name, "example.com"]], lambda: key, lambda fn: installed.append(read(fn)))
	check("a first name of 67 characters (B234): requested without a Common Name, all names as SANs, installed",
		call(lambda: ([r["result"] for r in ret], len(CSRS[0].subject),
			sorted(CSRS[0].extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)), len(installed))),
		(["installed"], 0, sorted([long_name, "example.com"]), 1))

	# A service that does not come up with the new key: no traceback, the
	# service named, the other steps done, the ports checked, exit 2 with
	# the way back, the state "not finished"; every run again does the same
	# until it comes up.
	for where in ("in the post-install step", "in the tool's own restart"):
		fresh()
		run("prepare")
		wait_over()
		FAIL_RESTART.add("dovecot")
		if where == "in the tool's own restart":
			# The link is in place already: the post-install step restarts nothing.
			real_post = sslc.post_install_func
			sslc.post_install_func = lambda env, update_dns=True: [do_web_update(env).strip(), do_dns_update(env).strip()]
		try:
			code, text = run("switch")
		finally:
			if where == "in the tool's own restart":
				sslc.post_install_func = real_post
		check(f"switch, Dovecot does not restart ({where}): exit 2, Dovecot named, the ports checked, the way back, no traceback",
			(code, "dovecot did not restart" in text, "port 993: NOT THE NEW KEY" in text, "port 25: the new key" in text, "way back" in text.lower() or "go back" in text, "Traceback" in text),
			(2, True, True, True, True, False))
		check(f"switch, Dovecot does not restart ({where}): the keys moved, nginx and DNS updated, the state not finished",
			(key_tlsa(KEY) != tlsa_of(CURRENT), SERVICES["nginx"] == key_tlsa(KEY), state()["switch"]["proof"], state()["switch"]["restarted"]),
			(True, True, "failed", False))
		code, text = run("switch")
		check(f"switch again, Dovecot still does not restart ({where}): the same, no traceback", (code, "dovecot did not restart" in text), (2, True))
		code, text = run("nightly")
		check(f"nightly, Dovecot did not restart ({where}): the switch is not finished", "has not been finished" in text, True)
		FAIL_RESTART.clear()
		code, text = run("switch")
		check(f"switch again once Dovecot restarts ({where}): every port presents the new key, done",
			(code, ports_ok(text), state()["switch"]["proof"]), (0, True, "ok"))

	# A port that presents another key although the restarts went through.
	fresh()
	run("prepare")
	wait_over()
	tls_key.utils.shell = lambda *a, **k: 0  # the restart "works" but changes nothing
	real_post = sslc.post_install_func
	sslc.post_install_func = lambda env, update_dns=True: []
	try:
		code, text = run("switch")
	finally:
		tls_key.utils.shell = fake_shell
		sslc.post_install_func = real_post
	check("switch, port 993 still presents the old key: exit 2, loud, the way back printed",
		(code, "NOT EVERY PORT PRESENTS THE NEW KEY" in text, "port 993: NOT THE NEW KEY" in text, "go back" in text),
		(2, True, True, True))
	code, text = run("switch")
	check("switch again once the services restart: every port presents the new key, done", (code, ports_ok(text), state()["switch"]["proof"]), (0, True, "ok"))


# --- back: to the previous key while it is kept

def back_ports_ok(text):
	return all(f"port {p}: the previous key" in text for p in (25, 587, 465, 993, 995, 443))


def case_back():
	fresh(ca=True)
	run("prepare")
	nxt = key_tlsa(NEXT)
	wait_over()
	first_seen = state()["next"]["first_seen"]
	run("switch")
	del RESTARTS[:]
	code, text = run("back")
	check("back: the previous key is current again, the link on its certificate, every port presents it",
		(code, key_tlsa(KEY), link_tlsa(), back_ports_ok(text), sorted(set(RESTARTS))),
		(0, tlsa_of(CURRENT), tlsa_of(CURRENT), True, ["dovecot", "postfix"]))
	check("back: the key switched to is the staged next key again, no previous key, its first sighting kept",
		(key_tlsa(NEXT), os.path.exists(PREV), state()["next"]["tlsa"], state()["next"]["first_seen"]), (nxt, False, nxt, first_seen))
	check("back: every key file nginx names is there", all(os.path.exists(k) for k in NGINX.values()), True)
	code, text = run("back")
	check("back again after it was done: nothing to do", (code, "Nothing to do" in text), (0, True))
	code, text = run("switch")
	check("switch again after back: no new wait, the switch done", (code, key_tlsa(KEY), ports_ok(text)), (0, nxt, True))

	# After a switch that did not finish (a port with the old key): back.
	fresh()
	run("prepare")
	wait_over()
	tls_key.utils.shell = lambda *a, **k: 0
	real_post = sslc.post_install_func
	sslc.post_install_func = lambda env, update_dns=True: []
	try:
		code, text = run("switch")
	finally:
		tls_key.utils.shell = fake_shell
		sslc.post_install_func = real_post
	check("a switch that did not finish: exit 2, the way back names back", (code, "management/tls_key.py back" in text), (2, True))
	code, text = run("back")
	check("back after it: the previous key on every port", (code, back_ports_ok(text), key_tlsa(KEY)), (0, True, tlsa_of(CURRENT)))
	code, text = run("nightly")
	check("back after it: the nightly step does not call anything unfinished", "has not been finished" in text, False)

	# Refusals, nothing changed.
	for name, make, want in (
			("no previous key", lambda: None, "nothing to go back to"),
			("a next key staged meanwhile", lambda: write(NEXT, key_pem(OTHER)), "Abort it first"),
			("no certificate of the previous key left", lambda: [os.unlink(os.path.join(SSL, n)) for n in os.listdir(SSL)
				if n.endswith(".pem") and not n.startswith("ssl_") and tlsa_of(x509.load_pem_x509_certificate(read(os.path.join(SSL, n))).public_key()) == tlsa_of(CURRENT)],
				"no valid certificate of the previous key")):
		fresh(ca=True)
		run("prepare")
		wait_over()
		if name != "no previous key":
			run("switch")
		make()
		snap = snapshot()
		code, text = run("back")
		check(f"back refused, {name}: the reason, nothing changed", (code, want in text, {k: v for k, v in snapshot().items() if k != STATE} == {k: v for k, v in snap.items() if k != STATE}), (1, True, True))

	# The previous key's certificate from the CA is gone (run out, cleaned
	# away), a self-signed one of it is still there: back refuses on a box
	# whose certificate is from a CA, unless told to accept it.
	def drop_prev_certs():
		for n in os.listdir(SSL):
			p = os.path.join(SSL, n)
			if n.endswith(".pem") and os.path.isfile(p) and not os.path.islink(p) and not n.startswith("ssl_private_key"):
				if tlsa_of(x509.load_pem_x509_certificate(read(p)).public_key()) == tlsa_of(CURRENT):
					os.unlink(p)
	fresh(ca=True)
	run("prepare")
	wait_over()
	run("switch")
	drop_prev_certs()
	write(os.path.join(SSL, PRIMARY + "-selfsigned-20260601.pem"), issue(CURRENT.public_key(), [PRIMARY], 200, self_signed_key=CURRENT), 0o644)
	snap = snapshot()
	code, text = run("back")
	check("back, only a self-signed certificate of the previous key left on a box with a CA certificate: refused, the reason and the option named, nothing changed",
		(code, "only a self-signed certificate is left" in text, "--accept-self-signed" in text, {k: v for k, v in snapshot().items() if k != STATE} == {k: v for k, v in snap.items() if k != STATE}),
		(1, True, True, True))
	code, text = run("back", "--accept-self-signed")
	cert = x509.load_pem_x509_certificate(read(os.path.realpath(LINK)))
	check("back --accept-self-signed: back on the previous key with its self-signed certificate, said so",
		(code, key_tlsa(KEY), cert.issuer == cert.subject, "self-signed" in text, back_ports_ok(text)), (0, tlsa_of(CURRENT), True, True, True))

	# No certificate of the previous key at all: refused with the way to
	# supply one; csr --previous, install-cert, then back.
	fresh(ca=True)
	run("prepare")
	wait_over()
	run("switch")
	drop_prev_certs()
	code, text = run("back")
	check("back, no certificate of the previous key left: refused, the way to supply one named", (code, "csr --previous" in text, "install-cert" in text), (1, True, True))
	code, csr_text = run("csr", "--previous")
	csr = x509.load_pem_x509_csr(csr_text.encode())
	check("csr --previous: a request with the previous key", (code, tlsa_of(csr.public_key())), (0, tlsa_of(CURRENT)))
	issued = os.path.join(OUTSIDE, "prev.pem")
	write(issued, issue(csr.public_key(), [PRIMARY, "example.com", "www.example.com"]), 0o644)
	code, text = run("install-cert", issued)
	check("install-cert of a certificate of the previous key while it is kept: installed, for back", (code, "for the previous key" in text), (0, True))
	code, text = run("back")
	cert = x509.load_pem_x509_certificate(read(os.path.realpath(LINK)))
	check("back after it: on the previous key with the CA's certificate", (code, key_tlsa(KEY), cert.issuer == CA_NAME, back_ports_ok(text)), (0, tlsa_of(CURRENT), True, True))

	# External DNS without the previous key's record any more: back refuses
	# while the records are validated, unless --no-wait.
	fresh(ca=True)
	run("prepare")
	nxt = key_tlsa(NEXT)
	wait_over()
	run("switch")
	DNSCFG["servers"] = [("ns1.provider.example", ["198.51.100.53"])]
	DNSCFG["answers"] = {"198.51.100.53": [nxt]}
	snap = snapshot()
	code, text = run("back")
	check("back, a name server without the previous key's record: refused, the server named, nothing changed",
		(code, "ns1.provider.example" in text, "--no-wait" in text, {k: v for k, v in snapshot().items() if k != STATE} == {k: v for k, v in snap.items() if k != STATE}),
		(1, True, True, True))
	check("back, the same: says how long to wait after the record is back", "served it for its TTL (24 hours;" in text, True)
	DNSCFG["dnssec"] = "unvalidated"
	code, text = run("back")
	check("back, the same with records that are not validated (the resolver validates): goes back", (code, back_ports_ok(text)), (0, True))
	fresh(ca=True)
	run("prepare")
	nxt = key_tlsa(NEXT)
	wait_over()
	run("switch")
	DNSCFG["servers"] = [("ns1.provider.example", ["198.51.100.53"])]
	DNSCFG["answers"] = {"198.51.100.53": [nxt]}
	del ASKED[:]
	code, text = run("back", "--no-wait")
	check("back --no-wait: no name server asked, back on the previous key", (code, ASKED, back_ports_ok(text)), (0, [], True))
	DNSCFG["answers"] = {"198.51.100.53": "silent"}
	fresh(ca=True)
	run("prepare")
	wait_over()
	run("switch")
	DNSCFG["servers"] = [("ns1.provider.example", ["198.51.100.53"])]
	DNSCFG["answers"] = {"198.51.100.53": "silent"}
	code, text = run("back")
	check("back, a name server that does not answer: no reason to refuse (the way back is not held up)", (code, back_ports_ok(text)), (0, True))

	# A box that has self-signed certificates only: back takes the
	# previous key's self-signed one without the option.
	fresh()
	run("prepare")
	wait_over()
	run("switch")
	code, text = run("back")
	check("back on a box with self-signed certificates: no option needed", (code, key_tlsa(KEY), back_ports_ok(text)), (0, tlsa_of(CURRENT), True))

	# The same box after more than a year: the previous key's self-signed
	# certificate has run out and nothing renews it.
	fresh()
	run("prepare")
	wait_over()
	run("switch")
	drop_prev_certs()
	code, text = run("back")
	cert = x509.load_pem_x509_certificate(read(os.path.realpath(LINK)))
	check("back on a box with self-signed certificates, the previous key's has run out: a new one is made",
		(code, key_tlsa(KEY), cert.issuer == cert.subject, link_tlsa(), "Made a self-signed certificate for the previous key" in text, back_ports_ok(text)),
		(0, tlsa_of(CURRENT), True, tlsa_of(CURRENT), True, True))

	# Interrupted after each file operation (or before any): prepare refuses
	# and the nightly step says so; before the files moved, switch refuses
	# and abort drops the way back; after they moved, abort refuses; then
	# either back finishes, or switch switches to the next key again.
	def back_stopped(step, rounds=1):
		# A switch (or, with rounds=2, a switch, a way back and a switch
		# again), then a way back that stops at step.
		fresh(ca=True)
		run("prepare")
		nxt = key_tlsa(NEXT)
		wait_over()
		run("switch")
		for _ in range(rounds - 1):
			run("back")
			run("switch")
		target = tls_key if step == "save_state" else tls_key.SslDir
		real = getattr(target, step)
		calls = []

		def crash(*a, **k):
			real(*a, **k)
			calls.append(1)
			if step != "save_state" or len(calls) == 1:  # the first save: the way back noted, nothing moved
				raise Crash(step)
		setattr(target, step, crash)
		try:
			run("back")
		finally:
			setattr(target, step, real)
		return nxt

	for step, moved in (("save_state", False), ("link", False), ("rename", True), ("replace_link", True)):
		nxt = back_stopped(step)
		results = {cmd: run(cmd) for cmd in ("prepare", "nightly")}
		check(f"back stopped after {step}: prepare refuses, the nightly step says so, both name what may follow",
			([results[c][0] for c in ("prepare", "nightly")], all("return to the previous" in r[1] and "has not been finished" in r[1] and ("switch" if moved else "abort") in r[1] for r in results.values())),
			([1, 0], True))
		other = "abort" if moved else "switch"
		code, text = run(other)
		check(f"back stopped after {step}: {other} refuses", (code, "has not been finished" in text), (1, True))
		code, text = run("back")
		check(f"back stopped after {step}: the next back finishes", (code, key_tlsa(KEY), key_tlsa(NEXT), link_tlsa(), back_ports_ok(text)),
			(0, tlsa_of(CURRENT), nxt, tlsa_of(CURRENT), True))
		# The other way out.
		nxt = back_stopped(step)
		if moved:
			code, text = run("switch")
			check(f"back stopped after {step}: switch instead switches to the next key again (no new wait), the way back forgotten",
				(code, key_tlsa(KEY), link_tlsa(), ports_ok(text), "back" in state()), (0, nxt, nxt, True, False))
			# The same with status or the nightly step (both note sightings)
			# between the stop and the switch, after one round of switch, back
			# and switch as in the test runs on a box: the first sighting of
			# the switch to that key still counts.
			for between in ("status", "nightly"):
				nxt = back_stopped(step, rounds=2)
				first_seen = state()["switch"]["first_seen"]
				code_b, text_b = run(between)
				code, text = run("switch")
				check(f"back stopped after {step}, {between} before switch: no new wait, the first sighting of the switch kept"
					+ (", status does not say the keys did not move" if between == "status" else ""),
					(code, state()["switch"]["first_seen"], key_tlsa(KEY), ports_ok(text), "keys not yet moved" in text_b),
					(0, first_seen, nxt, True, False))
		else:
			code, text = run("abort")
			files_after = (key_tlsa(KEY), os.path.exists(NEXT), key_tlsa(PREV))
			check(f"back stopped after {step}: abort drops it, the switched key stays current, the previous key kept",
				(code, files_after, "back" in state(), run("status")[0]), (0, (nxt, False, tlsa_of(CURRENT)), False, 0))
			code, text = run("back")
			check(f"back stopped after {step}, dropped by abort: back can start again", (code, back_ports_ok(text)), (0, True))

	# status shows a way back that is under way.
	back_stopped("link")
	code, text = run("status")
	check("status, a way back that stopped: remembered, with what may follow", ("way back from" in text, "keys not yet moved" in text, "abort to drop it" in text), (True, True, True))

	# Between the key and the link: the pair does not match, switch and back
	# both repair it, and status says so.
	for repair in ("switch", "back"):
		back_stopped("rename")
		code, text = run("status")
		check("status, a way back that stopped between the key and the link: both ways on named, no refusal for the certificate",
			(code, tls_key.BACK_OPTIONS["moved"] in text, "does not match the current key." in text), (0, True, False))
		code, text = run(repair)
		check(f"... and {repair} runs", (code, link_tlsa() == key_tlsa(KEY)), (0, True))

	# A way back whose services fail (exit 2): the switch it names as the
	# other way runs.
	fresh(ca=True)
	run("prepare")
	nxt = key_tlsa(NEXT)
	wait_over()
	run("switch")
	FAIL_RESTART.add("dovecot")
	code, text = run("back")
	check("back, Dovecot does not restart: exit 2, Dovecot named, switch offered", (code, "dovecot did not restart" in text, "management/tls_key.py switch" in text), (2, True, True))
	FAIL_RESTART.clear()
	code, text = run("switch")
	check("... and switch then switches to the next key again", (code, key_tlsa(KEY), ports_ok(text), "back" in state()), (0, nxt, True, False))

	# The same, but the next key's record was lost for a while after the way
	# back (status saw it): its first sighting is forgotten for good.
	fresh(ca=True)
	run("prepare")
	nxt = key_tlsa(NEXT)
	wait_over()
	run("switch")
	FAIL_RESTART.add("dovecot")
	run("back")
	FAIL_RESTART.clear()
	DNSCFG["servers"] = [("ns1.provider.example", ["198.51.100.53"])]
	DNSCFG["answers"] = {"198.51.100.53": [tlsa_of(CURRENT)]}
	run("status")
	DNSCFG["answers"] = {"198.51.100.53": [tlsa_of(CURRENT), nxt]}
	CLOCK[0] += 600
	code, text = run("switch")
	check("a way back that did not finish, then the next key's record lost and back again: switch waits anew", (code, "Not yet" in text, key_tlsa(KEY)), (1, True, tlsa_of(CURRENT)))


# --- interruptions

class Crash(Exception):
	pass


def interrupted(step, ca=False):
	# The switch stops right after `step` (a method of SslDir, or the
	# post-install step); then switch runs again.
	fresh(ca=ca)
	run("prepare")
	nxt = key_tlsa(NEXT)
	wait_over()
	target = tls_key.SslDir if step in ("link", "rename", "replace_link") else sslc
	attr = step if step != "post_install" else "post_install_func"
	real = getattr(target, attr)

	def crash(*a, **k):
		real(*a, **k)
		raise Crash(step)
	setattr(target, attr, crash)
	try:
		code1, text1 = run("switch")
	finally:
		setattr(target, attr, real)
	return nxt, code1, text1


def case_interruptions():
	nxt, code1, _ = interrupted("link")
	code, text = run("status")
	check("interrupted after the hard link: status says the switch stopped after its first step",
		("stopped after its first step" in text, os.path.samefile(KEY, PREV), os.path.exists(NEXT)), (True, True, True))
	code, text = run("nightly")
	check("interrupted after the hard link: the nightly step says so", "has not been finished" in text, True)
	code, text = run("switch")
	check("interrupted after the hard link: the next run finishes", (code, key_tlsa(KEY), key_tlsa(PREV), ports_ok(text)), (0, nxt, tlsa_of(CURRENT), True))

	# Restored from a backup after the first step: the hard link became a
	# copy, and the state is not there.
	nxt, code1, _ = interrupted("link")
	data = read(PREV)
	os.unlink(PREV)
	write(PREV, data)
	os.unlink(STATE)
	code, text = run("switch")
	check("interrupted after the hard link, restored from a backup (a copy, no state): the wait starts again",
		(code, "until" in text, key_tlsa(KEY)), (1, True, tlsa_of(CURRENT)))
	CLOCK[0] += 2 * 86400 + 60
	code, text = run("switch")
	check("interrupted after the hard link, restored from a backup: after the wait the next run finishes",
		(code, key_tlsa(KEY), key_tlsa(PREV), ports_ok(text)), (0, nxt, tlsa_of(CURRENT), True))

	nxt, code1, _ = interrupted("link")
	code, text = run("abort")
	check("interrupted after the hard link: abort removes the link and the next key",
		(code, os.path.exists(PREV), os.path.exists(NEXT), key_tlsa(KEY)), (0, False, False, tlsa_of(CURRENT)))

	nxt, code1, _ = interrupted("rename")
	check("interrupted after the rename: the key moved, the link still on the old certificate",
		(key_tlsa(KEY), link_tlsa()), (nxt, tlsa_of(CURRENT)))
	code, text = run("status")
	check("interrupted after the rename: status says the link must be repaired", "Run switch to repair it" in text, True)
	code, text = run("abort")
	check("interrupted after the rename: abort refused", (code, "switched already" in text), (1, True))
	code, text = run("switch")
	check("interrupted after the rename: the next run repairs the link and finishes",
		(code, link_tlsa(), ports_ok(text), state()["switch"]["proof"]), (0, nxt, True, "ok"))

	# Stopped after the rename, and the certificate of the new key is gone
	# meanwhile: the reason, then install-cert for the current key.
	nxt, code1, _ = interrupted("rename")
	for n in os.listdir(SSL):
		p = os.path.join(SSL, n)
		if os.path.isfile(p) and not os.path.islink(p) and n.endswith(".pem") and not n.startswith("ssl_private_key"):
			if tlsa_of(x509.load_pem_x509_certificate(read(p)).public_key()) == nxt:
				os.unlink(p)
	code, text = run("switch")
	check("interrupted after the rename, no certificate of the new key: the reason, the way to supply one, no restart",
		(code, "There is no valid certificate of the current key" in text, "install-cert" in text, RESTARTS), (1, True, True, []))
	issued = os.path.join(OUTSIDE, "for-current.pem")
	write(issued, issue(serialization.load_pem_private_key(read(KEY), None).public_key(), [PRIMARY]), 0o644)
	code, text = run("install-cert", issued)
	check("install-cert for the current key after such a stop: installed", (code, "for the current key" in text), (0, True))
	code, text = run("switch")
	check("switch after install-cert for the current key: linked, done", (code, link_tlsa(), ports_ok(text)), (0, nxt, True))

	nxt, code1, _ = interrupted("replace_link")
	check("interrupted after the new link: nothing restarted yet", RESTARTS, [])
	code, text = run("switch")
	check("interrupted after the new link: the next run restarts the services and finishes",
		(code, sorted(set(RESTARTS)), ports_ok(text)), (0, ["dovecot", "postfix"], True))

	# The state still had the next key's entry: it must not make the nightly
	# step forget when the key now current was first seen in DNS.
	for step in ("rename", "replace_link"):
		nxt, code1, _ = interrupted(step)
		first_seen = state()["next"]["first_seen"]
		run("switch")
		code, text = run("nightly")
		check(f"interrupted after {step}, finished, nightly: nothing about a next key, the first sighting kept",
			(code, text, "next" in state(), state()["switch"]["first_seen"]), (0, "", False, first_seen))
		run("back")
		code, text = run("switch")
		check(f"interrupted after {step}, finished, nightly, back: switch needs no new wait", (code, key_tlsa(KEY)), (0, nxt))

	nxt, code1, _ = interrupted("post_install", ca=True)
	code, text = run("switch")
	check("interrupted after the post-install step: the next run finishes", (code, ports_ok(text)), (0, True))

	# A reboot in the middle of a switch: nginx did not start with a key and
	# a certificate that do not match, and a reload does not start it.
	nxt, code1, _ = interrupted("rename", ca=True)
	NGINX_DOWN[0], SERVICES["nginx"] = True, None
	code, text = run("switch")
	check("interrupted after the rename, nginx did not start since: the next run starts it and finishes",
		(code, "nginx did not run; started" in text, NGINX_DOWN[0], ports_ok(text)), (0, True, False, True))
	nxt, code1, _ = interrupted("rename", ca=True)
	NGINX_DOWN[0], SERVICES["nginx"] = True, None
	FAIL_RESTART.add("nginx")
	code, text = run("switch")
	check("... and when it does not start: exit 2, said", (code, "nginx does not run and did not start" in text), (2, True))

	# Without the state file (lost after the rename): the next run still repairs.
	nxt, code1, _ = interrupted("rename")
	os.unlink(STATE)
	code, text = run("switch")
	check("interrupted after the rename, state file lost: the next run repairs the link and finishes", (code, link_tlsa(), ports_ok(text)), (0, nxt, True))


# --- abort

def case_abort():
	fresh(ca=True)
	run("prepare")
	nxt = key_tlsa(NEXT)
	wait_over()
	CA_FAIL.add(PRIMARY)
	run("switch")  # gets the certificate for other.org, refuses for the box's name
	del DNS_UPDATES[:]
	code, text = run("abort")
	check("abort: the next key removed, the state forgotten, DNS updated, the leftover certificates named",
		(code, os.path.exists(NEXT), "next" in state(), len(DNS_UPDATES), "files without a key" in text), (0, False, False, 1, True))
	check("abort: the certificate made for that key is ignored by the box", sslc.get_ssl_certificates(ENV)["other.org"]["private-key"], KEY)
	code, text = run("abort")
	check("abort with nothing staged: says so", (code, "nothing to abort" in text), (1, True))

	# abort whose nginx update fails: the hint it gives works.
	fresh(ca=True)
	run("prepare")
	wait_over()
	CA_FAIL.add(PRIMARY)
	run("switch")
	real_web = web_update.do_web_update

	def failing_web(env, without_key_file=None):
		raise subprocess.CalledProcessError(1, ["/usr/sbin/service", "nginx", "reload"])
	web_update.do_web_update = failing_web
	try:
		code, text = run("abort")
	finally:
		web_update.do_web_update = real_web
	check("abort, nginx's update fails: the next key stays, exit 2, says why and to run abort again",
		(code, os.path.exists(NEXT), "nginx's configuration was not updated" in text, "abort again" in text, [run(c)[0] for c in ("prepare", "switch")]), (2, True, True, True, [1, 1]))
	code, text = run("abort")
	check("... and abort again finishes it", (code, os.path.exists(NEXT), "abort" in state(), all(os.path.exists(k) for k in NGINX.values())), (0, False, False, True))

	# After a way back nginx names the next key file for the other names.
	# abort whose DNS update fails, or that is killed at any step: said,
	# prepare and switch refuse, abort again or the nightly step finish it.
	def back_done():
		fresh(ca=True)
		run("prepare")
		wait_over()
		run("switch")
		run("back")
		return key_tlsa(NEXT)

	def consistent():
		return "abort" in state(), os.path.exists(NEXT), all(os.path.exists(k) for k in NGINX.values())

	def failing_dns(env):
		raise subprocess.CalledProcessError(1, ["/usr/sbin/service", "nsd", "reload"])
	for finisher in ("abort", "nightly"):
		back_done()
		named = NEXT in NGINX.values()
		dns_update.do_dns_update = failing_dns
		try:
			code, text = run("abort")
		finally:
			dns_update.do_dns_update = do_dns_update
		check("abort after a way back, the DNS update fails: exit 2, DNS named, nginx updated all the same",
			(named, code, "DNS was not updated" in text, consistent()), (True, 2, True, (True, False, True)))
		del DNS_UPDATES[:]
		refused = [run(c) for c in ("prepare", "switch")]
		status_text = run("status")[1]
		check("... prepare and switch refuse until it is finished, status says so",
			([r[0] for r in refused], all("abort again" in r[1] for r in refused), "abort again" in status_text), ([1, 1], True, True))
		code, text = run(finisher)
		check(f"... {finisher} finishes it", (code, len(DNS_UPDATES), consistent(), run("prepare")[0]), (0, 1, (False, False, True), 0))

	for where in ("save_state", "unlink", "do_dns_update", "do_web_update"):
		for finisher in ("abort", "nightly"):
			back_done()
			target = {"save_state": tls_key, "unlink": tls_key.SslDir, "do_dns_update": dns_update, "do_web_update": web_update}[where]
			real = getattr(target, where)

			def crash(*a, **k):
				if where in ("save_state", "unlink"):
					real(*a, **k)
				raise Crash(where)
			setattr(target, where, crash)
			try:
				run("abort")
			finally:
				setattr(target, where, real)
			there = os.path.exists(NEXT)
			check(f"abort killed at {where}: nginx can be started, every key file it names is there", all(os.path.exists(k) for k in NGINX.values()), True)
			refused = [run(c)[0] for c in ("prepare", "switch")]
			code, text = run(finisher)
			if there and finisher == "nightly":
				check(f"abort killed at {where}, the next key still there: the nightly step only says so", (refused, code, "abort again" in text, os.path.exists(NEXT)), ([1, 1], 0, True, True))
				code, text = run("abort")
			check(f"abort killed at {where}: prepare and switch refuse, {'abort again' if there or finisher == 'abort' else 'the nightly step'} finishes it",
				(refused, code, consistent()), ([1, 1], 0, (False, False, True)))
	# A next key put there after the kill is another one: it stays.
	back_done()
	dns_update.do_dns_update = failing_dns
	try:
		run("abort")
	finally:
		dns_update.do_dns_update = do_dns_update
	write(NEXT, key_pem(OTHER))
	code, text = run("abort")
	check("abort again with another next key put there since: that key stays, the abort is finished", (code, key_tlsa(NEXT), "abort" in state(), "it stays" in text), (0, tlsa_of(OTHER), False, True))

	# The same key staged again later: its record was gone from DNS, so the
	# first sighting of the switch to it counts no more.
	for how in ("abort", "removed by hand, then the nightly step"):
		back_done()
		pem = read(NEXT)
		if how == "abort":
			run("abort")
		else:
			os.unlink(NEXT)
			run("nightly")
		check(f"next key gone after a way back ({how}): nginx names no missing key file", all(os.path.exists(k) for k in NGINX.values()), True)
		CLOCK[0] += 10 * 86400
		write(NEXT, pem)
		run("prepare")
		code, text = run("switch")
		check(f"next key gone after a way back ({how}), the same key staged again: switch waits anew", (code, "Not yet" in text, key_tlsa(KEY)), (1, True, tlsa_of(CURRENT)))
	# ... and without a next key, switch does not call the old switch done.
	back_done()
	os.unlink(NEXT)
	code, text = run("switch")
	check("switch after a way back, the next key removed by hand: nothing to switch, not 'done'", (code, "nothing to switch" in text, "was done" in text), (1, True, False))

	# A command stopped by a file operation names itself in the hint.
	fresh()
	real_write = tls_key.SslDir.write_file

	def failing_write(self, *a, **k):
		raise OSError(28, "No space left on device")
	tls_key.SslDir.write_file = failing_write
	try:
		code, text = run("prepare")
	finally:
		tls_key.SslDir.write_file = real_write
	check("prepare stopped by a failing write: the hint names prepare, not switch", (code, "prepare again" in text, "switch goes on" in text), (1, True, False))

	# A certificate of the next key for another name is the newest one for
	# it: the next update of nginx's configuration gives nginx the next
	# key file for it. abort updates nginx before it removes that file, and
	# once more at its end (something else may have updated it in between).
	fresh(ca=True)
	run("prepare")
	wait_over()
	CA_FAIL.add(PRIMARY)
	run("switch")  # other.org gets its certificate of the next key
	do_web_update(ENV)  # the nightly provisioning's update of nginx
	before = NGINX.get("other.org")
	del WEB_UPDATES[:]
	code, text = run("abort")
	check("abort after nginx got the next key file for another name: nginx updated, every key file it names is there",
		(before, code, len(WEB_UPDATES), NGINX.get("other.org"), all(os.path.exists(k) for k in NGINX.values())),
		(NEXT, 0, 2, KEY, True))
	fresh()
	run("prepare")
	os.unlink(NEXT)
	os.symlink(os.path.join(OUTSIDE, "victim.pem"), NEXT)
	write(os.path.join(OUTSIDE, "victim.pem"), b"keep me")
	code, text = run("abort")
	check("abort with a link in place of the next key: the link removed, its target untouched",
		(code, os.path.lexists(NEXT), read(os.path.join(OUTSIDE, "victim.pem"))), (0, False, b"keep me"))
	# What abort says about the records of the key, with External DNS: those
	# of a key that the box still uses stay, and without a key there are none.
	def provider():
		DNSCFG["servers"] = [("ns1.provider.example", ["198.51.100.53"])]
	fresh(ca=True)
	run("prepare")
	nxt = key_tlsa(NEXT)
	provider()
	code, text = run("abort")
	check("abort with External DNS: names the records to remove", (code, f"DNS provider: {nxt}" in text), (0, True))
	for how in ("a copy", "a hard link"):
		fresh(ca=True)
		if how == "a copy":
			write(NEXT, key_pem(CURRENT))
		else:
			os.link(KEY, NEXT)
		provider()
		code, text = run("abort")
		check(f"abort of a next key that is {how} of the current key: removed, its records and certificates stay",
			(code, os.path.exists(NEXT), key_tlsa(KEY), "at your DNS provider" in text, "does not use them" in text, "still uses" in text),
			(0, False, tlsa_of(CURRENT), False, False, True))
	# nginx down (a reboot in the middle of an abort): abort starts it.
	for fails in (False, True):
		fresh(ca=True)
		run("prepare")
		NGINX_DOWN[0] = True
		if fails:
			FAIL_RESTART.add("nginx")
		code, text = run("abort")
		if fails:
			check("abort, nginx is down and does not start: exit 2, said", (code, "nginx does not run and did not start" in text), (2, True))
		else:
			check("abort, nginx is down: started, said", (code, "nginx did not run; started" in text, NGINX_DOWN[0]), (0, True, False))
	fresh(ca=True)
	os.symlink(os.path.join(OUTSIDE, "victim.pem"), NEXT)
	provider()
	code, text = run("abort")
	check("abort of a link with External DNS: no record named", (code, os.path.lexists(NEXT), "None" in text), (0, False, False))
	fresh()
	os.mkdir(NEXT)
	code, text = run("abort")
	check("abort with a directory in place of the next key: refused", (code, os.path.isdir(NEXT)), (1, True))


# --- the nightly step

def case_nightly():
	fresh()
	code, text = run("nightly")
	check("nightly, no staged key: silent, no state directory made", (code, text, os.path.exists(os.path.dirname(STATE))), (0, "", False))
	run("prepare")
	code, text = run("nightly")
	check("nightly, the first sighting: silent, remembered", (code, text, state()["next"]["first_seen"]), (0, "", T0))
	CLOCK[0] += 86400
	code, text = run("nightly")
	check("nightly, during the wait: silent", (code, text), (0, ""))
	CLOCK[0] += 86400 + 60
	code, text = run("nightly")
	check("nightly, the wait is over: the notice once", ("may be switched now" in text, "tls_key.py switch" in text), (True, True))
	code, text = run("nightly")
	check("nightly, the next night: silent", text, "")
	DNSCFG["answers"] = {"192.0.2.1": [tlsa_of(CURRENT)]}
	code, text = run("nightly")
	check("nightly, a name server lost the record: said once, the wait starts again",
		("no longer served by all name servers" in text, state()["next"]["first_seen"]), (True, None))

	# After the switch: the names on the previous key, then its removal.
	fresh(ca=True)
	run("prepare")
	wait_over()
	CA_FAIL.add("other.org")
	run("switch")
	CA_FAIL.clear()
	del CA_CALLS[:]
	switched = CLOCK[0]
	code, text = run("nightly")
	check("nightly after the switch: a certificate of the current key for the name on the previous key, nginx updated",
		(CA_CALLS, "New certificate of the current TLS key: other.org" in text, sslc.get_ssl_certificates(ENV)["other.org"]["private-key"], os.path.exists(PREV)),
		([["other.org"]], True, KEY, True))
	code, text = run("nightly")
	check("nightly: nothing needs the previous key, but twice the TTL has not passed: kept, silent", (text, os.path.exists(PREV)), ("", True))
	CLOCK[0] = switched + 2 * 86400 + 60
	# nginx's configuration may still name the previous key file (nothing
	# updated it since the new certificate came): nginx first.
	for d in NGINX:
		NGINX[d] = PREV
	real_unlink, named = tls_key.SslDir.unlink, []

	def unlink(self, name):
		named.append((name, os.path.join(SSL, name) in NGINX.values()))
		return real_unlink(self, name)
	real_web = web_update.do_web_update

	def failing_web(env, without_key_file=None):
		raise ValueError("custom.yaml cannot be read")
	web_update.do_web_update = failing_web
	try:
		code, text = run("nightly")
	finally:
		web_update.do_web_update = real_web
	check("nightly: the previous key's time is over, but nginx's update fails: said, the key stays",
		(code, "custom.yaml cannot be read" in text, "tries again" in text, os.path.exists(PREV)), (0, True, True, True))
	del DNS_UPDATES[:]
	tls_key.SslDir.unlink = unlink
	try:
		code, text = run("nightly")
	finally:
		tls_key.SslDir.unlink = real_unlink
	check("nightly: nginx no longer names the previous key file when it is removed", named, [(os.path.basename(PREV), False)])
	check("nightly: twice the TTL after the switch: the previous key removed, DNS updated",
		(os.path.exists(PREV), "Removed the previous TLS key" in text, len(DNS_UPDATES), "prev" in state()), (False, True, 1, False))
	code, text = run("prepare")
	check("prepare after the previous key was removed: a new key can be staged", code, 0)

	# A name on the previous key that cannot get a certificate: named once, the key kept.
	fresh(ca=True)
	run("prepare")
	wait_over()
	CA_FAIL.add("other.org")
	run("switch")
	CA_FAIL.clear()
	WRONG_DNS.add("other.org")
	CLOCK[0] += 10 * 86400
	code, text = run("nightly")
	check("nightly: a name on the previous key that cannot be provisioned: named, the previous key kept",
		("other.org: The domain name does not resolve to this machine" in text, os.path.exists(PREV)), (True, True))
	code, text = run("nightly")
	check("nightly: that name is named once", (text, os.path.exists(PREV)), ("", True))

	# The previous key file gone without the tool (by hand, or a run that
	# stopped before its DNS update): forgotten, and DNS updated.
	os.unlink(PREV)
	del DNS_UPDATES[:]
	code, text = run("nightly")
	check("nightly: the previous key file gone by hand: forgotten, DNS updated, said",
		("prev" in state(), len(DNS_UPDATES), "file is gone; DNS and nginx's configuration no longer use it" in text), (False, 1, True))

	# A next key staged by hand while the previous key is still kept: the
	# previous key still goes when nothing needs it, and only then does the
	# nightly step say that the switch may run.
	fresh(ca=True)
	run("prepare")
	wait_over()
	run("switch")
	switched = CLOCK[0]
	write(NEXT, key_pem(OTHER))
	code, text = run("prepare")
	check("a next key staged by hand while the previous key is kept: prepare refuses", (code, "A previous key is still kept" in text), (1, True))
	notices = []
	for night in range(1, 5):
		CLOCK[0] = switched + night * 86400 + 60
		code, text = run("nightly")
		notices.append((night, os.path.exists(PREV), "may be switched now" in text))
	check("a next key staged by hand while the previous key is kept: the previous key removed after twice the TTL, then the notice",
		notices, [(1, True, False), (2, False, False), (3, False, True), (4, False, False)])
	code, text = run("switch")
	check("... and then the switch to the key staged by hand runs", (code, key_tlsa(KEY)), (0, tlsa_of(OTHER)))

	BUSY[0] = True
	code, text = run("nightly")
	check("nightly while the provisioning runs: skipped with a note", (code, "skipped tonight" in text), (0, True))


# --- the certificate link cannot be read through ssl/

def case_unreadable_link():
	fresh()
	run("prepare")
	target = os.readlink(LINK)
	data = read(target)
	os.unlink(LINK)
	write(LINK, data, 0o644)  # a copy instead of the link
	code, text = run("status")
	check("status, the certificate link is a file: no exception, the reason named",
		(code, "is not a symbolic link" in text), (0, True))
	code, text = run("switch")
	check("switch, the certificate link is a file: refused with the reason, nothing switched",
		(code, "is not a symbolic link" in text, os.path.exists(NEXT)), (1, True, True))
	code, text = run("nightly")
	check("nightly, the certificate link is a file: no exception", code, 0)


# --- a box without staged keys

def case_standard_box():
	for ca in (False, True):
		fresh(ca=ca)
		snap = snapshot()
		results = {cmd: run(cmd) for cmd in ("status", "switch", "abort", "nightly")}
		check(f"no staged key ({'CA' if ca else 'self-signed'}): status, switch, abort and nightly say so and change nothing",
			({c: (r[0], bool(r[1].strip())) for c, r in results.items()}, "nothing to switch" in results["switch"][1],
				"nothing to abort" in results["abort"][1], snapshot() == snap, side_effects()),
			({"status": (0, True), "switch": (1, True), "abort": (1, True), "nightly": (0, False)}, True, True, True, ([], [], 0, 0)))


# --- hostile ssl/

def case_hostile():
	for name, make in (
			("ssl/ replaced by a link", lambda: (os.rename(SSL, os.path.join(OUTSIDE, "ssl")), os.symlink(os.path.join(OUTSIDE, "ssl"), SSL))),
			("ssl/ group-writable", lambda: os.chmod(SSL, 0o775))):
		fresh()
		write(NEXT, key_pem(OTHER))
		make()
		inside = snapshot_of(os.path.realpath(SSL))
		for cmd in ("status", "prepare", "switch", "abort"):
			code, text = run(cmd)
			check(f"{name}: {cmd} refused, nothing changed in it", (code, "root's own" in text or "symbolic link" in text, snapshot_of(os.path.realpath(SSL)) == inside),
				(1, True, True))
	utils.ROOT_DIR_OWNER = os.getuid() + 1
	try:
		fresh()
		code, text = run("prepare")
	finally:
		utils.ROOT_DIR_OWNER = os.getuid()
	check("ssl/ of another owner: prepare refused, no key made", (code, os.path.exists(NEXT)), (1, False))
	fresh()
	os.makedirs(os.path.join(OUTSIDE, "state"))
	os.makedirs(os.path.join(SYSTEM, "var", "lib", "mailinabox"), exist_ok=True)
	os.symlink(os.path.join(OUTSIDE, "state"), os.path.dirname(STATE))
	code, text = run("prepare")
	check("the state directory replaced by a link: prepare refused, nothing written there",
		(code, os.listdir(os.path.join(OUTSIDE, "state"))), (1, []))


def snapshot_of(path):
	return sorted((n, hashlib.sha256(read(os.path.join(path, n))).hexdigest() if os.path.isfile(os.path.join(path, n)) else "x") for n in os.listdir(path))


# --- dns_ask against a stand-in for dnspython: TCP after a truncated or a
# missing UDP answer, only authoritative answers count

def case_dns_ask():
	class Flags:
		RD, AA, TC, AD, DO = 0x100, 0x400, 0x200, 0x20, 0x8000

	class DNSException(Exception):
		pass

	class Timeout(DNSException):
		pass

	class Name(str):
		def to_text(self):
			return self + "."

	class RR:
		def __init__(self, text):
			self.text = text
			self.target = Name(text.rstrip("."))  # for a CNAME

		def to_text(self):
			return self.text

	class RRset(list):
		def __init__(self, name, rdtype, ttl, values):
			super().__init__(RR(v) for v in values)
			self.name, self.rdtype, self.ttl = name, rdtype, ttl

	class Response:
		def __init__(self, flags, rcode=0, answer=()):
			self.flags, self._rcode, self.answer = flags, rcode, list(answer)

		def rcode(self):
			return self._rcode

	class Query:
		flags = Flags.RD

		def __init__(self, qname):
			self.qname = qname.rstrip(".")

	calls = []
	plan = {}

	def answer_for(q, where, i):
		r = plan[where]
		r = r.get(q.qname, r.get(None)) if isinstance(r, dict) else r
		r = r[i]
		if isinstance(r, BaseException):
			raise r
		return r

	def udp(q, where, timeout=None):
		calls.append(("udp", where))
		return answer_for(q, where, 0)

	def tcp(q, where, timeout=None):
		calls.append(("tcp", where))
		return answer_for(q, where, 1)

	mods = {
		"dns": types.ModuleType("dns"),
		"dns.message": types.SimpleNamespace(make_query=lambda qname, *a, **k: Query(qname)),
		"dns.query": types.SimpleNamespace(udp=udp, tcp=tcp),
		"dns.flags": Flags,
		"dns.rcode": types.SimpleNamespace(NOERROR=0, NXDOMAIN=3, to_text=lambda c: {2: "SERVFAIL", 5: "REFUSED"}.get(c, str(c))),
		"dns.rdatatype": types.SimpleNamespace(from_text=lambda t: t, CNAME="CNAME"),
		"dns.name": types.SimpleNamespace(from_text=lambda n: Name(n.rstrip("."))),
		"dns.exception": types.SimpleNamespace(DNSException=DNSException, Timeout=Timeout),
	}
	saved = {k: sys.modules.get(k) for k in mods}
	sys.modules.update(mods)
	for k, v in mods.items():
		if k != "dns":
			setattr(mods["dns"], k.split(".")[1], v)
	q = "_25._tcp." + PRIMARY
	ans = lambda flags, values=("3 1 1 aa",), rcode=0: Response(flags, rcode, [RRset(q, "TLSA", 3600, values)] if values else [])
	plan.update({
		"a": (ans(Flags.AA), None),
		"b": (Response(Flags.AA | Flags.TC), ans(Flags.AA, ("3 1 1 aa", "3 1 1 bb"))),
		"c": (Timeout(), ans(Flags.AA)),
		"d": (Timeout(), Timeout()),
		"e": (ans(0), None),
		"f": (Response(Flags.AA, 3), None),
		"g": (Response(Flags.AA, 5), None),
		# A CNAME at the name (External DNS): followed within the answer;
		# with the target not in it, the same server is asked for it; an
		# error names the alias when it does not answer for it.
		"h": (Response(Flags.AA, 0, [RRset(q, "CNAME", 300, ["_dane.example.net."]), RRset("_dane.example.net", "TLSA", 3600, ["3 1 1 aa", "3 1 1 bb"])]), None),
		"i": {q: (Response(Flags.AA, 0, [RRset(q, "CNAME", 7200, ["_dane.example.net."])]), None),
			"_dane.example.net": (Response(Flags.AA, 0, [RRset("_dane.example.net", "TLSA", 3600, ["3 1 1 bb"])]), None)},
		"j": {q: (Response(Flags.AA, 0, [RRset(q, "CNAME", 300, ["_dane.example.net."])]), None),
			"_dane.example.net": (Response(0, 0, []), None)},
		"k": (Timeout(), EOFError("EOF")),  # accepts the TCP connection and closes it
	})
	try:
		got = {k: REAL_DNS_ASK(k, q) for k in "abcdefghijk"}
	finally:
		for k, v in saved.items():
			if v is None:
				sys.modules.pop(k, None)
			else:
				sys.modules[k] = v
	check("dns_ask: UDP answer; TCP after a truncated one and after none; no answer at all; not authoritative; NXDOMAIN; REFUSED; a CNAME followed in the answer, asked for, or named",
		(got, [c for c in calls if c[1] in "bcd"]),
		({"a": {"values": ["3 1 1 aa"], "ttl": 3600}, "b": {"values": ["3 1 1 aa", "3 1 1 bb"], "ttl": 3600},
			"c": {"values": ["3 1 1 aa"], "ttl": 3600}, "d": {"error": "no answer (Timeout)"},
			"e": {"error": "the answer is not authoritative"}, "f": {"values": [], "ttl": None}, "g": {"error": "REFUSED"},
			"h": {"values": ["3 1 1 aa", "3 1 1 bb"], "ttl": 3600, "via": "_dane.example.net"}, "i": {"values": ["3 1 1 bb"], "ttl": 7200, "via": "_dane.example.net"},
			"j": {"error": f"{q} is an alias (CNAME) of _dane.example.net., which this name server does not answer for (the answer is not authoritative)",
				"alias": "_dane.example.net.", "alias_ttl": 300},
			"k": {"error": "no answer (EOFError)"}},
			[("udp", "b"), ("tcp", "b"), ("udp", "c"), ("tcp", "c"), ("udp", "d"), ("tcp", "d")]))


# --- web_update.py itself: the configuration it writes without a key file

def case_web_update():
	fresh(ca=True)
	run("prepare")
	wait_over()
	CA_FAIL.add(PRIMARY)
	run("switch")  # other.org gets its certificate of the next key
	path, local = os.path.join(MGMT, "web_update.py"), os.path.join(TMP, "local.conf")
	source = read(path).decode()
	assert source.count('"/etc/nginx/conf.d/local.conf"') == 1
	if "rtyaml" not in sys.modules:
		sys.modules["rtyaml"] = types.ModuleType("rtyaml")
	dns_update.get_custom_dns_config = lambda env: []
	real = types.ModuleType("web_update_real")
	real.__file__ = path
	exec(compile(source.replace('"/etc/nginx/conf.d/local.conf"', repr(local)), path, "exec"), real.__dict__)
	real.get_web_domains = web_update.get_web_domains
	nginx, reloads = ["active"], []

	def real_shell(method, args, **k):
		if "is-active" in args:
			return (0 if nginx[0] == "active" else 3), nginx[0] + "\n"
		if nginx[0] == "inactive":
			raise subprocess.CalledProcessError(1, args)  # as systemctl reload does
		reloads.append(nginx[0])
		return 0
	real.shell = real_shell
	os.makedirs(os.path.join(ROOT, "www", "default"), exist_ok=True)
	named = []
	for without in (None, NEXT, None):
		real.do_web_update(ENV, without_key_file=without)
		named.append(NEXT in read(local).decode())
	check("web_update.do_web_update: names the next key file, but not when it is to do without it", named, [True, False, True])
	# nginx is stopped: the file is written, without a reload, which would fail.
	seen = []
	for nr, nginx[0] in enumerate(("active", "inactive", "failed", "activating", "active")):
		del reloads[:]
		try:
			result = real.do_web_update(ENV, without_key_file=None if nr % 2 else NEXT)
		except subprocess.CalledProcessError:
			result = "failed"
		seen.append((nginx[0], result, (NEXT in read(local).decode()) == bool(nr % 2), len(reloads)))
	check("... reloads nginx in every state but a stopped one, which reads the file when it starts",
		seen, [("active", "web updated\n", True, 1), ("inactive", "web updated\n", True, 0), ("failed", "web updated\n", True, 1),
			("activating", "web updated\n", True, 1), ("active", "web updated\n", True, 1)])
	real.do_web_update(ENV)
	# Killed while it writes: nginx's file is still the old one, whole.
	before = read(local)

	def half_open(fn, mode="r", **k):
		f = open(fn, mode, **k)
		if "w" in mode:
			real_write = f.write

			def write_half(text):
				real_write(text[:len(text) // 2])
				f.flush()
				if full[0]:
					raise OSError("No space left on device")
				os._exit(9)
			f.write = write_half
		return f

	def beside():
		return [n for n in os.listdir(TMP) if n.startswith("local.conf") and n != "local.conf"]
	full = [False]
	pid = os.fork()
	if pid == 0:
		real.open = half_open
		with contextlib.suppress(BaseException):
			real.do_web_update(ENV, without_key_file=NEXT)
		os._exit(0)
	code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
	check("web_update.do_web_update killed while it writes (B253): nginx's file is the old one, whole", (code, read(local) == before, len(beside())), (9, True, 1))
	full[0], real.open = True, half_open
	try:
		real.do_web_update(ENV, without_key_file=NEXT)
		failed = False
	except OSError:
		failed = True
	del real.open
	check("... the disk is full: an error, the old file stays, nothing is left beside it, nor of the killed one", (failed, read(local) == before, beside()), (True, True, []))
	os.chmod(local, 0o640)
	real.do_web_update(ENV, without_key_file=NEXT)
	check("... and the next run writes it, with the mode of the old one, and leaves nothing beside it",
		(NEXT in read(local).decode(), oct(os.stat(local).st_mode & 0o777), beside()), (False, "0o640", []))
	# The control panel, the nightly job and this tool can do it at the same time.
	whole = (before, read(local))
	pids = []
	for nr in range(2):
		pid = os.fork()
		if pid == 0:
			code = 1
			with contextlib.suppress(Exception):
				bad = 0
				for turn in range(60):
					real.do_web_update(ENV, without_key_file=NEXT if (turn + nr) % 2 else None)
					bad += read(local) not in whole
				code = 2 if bad else 0
			os._exit(code)
		pids.append(pid)
	check("web_update.do_web_update twice at the same time, 60 times: no error, the file is always whole",
		([os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for pid in pids], beside()), ([0, 0], []))


CASES = {"web_update": case_web_update, "prepare": case_prepare, "wait": case_wait, "switch_self_signed": case_switch_self_signed, "switch_ca": case_switch_ca,
	"interruptions": case_interruptions, "abort": case_abort, "nightly": case_nightly, "back": case_back,
	"unreadable_link": case_unreadable_link, "standard_box": case_standard_box, "hostile": case_hostile, "dns_ask": case_dns_ask}
for case in sys.argv[1:] or CASES:
	CASES[case]()

shutil.rmtree(TMP)
if FAILED:
	print(f"\n{len(FAILED)} case(s) failed")
	sys.exit(1)
print("\nall cases passed")
