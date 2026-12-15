#!/usr/bin/env python3
"""
Offline test of the TLS keys in $STORAGE_ROOT/ssl -- python3 with the
cryptography module (which the box's management daemon uses too), no box
needed. The keys and the certificate are made by the test. Run as an
ordinary user: "root's own" is this user here (utils.ROOT_DIR_OWNER, as in
tests/fork/storage-dirs.py), and rtyaml, dnspython and the modules that need
a box are replaced by stand-ins (YAML as JSON, a resolver that answers from
a table).

  * the scan of ssl/ for certificates and keys (get_ssl_certificates,
    B230): an encrypted private key there (PKCS#8, as openssl genpkey and
    genrsa write it with a passphrase, also under the name of a staged key)
    is skipped instead of ending the scan with TypeError; the box's
    certificate is still found, and the DNS zones are still built.

  tests/fork/tlsa-keys.py

Exit code: 0 = all cases pass, 1 = a case failed (printed).
"""

import datetime
import hashlib
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
MGMT = os.path.abspath(os.path.join(HERE, "..", "..", "management"))
sys.path.insert(0, MGMT)

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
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
for name in ("dateutil", "dateutil.parser", "dateutil.relativedelta", "dateutil.tz", "exclusiveprocess"):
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
sys.modules["web_update"] = web_update

import utils  # noqa: E402
utils.ROOT_DIR_OWNER = os.getuid()
import ssl_certificates  # noqa: E402
import dns_update  # noqa: E402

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


case_encrypted_key_in_ssl()

shutil.rmtree(TMP)
if FAILED:
	print(f"\n{len(FAILED)} case(s) failed")
	sys.exit(1)
print("\nall cases passed")
