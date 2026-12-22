#!/usr/bin/env python3
"""
Offline test of the TLS keys in $STORAGE_ROOT/ssl -- python3 with the
cryptography and idna modules (which the box's management daemon uses too),
no box needed. The keys and the certificate are made by the test. Run as an
ordinary user: "root's own" is this user here (utils.ROOT_DIR_OWNER, as in
tests/fork/storage-dirs.py), and rtyaml, dnspython and the modules that need
a box are replaced by stand-ins (YAML as JSON, a resolver that answers from
a table).

  * the scan of ssl/ for certificates and keys (get_ssl_certificates,
    B230): an encrypted private key there (PKCS#8, as openssl genpkey and
    genrsa write it with a passphrase, also under the name of a staged key)
    is skipped instead of ending the scan with TypeError; the box's
    certificate is still found, and the DNS zones are still built;
  * a second file in ssl/ with the box's key (a copy that an administrator
    keeps, a staged key that is the current one), listed before or after
    ssl_private_key.pem (B231): the box's name still has its certificate
    with ssl_private_key.pem; the post-install step (the end of each
    provisioning and installation of certificates) leaves the link
    ssl_certificate.pem alone instead of making it a link to itself and
    restarting the mail services, also when no certificate of the box's
    key is there at all;
  * a certificate without a Common Name, only Subject Alternative Names
    (B233): its primary name is its first DNS name, it is installed under
    that name, the box's name and the others get it from the scan of the
    certificates; one with neither is installed as "certificate-...";
  * the box's name covered only by wildcard certificates (B235): with a
    wildcard certificate of another key file in ssl/ that runs longer, the
    box's name keeps the wildcard certificate of its own key, and the
    post-install step does not point the link at the other one (which
    left Postfix and Dovecot with a certificate of another key); with no
    certificate of the box's key at all, the link stays;
  * a name of more than 64 characters (B237): the control panel's CSR
    carries it only as a Subject Alternative Name, a name of up to 64
    characters as before only as the Common Name; setup refuses it as the
    box's own name at the start (the check of setup/questions.sh, run by
    bash);
  * the DNS update (B236): when a zone changed it asks nsd-control, whose
    own lines stay out of the update's output (the nightly provisioning
    and the TLS key tool mail theirs);
  * a newer certificate for the box's name (B232): the post-install step
    replaces the link ssl_certificate.pem by a rename, never removing it,
    leaves no temporary entry and restarts Postfix and Dovecot;
  * the TLSA records of a staged next key (ssl/ssl_private_key_next.pem)
    and of the previous key (ssl/ssl_private_key_prev.pem),
    ssl_certificates.get_tls_key_states: a box without them gets one record
    at _25._tcp and at _443._tcp of its name, the same value and
    explanation as before, and the same TLSA lines in its zone file; a next
    key (RSA 3072, EC P-384), a next and a previous key, a previous key
    alone each add a record after the current one, at both names, on the
    External DNS page (build_recommended_dns) and in the zone file
    (write_nsd_zone); a staged key that is the current one, or the next one
    again, adds none; the state of each key (present, reason, kind, size,
    record) for a tool that switches keys;
  * refused staged files, each without a record, without an exception and
    with the reason in the status checks: a symbolic link, a file of
    another owner, one that group or others may write or read, a
    directory, a FIFO (no hang), more than 64 kB, no PEM, a certificate,
    an encrypted key, an Ed25519 key, and every file of an ssl/ that is a
    symbolic link or that group may write (no message when nothing is
    staged there); a refused next key does not hide a good previous one;
  * the status check of the TLSA records at _25._tcp (DNS answers with
    the whole RRset, compared as a set): without staged keys the messages
    as before, to the whitespace (correct, wrong, not set with DNSSEC,
    nothing without it, a failed and a timed-out lookup); with staged keys
    OK when DNS has all records, naming each staged one, a warning (not an
    error) when DNS has the current one and lacks only staged ones, with
    the advice for External DNS, and an error listing the expected and the
    found records for any other set; a failed lookup and a missing record
    as before.

  tests/fork/tlsa-keys.py

Exit code: 0 = all cases pass, 1 = a case failed (printed).
"""

import contextlib
import datetime
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
MGMT = os.path.abspath(os.path.join(HERE, "..", "..", "management"))
sys.path.insert(0, MGMT)

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402


class Anything(types.ModuleType):
	def __getattr__(self, name):
		if name.startswith("__"):
			raise AttributeError(name)
		return Anything(name)

	def __call__(self, *a, **k):
		return None


# --- stand-ins

rtyaml = types.ModuleType("rtyaml")
rtyaml.load = lambda text: json.loads(text)
rtyaml.dump = lambda obj: json.dumps(obj, indent=1) + "\n"
sys.modules["rtyaml"] = rtyaml
for name in ("dateutil", "dateutil.parser", "dateutil.relativedelta", "dateutil.tz", "exclusiveprocess",
		"psutil", "postfix_mta_sts_resolver", "postfix_mta_sts_resolver.resolver", "backup", "fail2ban_admin"):
	sys.modules[name] = Anything(name)


# dnspython: the exceptions the management code uses, and a resolver that
# answers from ANSWERS {(qname, rtype): records or exception}.
class DNSException(Exception): pass
class Timeout(DNSException): pass
class FormError(DNSException): pass
class NameTooLong(FormError): pass
class NXDOMAIN(DNSException): pass
class NoAnswer(DNSException): pass
class NoNameservers(DNSException): pass
class YXDOMAIN(DNSException): pass


ANSWERS = {}


class Resolver:
	def __init__(self, configure=True):
		self.nameservers = ["127.0.0.1"]
		self.timeout = self.lifetime = None

	def resolve(self, qname, rtype):
		a = ANSWERS.get((str(qname).rstrip("."), rtype), NXDOMAIN())
		if isinstance(a, BaseException):
			raise a
		return list(a)


DEFAULT = Resolver()
dns = types.ModuleType("dns")
dns.__path__ = []
dns.exception = types.ModuleType("dns.exception")
dns.exception.DNSException, dns.exception.Timeout, dns.exception.FormError = DNSException, Timeout, FormError
dns.name = types.ModuleType("dns.name")
dns.name.NameTooLong, dns.name.from_text = NameTooLong, lambda name: name
dns.resolver = types.ModuleType("dns.resolver")
for c in (NXDOMAIN, NoAnswer, NoNameservers, YXDOMAIN):
	setattr(dns.resolver, c.__name__, c)
dns.resolver.Resolver = Resolver
dns.resolver.get_default_resolver = lambda: DEFAULT
dns.resolver.resolve = DEFAULT.resolve
dns.reversename = types.ModuleType("dns.reversename")
dns.reversename.from_address = lambda a: a
sys.modules.update({"dns": dns, "dns.exception": dns.exception, "dns.name": dns.name,
	"dns.resolver": dns.resolver, "dns.reversename": dns.reversename})

# The box's domains: mail for example.com, the box is box.example.com (a
# name in the zone example.com, as on most boxes).
PRIMARY = "box.example.com"
mailconfig = types.ModuleType("mailconfig")
mailconfig.get_mail_domains = lambda env, users_only=False: {"example.com"} if users_only else {"example.com", PRIMARY}
mailconfig.get_mail_aliases = lambda env: []
sys.modules["mailconfig"] = mailconfig
web_update = types.ModuleType("web_update")
web_update.get_web_domains = lambda env, include_www_redirects=True, include_auto=True: {"example.com", PRIMARY}
web_update.get_domains_with_a_records = lambda env: set()
web_update.do_web_update = lambda env: "web updated\n"
sys.modules["web_update"] = web_update

import utils  # noqa: E402
utils.ROOT_DIR_OWNER = os.getuid()
import ssl_certificates  # noqa: E402
import dns_update  # noqa: E402
import status_checks as sm  # noqa: E402

# The SSHFP records would ask this machine's sshd.
dns_update.build_sshfp_records = lambda: iter(())

FAILED = []


def check(name, got, want):
	if got != want:
		FAILED.append(name)
		print(f"FAIL {name}\n  want: {want!r}\n  got:  {got!r}")
	else:
		print(f"ok   {name}")


def call(fn, *a, **k):
	# fn's result, or ("exception", repr) when it raised: a case fails then
	# instead of ending the test.
	try:
		return fn(*a, **k)
	except Exception as e:
		return ("exception", repr(e))


# --- keys and the box's storage

def rsa_key(bits):
	return rsa.generate_private_key(public_exponent=65537, key_size=bits)


def key_pem(key, password=None):
	enc = serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
	return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, enc)


def tlsa_of(key):
	spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
	return "3 1 1 " + hashlib.sha256(spki).hexdigest()


def self_signed(key, name):
	subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
	now = datetime.datetime.now(datetime.timezone.utc)
	cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
		.public_key(key.public_key()).serial_number(x509.random_serial_number())
		.not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=90))
		.add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
		.sign(key, hashes.SHA256()))
	return cert.public_bytes(serialization.Encoding.PEM)


CURRENT = rsa_key(2048)  # the key of a box set up before the 3072-bit change

TMP = tempfile.mkdtemp(prefix="tlsa-keys-")
ROOT = os.path.join(TMP, "user-data")
SSL = os.path.join(ROOT, "ssl")
OUTSIDE = os.path.join(TMP, "outside")
ENV = {"STORAGE_ROOT": ROOT, "PRIMARY_HOSTNAME": PRIMARY, "PUBLIC_IP": "192.0.2.1"}
NEXT = os.path.join(SSL, "ssl_private_key_next.pem")
PREV = os.path.join(SSL, "ssl_private_key_prev.pem")


def write(path, data, mode=0o600):
	os.makedirs(os.path.dirname(path), exist_ok=True)
	with open(path, "wb") as f:
		f.write(data if isinstance(data, bytes) else data.encode())
	os.chmod(path, mode)


def fresh():
	# A box as setup leaves it: ssl/ of root's (0755), the key 0600, a
	# self-signed certificate and the link ssl_certificate.pem to it.
	shutil.rmtree(TMP)
	os.makedirs(SSL)
	os.makedirs(OUTSIDE)
	os.chmod(SSL, 0o755)
	write(os.path.join(SSL, "ssl_private_key.pem"), key_pem(CURRENT))
	cert = os.path.join(SSL, PRIMARY + "-selfsigned-20261215.pem")
	write(cert, self_signed(CURRENT, PRIMARY), 0o644)
	os.symlink(cert, os.path.join(SSL, "ssl_certificate.pem"))
	write(os.path.join(ROOT, "mail", "dkim", "mail.txt"),
		'mail._domainkey\tIN\tTXT\t( "v=DKIM1; h=sha256; k=rsa; s=email; " "p=MIIBIjANBgkq" )  ; ----- DKIM key mail\n', 0o644)


# The TLSA records of the box as before: one at each name, for the key of
# the certificate, with these explanations (the External DNS page).
EXPL25 = "Recommended when DNSSEC is enabled. Advertises to mail servers connecting to the box that mandatory encryption should be used."
EXPL443 = "Optional. When DNSSEC is enabled, provides out-of-band HTTPS certificate validation for a few web clients that support it."
Q25, Q443 = "_25._tcp." + PRIMARY, "_443._tcp." + PRIMARY
STANDARD = {Q25: [(tlsa_of(CURRENT), EXPL25)], Q443: [(tlsa_of(CURRENT), EXPL443)]}


def recommended_tlsa():
	# The TLSA records of the External DNS page (build_recommended_dns, from
	# the records of the zones): {qname: [(value, explanation), ...]}.
	out = {}
	for _domain, records in dns_update.build_recommended_dns(ENV):
		for r in records:
			if r["rtype"] == "TLSA":
				out.setdefault(r["qname"], []).append((r["value"], r["explanation"]))
	return out


def primary_certificate():
	c = ssl_certificates.get_ssl_certificates(ENV).get(PRIMARY)
	return c and (c["private-key"], os.path.basename(c["certificate"]))


# --- the scan of ssl/ with an encrypted key in it (B230)

def case_encrypted_key_in_ssl():
	want = (os.path.join(SSL, "ssl_private_key.pem"), PRIMARY + "-selfsigned-20261215.pem")
	for name in ("other-key.pem", "ssl_private_key_next.pem"):
		fresh()
		write(os.path.join(SSL, name), key_pem(rsa_key(2048), b"secret"))
		check(f"get_ssl_certificates (B230): an encrypted key in ssl/ ({name}): skipped, no exception, the box's certificate found",
			call(primary_certificate), want)
		check(f"get_ssl_certificates (B230): an encrypted key in ssl/ ({name}): the zones are built, the TLSA records as before",
			call(recommended_tlsa), STANDARD)
	fresh()
	trad = rsa_key(2048).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
		serialization.BestAvailableEncryption(b"secret"))
	write(os.path.join(SSL, "other-key.pem"), trad)
	check("get_ssl_certificates: an encrypted key in the old format (Proc-Type) in ssl/: skipped as before",
		call(primary_certificate), want)
	fresh()
	check("get_ssl_certificates: a box as setup leaves it: its certificate with its key", call(primary_certificate), want)


# --- a second file with the box's key in ssl/ (B231)

class ListdirOs:
	# os for ssl_certificates.py with listdir in a given order (the order of
	# a directory differs between file systems).
	path = os.path

	def __init__(self, reverse):
		self.reverse = reverse

	def __getattr__(self, name):
		return getattr(os, name)

	def listdir(self, p):
		return sorted(os.listdir(p), reverse=self.reverse)


RESTARTS = []


def post_install():
	# post_install_func's messages, where the link points afterwards and the
	# services it restarted.
	del RESTARTS[:]
	ssl_certificates.shell = lambda method, cmd, **kw: RESTARTS.append(cmd[-2:])
	try:
		msgs = ssl_certificates.post_install_func(ENV, update_dns=False)
	finally:
		ssl_certificates.shell = utils.shell
	return msgs, os.readlink(os.path.join(SSL, "ssl_certificate.pem")), list(RESTARTS)


def case_key_copy():
	cert = os.path.join(SSL, PRIMARY + "-selfsigned-20261215.pem")
	want_cert = (os.path.join(SSL, "ssl_private_key.pem"), PRIMARY + "-selfsigned-20261215.pem")
	saved = ssl_certificates.os
	try:
		for name in ("ssl_private_key.pem.orig", "aaa-copy.pem", "ssl_private_key_next.pem"):
			for reverse in (False, True):
				order = "after" if (name > "ssl_private_key.pem") != reverse else "before"
				fresh()
				write(os.path.join(SSL, name), key_pem(CURRENT))
				ssl_certificates.os = ListdirOs(reverse)
				check(f"a copy of the box's key ({name}, listed {order} it) (B231): the box's name has its certificate with ssl_private_key.pem",
					call(primary_certificate), want_cert)
				check(f"a copy of the box's key ({name}, listed {order} it) (B231): the post-install step leaves the link alone, no restart",
					call(post_install), (["web updated\n"], cert, []))
		# No certificate of the box's key at all: the link's certificate is of
		# another key.
		fresh()
		other = rsa_key(2048)
		os.unlink(os.path.join(SSL, "ssl_certificate.pem"))
		write(os.path.join(SSL, "other.pem"), self_signed(other, PRIMARY), 0o644)
		os.unlink(cert)
		os.symlink(os.path.join(SSL, "other.pem"), os.path.join(SSL, "ssl_certificate.pem"))
		for reverse in (False, True):
			ssl_certificates.os = ListdirOs(reverse)
			check(f"no certificate of the box's key (B231, order {reverse}): the link not made a link to itself, no restart, the reason",
				call(post_install), ([f"there is no valid certificate for {PRIMARY}", "web updated\n"], os.path.join(SSL, "other.pem"), []))
	finally:
		ssl_certificates.os = saved


# --- the link to the box's certificate is replaced in one step (B232)

class UnlinkSpyOs(ListdirOs):
	# os for ssl_certificates.py that records what is removed.
	def __init__(self):
		super().__init__(False)
		self.unlinked = []

	def unlink(self, p, *a, **k):
		self.unlinked.append(p)
		return os.unlink(p, *a, **k)


def case_link_replaced():
	fresh()
	newer = os.path.join(SSL, PRIMARY + "-20270315-0a1b2c3d.pem")
	now = datetime.datetime.now(datetime.timezone.utc)
	subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, PRIMARY)])
	cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
		.public_key(CURRENT.public_key()).serial_number(x509.random_serial_number())
		.not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=200))
		.sign(CURRENT, hashes.SHA256()))
	write(newer, cert.public_bytes(serialization.Encoding.PEM), 0o644)
	saved, spy = ssl_certificates.os, UnlinkSpyOs()
	ssl_certificates.os = spy
	try:
		got = call(post_install)
	finally:
		ssl_certificates.os = saved
	check("a newer certificate for the box's name (B232): the link replaced, Postfix and Dovecot restarted",
		got, (["updating primary certificate", "mail services restarted", "web updated\n"], newer, [["postfix", "restart"], ["dovecot", "restart"]]))
	check("a newer certificate for the box's name (B232): the link never removed (a rename over it), no temporary entry left",
		(os.path.join(SSL, "ssl_certificate.pem") in spy.unlinked, sorted(n for n in os.listdir(SSL) if n.startswith("."))), (False, []))


# --- a certificate without a Common Name (B233)

CA_KEY = rsa_key(2048)
CA_NAME = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test CA")])


def ca_issued(public_key, names=(), ips=(), days=90):
	# A certificate of a CA with an empty subject and only Subject
	# Alternative Names, as some ACME CAs issue them.
	import ipaddress
	now = datetime.datetime.now(datetime.timezone.utc)
	general = [x509.DNSName(n) for n in names] + [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
	cert = (x509.CertificateBuilder().subject_name(x509.Name([])).issuer_name(CA_NAME)
		.public_key(public_key).serial_number(x509.random_serial_number())
		.not_valid_before(now - datetime.timedelta(hours=1)).not_valid_after(now + datetime.timedelta(days=days))
		.add_extension(x509.SubjectAlternativeName(general), critical=True)
		.sign(CA_KEY, hashes.SHA256()))
	return cert


def case_no_common_name():
	fresh()
	cert = ca_issued(CURRENT.public_key(), [PRIMARY, "example.com", "www.example.com"])
	check("a certificate without CN (B233): its names, its first DNS name as the primary one",
		call(lambda: tuple(sorted(x) if isinstance(x, set) else x for x in ssl_certificates.get_certificate_domains(cert))),
		(["box.example.com", "example.com", "www.example.com"], PRIMARY))
	incoming = os.path.join(OUTSIDE, "cert_and_chain.pem")
	write(incoming, cert.public_bytes(serialization.Encoding.PEM), 0o644)
	want_name = PRIMARY + "-" + cert.not_valid_after_utc.strftime("%Y%m%d") + "-" + cert.fingerprint(hashes.SHA256()).hex()[:8] + ".pem"
	got = call(ssl_certificates.install_cert_copy_file, incoming, ENV)
	check("a certificate without CN (B233): installed in ssl/ under its first DNS name, not thrown away",
		(got, os.path.exists(os.path.join(SSL, want_name)), os.path.exists(incoming)), (None, True, False))
	certs = call(ssl_certificates.get_ssl_certificates, ENV)
	check("a certificate without CN (B233): the box's name and the others use it, its primary domain is its first DNS name",
		call(lambda: [(d, os.path.basename(certs[d]["certificate"]), certs[d]["primary-domain"]) for d in (PRIMARY, "example.com")]),
		[(PRIMARY, want_name, PRIMARY), ("example.com", want_name, PRIMARY)])
	# openssl verify (the chain of the test CA) answers OK here.
	ssl_certificates.shell = lambda method, cmd, **kw: (0, cmd[-1] + ": OK\n")
	try:
		copy = os.path.join(OUTSIDE, "copy.pem")
		write(copy, cert.public_bytes(serialization.Encoding.PEM), 0o644)
		got = call(ssl_certificates.check_certificate, "example.com", copy, os.path.join(SSL, "ssl_private_key.pem"))
	finally:
		ssl_certificates.shell = utils.shell
	check("a certificate without CN (B233): check_certificate finds the name in it and the key: OK",
		isinstance(got, tuple) and got[0], "OK")
	# A first name of 241 characters: the file name stays within 255 bytes,
	# with room for a temporary name, and the certificate is installed.
	long_name = ".".join(["x" * 60] * 3) + "." + "y" * 46 + ".example.com"
	cert = ca_issued(CURRENT.public_key(), [long_name])
	write(incoming, cert.public_bytes(serialization.Encoding.PEM), 0o644)
	got = call(ssl_certificates.install_cert_copy_file, incoming, ENV)
	names = [n for n in os.listdir(SSL) if n.startswith("x" * 60)]
	check(f"a certificate without CN, a first name of {len(long_name)} characters (B233): installed, its file name cut to 222 bytes",
		(got, [len(n) for n in names], all(n.endswith(cert.fingerprint(hashes.SHA256()).hex()[:8] + ".pem") for n in names)), (None, [222], True))
	ip_only = ca_issued(CURRENT.public_key(), ips=["192.0.2.1"])
	got = call(ssl_certificates.certificate_file_name, ip_only) if hasattr(ssl_certificates, "certificate_file_name") else ("exception", "no certificate_file_name")
	check("a certificate with neither CN nor DNS name (B233): named certificate-<date>-<fingerprint>.pem",
		isinstance(got, str) and got.startswith("certificate-"), True)


# --- nsd-control's lines stay out of the DNS update's output (B236)

class NoMkdirOs:
	# os for dns_update.py without /etc/nsd/zones to make.
	path = os.path

	def __getattr__(self, name):
		return getattr(os, name)

	@staticmethod
	def makedirs(*a, **k):
		return None


def case_nsd_quiet():
	names = ("build_zones", "write_nsd_conf", "write_opendkim_tables", "shell", "os", "get_custom_dns_config")
	saved = {n: getattr(dns_update, n) for n in names}
	calls = []

	def fake_shell(method, cmd, **kw):
		calls.append((method, os.path.basename(cmd[0]), cmd[1] if len(cmd) > 1 else ""))
		if cmd[0].endswith("nsd-control"):
			if method == "check_call":
				print("reconfig start, read /etc/nsd/nsd.conf")  # what the child writes to our output
				print("ok")
				return 0
			return "ok\n"
		return (0, "") if kw.get("trap") else 0
	dns_update.build_zones = lambda env: iter(())
	dns_update.write_nsd_conf = lambda zonefiles, records, env: True  # nsd.conf changed: nsd is told
	dns_update.write_opendkim_tables = lambda domains, env: False
	dns_update.get_custom_dns_config = lambda env: iter(())
	dns_update.shell = fake_shell
	dns_update.os = NoMkdirOs()
	buf = io.StringIO()
	try:
		with contextlib.redirect_stdout(buf):
			result = call(dns_update.do_dns_update, ENV)
	finally:
		for n, v in saved.items():
			setattr(dns_update, n, v)
	check("DNS update (B236): nsd-control told, its lines not in the output, the result as before",
		(result, buf.getvalue(), [c[1:] for c in calls if c[1] == "nsd-control"]),
		("updated DNS: DNS configuration\n", "", [("nsd-control", "reconfig"), ("nsd-control", "reload")]))


# --- a DNS update that was killed or failed in between is done again (B252)

def case_nsd_unfinished():
	zones, nsd_conf = os.path.join(TMP, "zones"), os.path.join(TMP, "nsd-zones.conf")
	with open(dns_update.__file__, encoding="utf-8") as f:
		source = f.read()
	m = types.ModuleType("dns_update_paths")
	m.__file__ = dns_update.__file__
	exec(compile(source.replace("/etc/nsd/zones", zones).replace("/etc/nsd/nsd.conf.d/zones.conf", nsd_conf), m.__file__, "exec"), m.__dict__)
	served_fn, records, stop_at, broken = os.path.join(TMP, "nsd-serves"), {}, [None], set()
	names = ("a.example", "example.com", "z.example")

	def text(fn):
		with open(fn, encoding="utf-8") as f:
			return f.read()

	def stop(at):
		if at == stop_at[0]:
			os._exit(9)

	def sign(domain, zonefile, env):
		if domain == "example.com":
			stop("sign")
		if domain in broken:
			raise ValueError(f"ldns-signzone refuses {domain}")
		with open(os.path.join(zones, zonefile + ".signed"), "w", encoding="utf-8") as f:
			f.write(text(os.path.join(zones, zonefile)) + "@ IN RRSIG SOA 13 2 86400 20990101000000 20260101000000\n")
		if domain == "example.com":
			stop("signed")

	def shell(method, cmd, **kw):
		loads = cmd[1:] in (["reload"], ["nsd", "restart"])
		if loads:
			stop("reload")
		if "nsd" in broken and (loads or cmd[1:] == ["reconfig"]):
			raise OSError("nsd does not run")
		if loads:
			with open(served_fn, "w", encoding="utf-8") as f:
				f.write("".join(text(os.path.join(zones, n + ".txt.signed")) for n in names))
		return (0, "") if kw.get("trap") else 0
	real_conf = m.write_nsd_conf

	def write_nsd_conf(*a):
		stop("conf")
		return real_conf(*a)
	m.build_zones = lambda env: iter([(n, n + ".txt", [[None, "A", records[n], ""]]) for n in names])
	m.sign_zone, m.shell, m.write_nsd_conf = sign, shell, write_nsd_conf
	m.hash_dnssec_keys = lambda domain, env: "0"
	m.write_opendkim_tables = lambda domains, env: False
	m.get_custom_dns_config = lambda env: iter(())

	def update():
		try:
			return m.do_dns_update(ENV)
		except Exception as e:
			return repr(e)

	def update_killed(at):
		pid = os.fork()
		if pid == 0:
			stop_at[0] = at
			with contextlib.suppress(BaseException):
				m.do_dns_update(ENV)
			os._exit(0)
		return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])

	def is_served(*addresses):
		return [a in text(served_fn) for a in addresses]
	records.update({n: f"192.0.2.{i}" for i, n in enumerate(names, 1)})
	update()
	left = [n for n in os.listdir(zones) if not n.startswith(names)]
	check("DNS update: the zones are served, nothing left beside the zone files", (is_served("192.0.2.1", "192.0.2.2", "192.0.2.3"), left), ([True] * 3, []))
	check("DNS update again: nothing to do", update(), "")
	for i, at in enumerate(("sign", "signed", "conf", "reload")):
		records["example.com"] = f"192.0.2.{10 + i}"
		killed = update_killed(at)
		before = is_served(records["example.com"])
		check(f"DNS update (B252) killed at \"{at}\": the next one does all zones again, nsd serves the new record, and then there is nothing to do",
			(killed, before, update(), is_served(records["example.com"]), update()), (9, [False], "updated DNS: " + ",".join(names) + "\n", [True], ""))
	# What fails every time is said once and stops no later update.
	records.update({"a.example": "192.0.2.21", "example.com": "192.0.2.22", "z.example": "192.0.2.23"})
	broken.add("example.com")
	check("DNS update, one zone cannot be signed: the error is raised, nsd serves the others",
		("ldns-signzone refuses example.com" in update(), is_served("192.0.2.21", "192.0.2.22", "192.0.2.23")), (True, [True, False, True]))
	records["z.example"] = "192.0.2.33"
	check("... and later updates work: nothing to do is no error, a changed zone is served",
		(update(), is_served("192.0.2.33"), update()), ("updated DNS: z.example\n", [True], ""))
	broken.clear()
	broken.add("nsd")
	records["a.example"] = "192.0.2.41"
	check("DNS update, nsd does not start: the error is raised once",
		("nsd does not run" in update(), update()), (True, ""))


# --- the box's name covered only by wildcard certificates (B235)

def case_wildcard_only():
	LINK = os.path.join(SSL, "ssl_certificate.pem")

	def setup(with_own):
		fresh()
		own_cert = os.path.join(SSL, PRIMARY + "-selfsigned-20261215.pem")
		os.unlink(LINK)
		os.unlink(own_cert)
		own = os.path.join(SSL, "%2A.example.com-20270101-11111111.pem")
		if with_own:
			write(own, ca_issued(CURRENT.public_key(), ["*.example.com"], days=90).public_bytes(serialization.Encoding.PEM), 0o644)
		# Another key file in ssl/ with a wildcard certificate for the same
		# zone that runs longer (bought for a year, for the other names).
		other_key = rsa_key(2048)
		write(os.path.join(SSL, "wildcard-key.pem"), key_pem(other_key))
		other = os.path.join(SSL, "%2A.example.com-20271201-22222222.pem")
		write(other, ca_issued(other_key.public_key(), ["*.example.com"], days=350).public_bytes(serialization.Encoding.PEM), 0o644)
		os.symlink(own if with_own else other, LINK)
		return own, other

	own, other = setup(True)
	got = call(lambda: ssl_certificates.get_domain_ssl_files(PRIMARY, ssl_certificates.get_ssl_certificates(ENV), ENV, use_main_cert=False, allow_missing_cert=True)["private-key"])
	check("wildcard certificates only (B235): the box's name gets the one of its own key, not the longer one of another key",
		got, os.path.join(SSL, "ssl_private_key.pem"))
	check("wildcard certificates only (B235): the post-install step leaves the link on the certificate of the box's key, no restart",
		call(post_install), (["web updated\n"], own, []))
	own, other = setup(False)
	check("wildcard certificate of another key only (B235): no certificate for the box's name, the link left alone, no restart",
		call(post_install), ([f"there is no valid certificate for {PRIMARY}", "web updated\n"], other, []))


# --- a host name of more than 64 characters (B237)

def setup_takes_hostname(hostname):
	# The check of setup/questions.sh, run by bash: (exit code, what it says).
	import subprocess
	text = open(os.path.join(MGMT, "..", "setup", "questions.sh"), encoding="utf-8").read()
	start = text.index("if [ ${#PRIMARY_HOSTNAME} -gt 64 ]; then")
	p = subprocess.run(["bash", "-c", "set -euo pipefail\n" + text[start:text.index("\nfi\n", start) + 4]],
		env={"PATH": os.environ["PATH"], "PRIMARY_HOSTNAME": hostname}, capture_output=True, text=True)
	return p.returncode, "at most 64" in p.stdout


def subject_and_sans(obj):
	cn = [a.value for a in obj.subject.get_attributes_for_oid(NameOID.COMMON_NAME)]
	try:
		sans = obj.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
	except x509.ExtensionNotFound:
		sans = []
	return cn, sans


def case_long_hostname():
	if shutil.which("openssl") is None:
		print("skip the cases of B237: no openssl here")
		return
	short = "a" * 50 + ".example.com"  # 62 characters
	long83 = "a" * 40 + "." + "b" * 30 + ".example.com"
	keyfile = os.path.join(OUTSIDE, "panel-key.pem")
	write(keyfile, key_pem(CURRENT))
	for name, want in ((short, ([short], [])), (long83, ([], [long83]))):
		got = call(lambda: subject_and_sans(x509.load_pem_x509_csr(ssl_certificates.create_csr(name, keyfile, "DE", ENV).encode())))
		check(f"the control panel's CSR, a name of {len(name)} characters (B237): " + ("the Common Name as before" if not want[1] else "the name as a SAN, no Common Name"),
			got, want)
	for name, want in (("a" * 52 + ".example.com", (0, False)), ("a" * 53 + ".example.com", (1, True))):
		check(f"setup with a box name of {len(name)} characters (B237): " + ("stops at the start and says why" if want[0] else "goes on"),
			call(setup_takes_hostname, name), want)


case_encrypted_key_in_ssl()
case_key_copy()
case_link_replaced()
case_no_common_name()
case_nsd_quiet()
case_nsd_unfinished()
case_wildcard_only()
case_long_hostname()


# --- staged keys: their states, the zones' records, the External DNS page

NEXT_RSA = rsa_key(3072)  # what a new box gets now
NEXT_EC = ec.generate_private_key(ec.SECP384R1())
PREV_KEY = rsa_key(2048)


def expl(which, port):
	# The explanation of a staged key's record (the code's own text; None
	# before the staged keys existed).
	e = getattr(dns_update, "TLSA_EXPLANATIONS", {}).get(which)
	return e[0 if port == 25 else 1] if e else None


def records_want(*keys):
	# The TLSA records of the External DNS page for (which, key) in this order.
	return {Q25: [(tlsa_of(k), EXPL25 if w == "current" else expl(w, 25)) for w, k in keys],
		Q443: [(tlsa_of(k), EXPL443 if w == "current" else expl(w, 443)) for w, k in keys]}


def zone_tlsa_lines():
	# The TLSA lines of the zone file of example.com as write_nsd_zone writes it.
	saved = dns_update.hash_dnssec_keys
	dns_update.hash_dnssec_keys = lambda domain, env: "0"  # no DNSSEC keys in this test
	try:
		records = {d: r for d, _f, r in dns_update.build_zones(ENV)}["example.com"]
		fn = os.path.join(TMP, "example.com.txt")
		dns_update.write_nsd_zone("example.com", fn, records, ENV, True)
		with open(fn, encoding="utf-8") as f:
			return [line for line in f.read().split("\n") if "\tTLSA\t" in line]
	finally:
		dns_update.hash_dnssec_keys = saved


def zone_want(*keys):
	return [f"_25._tcp.box\tIN\tTLSA\t{tlsa_of(k)}" for k in keys] + [f"_443._tcp.box\tIN\tTLSA\t{tlsa_of(k)}" for k in keys]


def states(keyfile=False):
	# (which, present, has a reason, kind, size, curve, record, same as,
	# published); the entry of the key file itself (the certificate's key in
	# every normal state) only with keyfile.
	return [(s["which"], s["present"], s["error"] is not None, s["key_type"], s["key_size"], s["curve"], s["tlsa"], s["same_as"], s["publish"])
		for s in ssl_certificates.get_tls_key_states(ENV) if keyfile or s["which"] != "keyfile"]


def staged_state(which):
	return [s for s in ssl_certificates.get_tls_key_states(ENV) if s["which"] == which][0]


CERT = os.path.join(SSL, "ssl_certificate.pem")
CUR_STATE = ("current", True, False, "RSA", 2048, None, tlsa_of(CURRENT), None, True)
NO_NEXT = ("next", False, False, None, None, None, None, None, False)
NO_PREV = ("prev", False, False, None, None, None, None, None, False)


def case_staged_keys():
	fresh()
	check("standard box: the states (current from the certificate, no next, no previous key)", call(states), [CUR_STATE, NO_NEXT, NO_PREV])
	check("standard box: one TLSA record at each name, the value and explanation as before", call(recommended_tlsa), STANDARD)
	check("standard box: the TLSA lines of the zone file as before", call(zone_tlsa_lines), zone_want(CURRENT))
	s = call(ssl_certificates.get_tls_key_states, ENV) if hasattr(ssl_certificates, "get_tls_key_states") else None
	check("standard box: the current key is read from the certificate", s and s[0]["file"], CERT)

	fresh()
	write(NEXT, key_pem(NEXT_RSA))
	check("next key RSA 3072: its state", call(states),
		[CUR_STATE, ("next", True, False, "RSA", 3072, None, tlsa_of(NEXT_RSA), None, True), NO_PREV])
	check("next key RSA 3072: a record after the current one at both names (External DNS page)", call(recommended_tlsa),
		records_want(("current", CURRENT), ("next", NEXT_RSA)))
	check("next key RSA 3072: both records in the zone file, the current one first", call(zone_tlsa_lines), zone_want(CURRENT, NEXT_RSA))
	got = call(recommended_tlsa)
	check("next key: its explanations in the same class as the current one's (Recommended / Optional)",
		isinstance(got, dict) and [e.split(".")[0] for _, e in got.get(Q25, []) + got.get(Q443, [])],
		["Recommended when DNSSEC is enabled", "Recommended when DNSSEC is enabled", "Optional", "Optional"])

	fresh()
	write(NEXT, key_pem(NEXT_EC))
	check("next key EC P-384: its state", call(states),
		[CUR_STATE, ("next", True, False, "EC", 384, "secp384r1", tlsa_of(NEXT_EC), None, True), NO_PREV])
	check("next key EC P-384: its records", call(recommended_tlsa), records_want(("current", CURRENT), ("next", NEXT_EC)))

	fresh()
	write(NEXT, key_pem(NEXT_RSA))
	write(PREV, key_pem(PREV_KEY))
	check("next and previous key: their states", call(states),
		[CUR_STATE, ("next", True, False, "RSA", 3072, None, tlsa_of(NEXT_RSA), None, True),
			("prev", True, False, "RSA", 2048, None, tlsa_of(PREV_KEY), None, True)])
	check("next and previous key: three records at each name, current, next, previous", call(recommended_tlsa),
		records_want(("current", CURRENT), ("next", NEXT_RSA), ("prev", PREV_KEY)))
	check("next and previous key: the zone file", call(zone_tlsa_lines), zone_want(CURRENT, NEXT_RSA, PREV_KEY))

	fresh()
	write(PREV, key_pem(PREV_KEY))
	check("previous key alone (after a switch): its record after the current one", call(recommended_tlsa),
		records_want(("current", CURRENT), ("prev", PREV_KEY)))

	fresh()
	write(NEXT, key_pem(CURRENT))
	check("next key = the current key: no record of its own, marked as the same", call(states),
		[CUR_STATE, ("next", True, False, "RSA", 2048, None, tlsa_of(CURRENT), "current", False), NO_PREV])
	check("next key = the current key: no duplicate record", call(recommended_tlsa), STANDARD)
	check("next key = the current key: no duplicate line in the zone file", call(zone_tlsa_lines), zone_want(CURRENT))

	fresh()
	write(NEXT, key_pem(NEXT_RSA))
	write(PREV, key_pem(NEXT_RSA))
	check("previous key = the next key: one record for both", call(recommended_tlsa),
		records_want(("current", CURRENT), ("next", NEXT_RSA)))
	got = call(states)
	check("previous key = the next key: marked as the same as next", isinstance(got, list) and got[2][7:], ("next", False))

	# The key file itself: the certificate's key, no record of its own.
	fresh()
	check("the key file is the certificate's key: no record of its own", call(states, True)[1],
		("keyfile", True, False, "RSA", 2048, None, tlsa_of(CURRENT), "current", False))
	# A switch that stopped after the key file moved and before the link
	# did: the key file's record is published after the certificate's, so
	# that a DNS update in that state withdraws neither.
	fresh()
	moved = rsa_key(2048)
	write(os.path.join(SSL, "ssl_private_key.pem"), key_pem(moved))
	write(PREV, key_pem(CURRENT))
	check("the key file is not the certificate's key (a switch stopped): its record after the certificate's, at both names",
		call(recommended_tlsa), records_want(("current", CURRENT), ("keyfile", moved)))
	check("the key file is not the certificate's key: the previous key (the certificate's) no record of its own",
		call(lambda: [s["same_as"] for s in states() if s[0] == "prev"] if False else staged_state("prev")["same_as"]), "current")
	# A key file that the strict reader refuses (group-readable): nothing
	# of it, and no message; the records as before.
	fresh()
	os.chmod(os.path.join(SSL, "ssl_private_key.pem"), 0o640)
	check("a group-readable key file: the records as before", call(recommended_tlsa), STANDARD)


# --- refused staged files: no record, no exception, the reason

def link_to_outside():
	write(os.path.join(OUTSIDE, "key.pem"), key_pem(NEXT_RSA))
	os.symlink(os.path.join(OUTSIDE, "key.pem"), NEXT)


REFUSED = [
	("a symbolic link to a key elsewhere", link_to_outside, "it is a symbolic link"),
	("group-writable (0620)", lambda: write(NEXT, key_pem(NEXT_RSA), 0o620), "group or other accounts may write it (mode 0620;"),
	("writable by others (0602)", lambda: write(NEXT, key_pem(NEXT_RSA), 0o602), "group or other accounts may write it (mode 0602;"),
	("group-readable (0640)", lambda: write(NEXT, key_pem(NEXT_RSA), 0o640), "group or other accounts may read it (mode 0640;"),
	("world-readable (0644)", lambda: write(NEXT, key_pem(NEXT_RSA), 0o644), "group or other accounts may read it (mode 0644;"),
	("a directory", lambda: os.mkdir(NEXT, 0o700), "it is not a regular file"),
	("a FIFO", lambda: os.mkfifo(NEXT, 0o600), "it is not a regular file"),
	("larger than 64 kB", lambda: write(NEXT, key_pem(NEXT_RSA) + b"#" * 70000), "it is larger than 65536 bytes"),
	("no PEM", lambda: write(NEXT, b"this is not a key\n"), "it holds no private key in PEM form that can be read"),
	("a certificate, not a key", lambda: write(NEXT, self_signed(NEXT_RSA, PRIMARY)), "it holds no private key in PEM form that can be read"),
	("an encrypted key", lambda: write(NEXT, key_pem(NEXT_RSA, b"secret")), "it is encrypted"),
	("an Ed25519 key", lambda: write(NEXT, key_pem(ed25519.Ed25519PrivateKey.generate())), "it is a key of the kind Ed25519"),
]


def with_timeout(fn):
	# A FIFO must not block the reader: give up after 10 s.
	result = {}
	t = threading.Thread(target=lambda: result.setdefault("r", call(fn)), daemon=True)
	t.start()
	t.join(10)
	return result.get("r", ("exception", "timed out"))


def refused_next(name, reason, path=NEXT):
	# The checks of a staged next key that is not used, with DNS answering
	# with the record of the current key.
	got = with_timeout(lambda: staged_state("next"))
	check(f"refused next key, {name}: present, no record, the reason",
		isinstance(got, dict) and (got["present"], got["tlsa"], got["publish"], reason in (got["error"] or "")), (True, None, False, True))
	check(f"refused next key, {name}: the records as before, no exception", call(recommended_tlsa), STANDARD)
	got = call(tlsa_messages, [tlsa_of(CURRENT)])
	check(f"refused next key, {name}: the status checks: the record correct as before, the file named with the reason",
		isinstance(got, list) and len(got) == 2 and (got[0], got[1][0], got[1][1].startswith(f"{path} is not used, so the box publishes no DANE TLSA record for it: "),
			reason in got[1][1]),
		(("print_ok", f"The DANE TLSA record for incoming mail is correct ({Q25})."), "print_warning", True, True))


def case_refused():
	for name, make, reason in REFUSED:
		fresh()
		make()
		refused_next(name, reason)

	# A file of another owner: as an ordinary user the test can make no file
	# of another uid, so "root" is another uid here and ssl/ is opened as
	# root's own by the test's stand-in for open_root_dir.
	fresh()
	write(NEXT, key_pem(NEXT_RSA))
	me, real_open_root_dir = os.getuid(), utils.open_root_dir

	def open_ssl_as_root(path, dir_fd=None):
		utils.ROOT_DIR_OWNER = me
		try:
			return real_open_root_dir(path, dir_fd=dir_fd)
		finally:
			utils.ROOT_DIR_OWNER = me + 1
	utils.open_root_dir, utils.ROOT_DIR_OWNER = open_ssl_as_root, me + 1
	try:
		refused_next("another owner", f"it belongs to the user ID {me}, not to root")
	finally:
		utils.open_root_dir, utils.ROOT_DIR_OWNER = real_open_root_dir, me

	# ssl/ itself cannot be trusted: none of its staged files is used.
	fresh()
	write(NEXT, key_pem(NEXT_RSA))
	os.chmod(SSL, 0o775)
	refused_next("ssl/ group-writable", f"{SSL} is not a directory of root's own")
	fresh()
	write(NEXT, key_pem(NEXT_RSA))
	os.rename(SSL, SSL + ".real")
	os.symlink(SSL + ".real", SSL)
	refused_next("ssl/ a symbolic link", f"{SSL} is a symbolic link")
	fresh()
	os.chmod(SSL, 0o775)
	check("ssl/ group-writable, nothing staged: no state with a reason, the messages as before",
		(call(states), call(tlsa_messages, [tlsa_of(CURRENT)])),
		([CUR_STATE, NO_NEXT, NO_PREV], [("print_ok", f"The DANE TLSA record for incoming mail is correct ({Q25}).")]))

	fresh()
	write(NEXT, b"this is not a key\n")
	write(PREV, key_pem(PREV_KEY))
	check("a refused next key, a good previous key: the previous key's record", call(recommended_tlsa),
		records_want(("current", CURRENT), ("prev", PREV_KEY)))


# --- the status check of the TLSA records

class Output:
	# Records the calls of the checks (print_ok, print_warning, ...), the text as given.
	def __init__(self):
		self.calls = []

	def __getattr__(self, attr):
		if not attr.startswith("print_") and attr != "add_heading":
			raise AttributeError(attr)
		return lambda *a, **k: self.calls.append((attr, a[0] if a else ""))


sm.check_dnssec = lambda *a, **k: None  # the DS records are tests/fork/status-dns.py's


def tlsa_messages(answer, dnssec=True, raw=False):
	# The TLSA messages of the checks of the box's name, with DNS answering
	# `answer` at _25._tcp (records, an exception, None: no record); with a
	# DS record of the zone when dnssec.
	ANSWERS.clear()
	if dnssec:
		ANSWERS[("example.com", "DS")] = ["12345 13 2 ABCDEF"]
	if answer is not None:
		ANSWERS[(Q25, "TLSA")] = answer
	out = Output()
	sm.check_primary_hostname_dns(PRIMARY, ENV, out, ["example.com"], {"example.com": "example.com.txt"})
	msgs = [(a, t) for a, t in out.calls if "TLSA" in t]
	return msgs if raw else [(a, " ".join(t.split())) for a, t in msgs]


def case_status():
	cur = tlsa_of(CURRENT)

	# A switch that stopped between the key file and the link: DNS has both
	# records, the check names the key file's.
	fresh()
	moved = rsa_key(2048)
	write(os.path.join(SSL, "ssl_private_key.pem"), key_pem(moved))
	write(PREV, key_pem(CURRENT))
	check("status, the key file is not the certificate's key, DNS has both: OK, naming the key file's record",
		call(tlsa_messages, [cur, tlsa_of(moved)]),
		[("print_ok", f"The DANE TLSA records for incoming mail are correct ({Q25}): the record of the current TLS key and the record of the box's key file, which its certificate is not of yet ({os.path.join(SSL, 'ssl_private_key.pem')}, RSA 2048 bits), '{tlsa_of(moved)}'.")])
	fresh()
	os.chmod(os.path.join(SSL, "ssl_private_key.pem"), 0o640)
	check("status, a group-readable key file: the messages as before", call(tlsa_messages, [cur], True, True),
		[("print_ok", f"The DANE TLSA record for incoming mail is correct ({Q25}).")])
	ok = ("print_ok", f"The DANE TLSA record for incoming mail is correct ({Q25}).")

	# Without staged keys: the messages as before, to the whitespace.
	fresh()
	for name, answer, dnssec, want in (
			("correct", [cur], True, [ok]),
			("wrong", ["3 1 1 00"], True, [("print_error", f"The DANE TLSA record for incoming mail ({Q25}) is not correct. It is '3 1 1 00' but it should be '{cur}'.\n\t\t\tIt may take several hours for public DNS to update after a change.")]),
			("two records, one wrong", [cur, "3 1 1 00"], True, [("print_error", f"The DANE TLSA record for incoming mail ({Q25}) is not correct. It is '3 1 1 00; {cur}' but it should be '{cur}'.\n\t\t\tIt may take several hours for public DNS to update after a change.")]),
			("not set, DNSSEC", None, True, [("print_warning", "The DANE TLSA record for incoming mail is not set. This is optional.")]),
			("not set, no DNSSEC", None, False, []),
			("lookup timed out", Timeout(), True, [("print_warning", f"Could not check the DANE TLSA record for incoming mail ({Q25}): the DNS lookup timed out.\n\t\t\tPlease try again later.")]),
			("lookup failed", NoNameservers(), True, [("print_warning", f"Could not check the DANE TLSA record for incoming mail ({Q25}): the DNS lookup failed.\n\t\t\tPlease try again later.")])):
		check(f"status, no staged key, {name}: as before", call(tlsa_messages, answer, dnssec, raw=True), want)

	# A next key.
	fresh()
	write(NEXT, key_pem(NEXT_RSA))
	nxt = tlsa_of(NEXT_RSA)
	dn = f"the staged next TLS key ({NEXT}, RSA 3072 bits)"
	switch = " The box must not switch to the next key before its record has been in public DNS for at least twice its TTL (two days with the box's own DNS)."
	advice = "next to the record of the current key; otherwise it may take some time for public DNS to update."
	check("status, next key, DNS has both: OK, naming the next key's record", call(tlsa_messages, [nxt, cur]),
		[("print_ok", f"The DANE TLSA records for incoming mail are correct ({Q25}): the record of the current TLS key and the record of {dn}, '{nxt}'.")])
	check("status, next key, DNS has only the current one: a warning, not an error, with the advice",
		call(tlsa_messages, [cur]),
		[("print_warning", f"The DANE TLSA record of the current TLS key for incoming mail is correct ({Q25}), but public DNS does not have the record of {dn}, '{nxt}'. If you use External DNS, add it at your DNS provider {advice}{switch}")])
	for name, answer in (("only the next one", [nxt]), ("both and another", [cur, nxt, "3 1 1 00"]), ("the current one and another", [cur, "3 1 1 00"])):
		found = "; ".join(sorted(answer))
		check(f"status, next key, DNS has {name}: an error listing the expected and the found records", call(tlsa_messages, answer),
			[("print_error", f"The DANE TLSA records for incoming mail ({Q25}) are not correct. They are '{found}' but they should be '{cur}' for the current TLS key and '{nxt}' for {dn}. It may take several hours for public DNS to update after a change.")])
	check("status, next key, lookup timed out: as before", call(tlsa_messages, Timeout()),
		[("print_warning", f"Could not check the DANE TLSA record for incoming mail ({Q25}): the DNS lookup timed out. Please try again later.")])
	check("status, next key, not set with DNSSEC: as before", call(tlsa_messages, None),
		[("print_warning", "The DANE TLSA record for incoming mail is not set. This is optional.")])

	fresh()
	write(NEXT, key_pem(NEXT_EC))
	check("status, next key EC P-384, DNS has both: OK, the key named with its curve", call(tlsa_messages, [cur, tlsa_of(NEXT_EC)]),
		[("print_ok", f"The DANE TLSA records for incoming mail are correct ({Q25}): the record of the current TLS key and the record of the staged next TLS key ({NEXT}, EC secp384r1 384 bits), '{tlsa_of(NEXT_EC)}'.")])

	# A next and a previous key.
	fresh()
	write(NEXT, key_pem(NEXT_RSA))
	write(PREV, key_pem(PREV_KEY))
	prv = tlsa_of(PREV_KEY)
	dp = f"the previous TLS key ({PREV}, RSA 2048 bits)"
	check("status, next and previous key, DNS has all three: OK, naming both", call(tlsa_messages, [prv, cur, nxt]),
		[("print_ok", f"The DANE TLSA records for incoming mail are correct ({Q25}): the record of the current TLS key and the record of {dn}, '{nxt}' and the record of {dp}, '{prv}'.")])
	check("status, next and previous key, DNS lacks the previous one: a warning naming it, no advice on the switch",
		call(tlsa_messages, [cur, nxt]),
		[("print_warning", f"The DANE TLSA record of the current TLS key for incoming mail is correct ({Q25}), but public DNS does not have the record of {dp}, '{prv}'. If you use External DNS, add it at your DNS provider {advice}")])
	check("status, next and previous key, DNS has only the current one: a warning naming both",
		call(tlsa_messages, [cur]),
		[("print_warning", f"The DANE TLSA record of the current TLS key for incoming mail is correct ({Q25}), but public DNS does not have the record of {dn}, '{nxt}' and the record of {dp}, '{prv}'. If you use External DNS, add them at your DNS provider {advice}{switch}")])

	# A previous key alone, after a switch.
	fresh()
	write(PREV, key_pem(PREV_KEY))
	check("status, previous key, DNS has both: OK", call(tlsa_messages, [cur, prv]),
		[("print_ok", f"The DANE TLSA records for incoming mail are correct ({Q25}): the record of the current TLS key and the record of {dp}, '{prv}'.")])
	check("status, previous key, DNS has only the current one: a warning", call(tlsa_messages, [cur]),
		[("print_warning", f"The DANE TLSA record of the current TLS key for incoming mail is correct ({Q25}), but public DNS does not have the record of {dp}, '{prv}'. If you use External DNS, add it at your DNS provider {advice}")])
	check("status, previous key, DNS has only the previous one (the old record): an error", call(tlsa_messages, [prv]),
		[("print_error", f"The DANE TLSA records for incoming mail ({Q25}) are not correct. They are '{prv}' but they should be '{cur}' for the current TLS key and '{prv}' for {dp}. It may take several hours for public DNS to update after a change.")])

	# A staged key that is the current one, or the next one again.
	fresh()
	write(NEXT, key_pem(CURRENT))
	check("status, next key = the current key: correct as before, and a warning naming the file", call(tlsa_messages, [cur]),
		[ok, ("print_warning", f"{NEXT} holds the same key as the current certificate, so it adds no DANE TLSA record.")])
	fresh()
	write(NEXT, key_pem(NEXT_RSA))
	write(PREV, key_pem(NEXT_RSA))
	check("status, previous key = the next key: OK for the two records, and a warning naming the file", call(tlsa_messages, [cur, nxt]),
		[("print_ok", f"The DANE TLSA records for incoming mail are correct ({Q25}): the record of the current TLS key and the record of {dn}, '{nxt}'."),
			("print_warning", f"{PREV} holds the same key as {NEXT}, so it adds no DANE TLSA record.")])


case_staged_keys()
case_refused()
case_status()

shutil.rmtree(TMP)
if FAILED:
	print(f"\n{len(FAILED)} case(s) failed")
	sys.exit(1)
print("\nall cases passed")
