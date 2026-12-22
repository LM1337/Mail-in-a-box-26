#!/usr/local/lib/mailinabox/env/bin/python
# Utilities for installing and selecting SSL certificates.

import os, os.path, re, shutil, subprocess, tempfile

from utils import shell, safe_domain_name, sort_domains
import functools
import operator

# SELECTING SSL CERTIFICATES FOR USE IN WEB

def get_ssl_certificates(env, without_key_file=None):
	# Scan all of the installed SSL certificates and map every domain
	# that the certificates are good for to the best certificate for
	# the domain. without_key_file: as if this key file were not there
	# (tls_key.py, before it removes the file).

	from cryptography.hazmat.primitives.asymmetric import dsa, rsa, ec
	from cryptography.x509 import Certificate

	# The certificates are all stored here:
	ssl_root = os.path.join(env["STORAGE_ROOT"], 'ssl')

	# List all of the files in the SSL directory and one level deep.
	def get_file_list():
		if not os.path.exists(ssl_root):
			return
		for fn in os.listdir(ssl_root):
			if fn == 'ssl_certificate.pem':
				# This is always a symbolic link
				# to the certificate to use for
				# PRIMARY_HOSTNAME. Don't let it
				# be eligible for use because we
				# could end up creating a symlink
				# to itself --- we want to find
				# the cert that it should be a
				# symlink to.
				continue
			fn = os.path.join(ssl_root, fn)
			if fn == without_key_file:
				continue
			if os.path.isfile(fn):
				yield fn
			elif os.path.isdir(fn):
				for fn1 in os.listdir(fn):
					fn1 = os.path.join(fn, fn1)
					if os.path.isfile(fn1):
						yield fn1

	# Remember stuff.
	private_keys = { }
	certificates = [ ]
	system_key_file = os.path.join(env['STORAGE_ROOT'], 'ssl', 'ssl_private_key.pem')

	# Scan each of the files to find private keys and certificates.
	# We must load all of the private keys first before processing
	# certificates so that we can check that we have a private key
	# available before using a certificate.
	from cryptography.exceptions import UnsupportedAlgorithm
	for fn in get_file_list():
		try:
			pem = load_pem(load_cert_chain(fn)[0])
		except (ValueError, TypeError, UnsupportedAlgorithm):
			# Not a valid PEM format for a PEM type we care about. An
			# encrypted private key ("ENCRYPTED PRIVATE KEY") raises
			# TypeError, as no passphrase is given: no service could use
			# it either, so it is skipped too and does not end the web
			# and DNS updates, the status checks and the provisioning (B230).
			continue

		# Is it a certificate?
		if isinstance(pem, Certificate):
			certificates.append({ "filename": fn, "cert": pem })
		# It is a private key
		elif (isinstance(pem, (rsa.RSAPrivateKey, dsa.DSAPrivateKey, ec.EllipticCurvePrivateKey))):
			# Several files may hold the same key: a copy of the box's key
			# that an administrator keeps next to it, or a staged key file
			# that is the current key. The last one in the directory's order
			# used to win, and when that was not ssl_private_key.pem itself,
			# PRIMARY_HOSTNAME had no certificate at all (see below, B231).
			# The box's own key file is kept once it is found.
			numbers = pem.public_key().public_numbers()
			if private_keys.get(numbers, {}).get("filename") != system_key_file:
				private_keys[numbers] = { "filename": fn, "key": pem }


	# Process the certificates.
	domains = { }
	for cert in certificates:
		# What domains is this certificate good for?
		cert_domains, primary_domain = get_certificate_domains(cert["cert"])
		cert["primary_domain"] = primary_domain

		# Is there a private key file for this certificate?
		private_key = private_keys.get(cert["cert"].public_key().public_numbers())
		if not private_key:
			continue
		cert["private_key"] = private_key

		# Add this cert to the list of certs usable for the domains.
		for domain in cert_domains:
			# The primary hostname can only use a certificate mapped
			# to the system private key.
			if domain == env['PRIMARY_HOSTNAME'] and cert["private_key"]["filename"] != system_key_file:
				continue

			domains.setdefault(domain, []).append(cert)

	# When the box's name has no certificate of the box's key under its own
	# name, a wildcard certificate of the box's key that covers it is its
	# certificate. get_domain_ssl_files() used to take the best wildcard
	# certificate of any key for it instead, and the post-install step then
	# pointed ssl_certificate.pem at a certificate of another key file:
	# Postfix and Dovecot got a pair of key and certificate that do not
	# match (B235).
	primary_wildcard = re.sub(r"^[^\.]+", "*", env['PRIMARY_HOSTNAME'])
	if env['PRIMARY_HOSTNAME'] not in domains:
		own = [c for c in domains.get(primary_wildcard, []) if c["private_key"]["filename"] == system_key_file]
		if own:
			domains[env['PRIMARY_HOSTNAME']] = own

	# Sort the certificates to prefer good ones.
	from datetime import datetime, timezone
	now = datetime.now(timezone.utc)
	ret = { }
	for domain, cert_list in domains.items():
		#for c in cert_list: print(domain, c.not_valid_before_utc, c.not_valid_after_utc, "("+str(now)+")", c.issuer, c.subject, c._filename)
		cert_list.sort(key = lambda cert : (
			# must be valid NOW
			cert["cert"].not_valid_before_utc <= now <= cert["cert"].not_valid_after_utc,

			# prefer one that is not self-signed
			cert["cert"].issuer != cert["cert"].subject,

			###########################################################
			# The above lines ensure that valid certificates are chosen
			# over invalid certificates. The lines below choose between
			# multiple valid certificates available for this domain.
			###########################################################

			# prefer one with the expiration furthest into the future so
			# that we can easily rotate to new certs as we get them
			cert["cert"].not_valid_after_utc,

			###########################################################
			# We always choose the certificate that is good for the
			# longest period of time. This is important for how we
			# provision certificates for Let's Encrypt. To ensure that
			# we don't re-provision every night, we have to ensure that
			# if we choose to provison a certificate that it will
			# *actually* be used so the provisioning logic knows it
			# doesn't still need to provision a certificate for the
			# domain.
			###########################################################

			# in case a certificate is installed in multiple paths,
			# prefer the... lexicographically last one?
			cert["filename"],

		), reverse=True)
		cert = cert_list.pop(0)
		ret[domain] = {
			"private-key": cert["private_key"]["filename"],
			"certificate": cert["filename"],
			"primary-domain": cert["primary_domain"],
			"certificate_object": cert["cert"],
			}

	return ret

def get_domain_ssl_files(domain, ssl_certificates, env, allow_missing_cert=False, use_main_cert=True):
	if use_main_cert or not allow_missing_cert:
		# Get the system certificate info.
		ssl_private_key = os.path.join(os.path.join(env["STORAGE_ROOT"], 'ssl', 'ssl_private_key.pem'))
		ssl_certificate = os.path.join(os.path.join(env["STORAGE_ROOT"], 'ssl', 'ssl_certificate.pem'))
		system_certificate = {
			"private-key": ssl_private_key,
			"certificate": ssl_certificate,
			"primary-domain": env['PRIMARY_HOSTNAME'],
			"certificate_object": load_pem(load_cert_chain(ssl_certificate)[0]),
		}

	if use_main_cert and domain == env['PRIMARY_HOSTNAME']:
		# The primary domain must use the server certificate because
		# it is hard-coded in some service configuration files.
		return system_certificate

	wildcard_domain = re.sub(r"^[^\.]+", "*", domain)
	if domain in ssl_certificates:
		return ssl_certificates[domain]
	if wildcard_domain in ssl_certificates:
		# The box's name only with a certificate of the box's key: one of
		# its wildcard certificates is under its own name already
		# (get_ssl_certificates), the best wildcard may be of another key
		# file (B235).
		if domain != env['PRIMARY_HOSTNAME'] or ssl_certificates[wildcard_domain]["private-key"] == os.path.join(env["STORAGE_ROOT"], 'ssl', 'ssl_private_key.pem'):
			return ssl_certificates[wildcard_domain]
	if not allow_missing_cert:
		# No valid certificate is available for this domain! Return default files.
		return system_certificate
	# No valid certificate is available for this domain.
	return None


# PROVISIONING CERTIFICATES FROM LETSENCRYPT

# A certificate that runs out within this many days is renewed by the
# nightly provisioning (check_certificate's "expiring soon"); tls_key.py
# requests no certificate for the next key that has more.
RENEW_WITHIN_DAYS = 14

def get_certificates_to_provision(env, limit_domains=None, show_valid_certs=True):
	# Get a set of domain names that we can provision certificates for
	# using certbot. We start with domains that the box is serving web
	# for and subtract:
	# * domains not in limit_domains if limit_domains is not empty
	# * domains with custom "A" records, i.e. they are hosted elsewhere
	# * domains with actual "A" records that point elsewhere (misconfiguration)
	# * domains that already have certificates that will be valid for a while

	from web_update import get_web_domains

	existing_certs = get_ssl_certificates(env)

	plausible_web_domains = get_web_domains(env, exclude_dns_elsewhere=False)
	actual_web_domains = get_web_domains(env)

	domains_to_provision = set()
	domains_cant_provision = { }

	for domain in plausible_web_domains:
		# Skip domains that the user doesn't want to provision now.
		if limit_domains and domain not in limit_domains:
			continue

		# Check that there isn't an explicit A/AAAA record, and that the
		# DNS resolves to here.
		problem = get_provisioning_problem(env, domain, actual_web_domains)
		if problem:
			domains_cant_provision[domain] = problem

		else:
			# DNS is all good.

			# Check for a good existing cert.
			existing_cert = get_domain_ssl_files(domain, existing_certs, env, use_main_cert=False, allow_missing_cert=True)
			if existing_cert:
				existing_cert_check = check_certificate(domain, existing_cert['certificate'], existing_cert['private-key'],
					warn_if_expiring_soon=RENEW_WITHIN_DAYS)
				if existing_cert_check[0] == "OK":
					if show_valid_certs:
						domains_cant_provision[domain] = "The domain has a valid certificate already. ({} Certificate: {}, private key {})".format(
							existing_cert_check[1],
							existing_cert['certificate'],
							existing_cert['private-key'])
					continue

			domains_to_provision.add(domain)

	return (domains_to_provision, domains_cant_provision)

def get_provisioning_problem(env, domain, actual_web_domains):
	# Why the CA cannot be asked for a certificate for the domain, or None
	# when it can. actual_web_domains: get_web_domains(env).
	from status_checks import query_dns, normalize_ip

	# Check that there isn't an explicit A/AAAA record.
	if domain not in actual_web_domains:
		return "The domain has a custom DNS A/AAAA record that points the domain elsewhere, so there is no point to installing a TLS certificate here and we could not automatically provision one anyway because provisioning requires access to the website (which isn't here)."

	# Does the domain resolve to this machine in public DNS? If not,
	# we can't do domain control validation. For IPv6 is configured,
	# make sure both IPv4 and IPv6 are correct because we don't know
	# how Let's Encrypt will connect.
	bad_dns = []
	for rtype, value in [("A", env["PUBLIC_IP"]), ("AAAA", env.get("PUBLIC_IPV6"))]:
		if not value: continue # IPv6 is not configured
		response = query_dns(domain, rtype)
		if response != normalize_ip(value):
			bad_dns.append(f"{response} ({rtype})")

	if bad_dns:
		return "The domain name does not resolve to this machine: " \
			+ (", ".join(bad_dns)) \
			+ "."

	return None

def get_provisionable_domains(env, domains):
	# Which of the domains the CA can be asked for a certificate now, and
	# why not for the others ({domain: reason}), with the checks of
	# get_certificates_to_provision, whatever certificates they have. For
	# the TLS key tool (tls_key.py). A domain that the box does not serve
	# web for is not provisionable.
	from web_update import get_web_domains
	plausible_web_domains = set(get_web_domains(env, exclude_dns_elsewhere=False))
	actual_web_domains = get_web_domains(env)
	ok, cant = set(), { }
	for domain in domains:
		if domain not in plausible_web_domains:
			cant[domain] = "The box does not serve this domain."
			continue
		problem = get_provisioning_problem(env, domain, actual_web_domains)
		if problem:
			cant[domain] = problem
		else:
			ok.add(domain)
	return ok, cant

def provision_certificates(env, limit_domains):
	# What domains should we provision certificates for? And what
	# errors prevent provisioning for other domains.
	domains, domains_cant_provision = get_certificates_to_provision(env, limit_domains=limit_domains)

	# Build a list of what happened on each domain or domain-set.
	ret = []
	for domain, error in domains_cant_provision.items():
		ret.append({
			"domains": [domain],
			"log": [error],
			"result": "skipped",
		})

	# Break into groups by DNS zone (group_domains_for_certificates).
	certs = group_domains_for_certificates(domains, env)

	# Provision certificates for the box's private key.
	key_file = os.path.join(env['STORAGE_ROOT'], 'ssl', 'ssl_private_key.pem')
	ret.extend(request_certificates(env, certs,
		lambda: load_pem(load_cert_chain(key_file)[0]),
		lambda cert_file: install_cert_copy_file(cert_file, env)))

	# Run post-install steps (DNS only when a certificate was installed, B139).
	ret.extend(post_install_func(env, update_dns=any(isinstance(r, dict) and r.get("result") == "installed" for r in ret)))

	# Return what happened with each certificate request.
	return ret

def group_domains_for_certificates(domains, env):
	# Break into groups by DNS zone: Group every domain with its parent domain, if
	# its parent domain is in the list of domains to request a certificate for.
	# Start with the zones so that if the zone doesn't need a certificate itself,
	# its children will still be grouped together. Sort the provision domains to
	# put parents ahead of children.
	# Since Let's Encrypt requests are limited to 100 domains at a time,
	# we'll create a list of lists of domains where the inner lists have
	# at most 100 items. By sorting we also get PRIMARY_HOSTNAME, or else the
	# DNS zone domain, as the first entry in each list (unless we overflow
	# beyond 100), which ends up as the primary domain listed in each
	# certificate.
	from dns_update import get_dns_zones
	certs = { }
	for zone, _zonefile in get_dns_zones(env):
		certs[zone] = [[]]
	for domain in sort_domains(domains, env):
		# Is the domain one we've seen so far (a zone), or does it end with one?
		# sort_domains() puts PRIMARY_HOSTNAME first in its zone, before the
		# zone's own name: the zone's name must join the zone's list, not
		# start a new one in its place, which dropped PRIMARY_HOSTNAME and its
		# mta-sts. name from the request when the zone needed a certificate
		# too (the first provisioning of a fresh box, B140).
		for parent in certs:
			if domain == parent or domain.endswith("." + parent):
				# Add this to the parent's list of domains.
				# Start a new group if the list already has
				# 100 items.
				if len(certs[parent][-1]) == 100:
					certs[parent].append([])
				certs[parent][-1].append(domain)
				break
		else:
			# This domain is not a child of any domain we've seen yet, so
			# start a new group. This shouldn't happen since every zone
			# was already added.
			certs[domain] = [[domain]]

	# Flatten to a list of lists of domains (from a mapping). Remove empty
	# lists (zones with no domains that need certs).
	certs = functools.reduce(operator.iadd, certs.values(), [])
	return [_ for _ in certs if len(_) > 0]

def csr_subject(name):
	# The subject of a request (CSR) for a certificate whose first name is
	# name: its Common Name, which may have at most 64 characters. For a
	# longer name the subject stays empty and the CA takes the names from the
	# Subject Alternative Names; cryptography raised ValueError for it, so
	# such a request always failed before it was sent (B234).
	from cryptography import x509
	from cryptography.x509.oid import NameOID
	if len(name) > 64:
		return x509.Name([])
	return x509.Name([ x509.NameAttribute(NameOID.COMMON_NAME, name) ])

def request_certificates(env, domain_lists, load_key, install):
	# Asks the CA (certbot) for a certificate for each list of domains (the
	# first one is its common name), for the private key that load_key()
	# returns (a cryptography object), and gives the file of each new
	# certificate with its chain to install(). Returns what happened with
	# each list: {"domains", "log", "result": "installed" or "error"}.
	# Shared by the nightly provisioning (the box's key) and tls_key.py (the
	# next key).
	ret = []

	# Prepare to provision.

	# Where should we put our Let's Encrypt account info and state cache.
	account_path = os.path.join(env['STORAGE_ROOT'], 'ssl/lets_encrypt')
	if not os.path.exists(account_path):
		os.mkdir(account_path)

	# Provision certificates.
	for domain_list in domain_lists:
		ret.append({
			"domains": domain_list,
			"log": [],
		})
		try:
			# Create a CSR file for our master private key so that certbot
			# uses our private key.
			with tempfile.NamedTemporaryFile() as csr_file:
				# We could use openssl, but certbot requires
				# that the CN domain and SAN domains match
				# the domain list passed to certbot, and adding
				# SAN domains openssl req is ridiculously complicated.
				# subprocess.check_output([
				# 	"openssl", "req", "-new",
				# 	"-key", key_file,
				# 	"-out", csr_file.name,
				# 	"-subj", "/CN=" + domain_list[0],
				# 	"-sha256" ])
				from cryptography import x509
				from cryptography.hazmat.backends import default_backend
				from cryptography.hazmat.primitives.serialization import Encoding
				from cryptography.hazmat.primitives import hashes
				from cryptography.x509.oid import NameOID
				builder = x509.CertificateSigningRequestBuilder()
				builder = builder.subject_name(csr_subject(domain_list[0]))
				builder = builder.add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
				builder = builder.add_extension(x509.SubjectAlternativeName(
					[x509.DNSName(d) for d in domain_list]
				), critical=False)
				request = builder.sign(load_key(), hashes.SHA256(), default_backend())
				with open(csr_file.name, "wb") as f:
					f.write(request.public_bytes(Encoding.PEM))

				# Provision, writing to a temporary file.
				webroot = os.path.join(account_path, 'webroot')
				os.makedirs(webroot, exist_ok=True)
				with tempfile.TemporaryDirectory() as d:
					cert_file = os.path.join(d, 'cert_and_chain.pem')
					print("Provisioning TLS certificates for " + ", ".join(domain_list) + ".")
					certbotret = subprocess.check_output([
						"certbot",
						"certonly",
						#"-v", # just enough to see ACME errors
						"--non-interactive", # will fail if user hasn't registered during Mail-in-a-Box setup

						"-d", ",".join(domain_list), # first will be main domain

						"--csr", csr_file.name, # use our private key; unfortunately this doesn't work with auto-renew so we need to save cert manually
						"--cert-path", os.path.join(d, 'cert'), # we only use the full chain
						"--chain-path", os.path.join(d, 'chain'), # we only use the full chain
						"--fullchain-path", cert_file,

						"--webroot", "--webroot-path", webroot,

						"--config-dir", account_path,
						#"--staging",
					], stderr=subprocess.STDOUT).decode("utf8")
					install(cert_file)

			ret[-1]["log"].append(certbotret)
			ret[-1]["result"] = "installed"
		except subprocess.CalledProcessError as e:
			ret[-1]["log"].append(e.output.decode("utf8"))
			ret[-1]["result"] = "error"
		except Exception as e:
			ret[-1]["log"].append(str(e))
			ret[-1]["result"] = "error"

	return ret

# The name of the provisioning's lock (exclusiveprocess): the path of this
# file, as Lock() made it from the caller's file before. tls_key.py takes the
# same lock, so that it never runs at the same time as the nightly
# provisioning.
PROVISIONING_LOCK_NAME = os.path.abspath(__file__)

def provision_certificates_cmdline():
	import sys
	from exclusiveprocess import Lock

	from utils import load_environment

	Lock(name=PROVISIONING_LOCK_NAME, die=True).forever()
	env = load_environment()

	quiet = False
	domains = []

	for arg in sys.argv[1:]:
		if arg == "-q":
			quiet = True
		else:
			domains.append(arg)

	# Go.
	status = provision_certificates(env, limit_domains=domains)

	# Show what happened.
	for request in status:
		if isinstance(request, str):
			print(request)
		else:
			if quiet and request['result'] == 'skipped':
				continue
			print(request['result'] + ":", ", ".join(request['domains']) + ":")
			for line in request["log"]:
				print(line)
			print()


# INSTALLING A NEW CERTIFICATE FROM THE CONTROL PANEL

def create_csr(domain, ssl_key, country_code, env):
	# A Common Name has at most 64 characters, and openssl refuses a longer
	# one (B237): such a name goes only into the Subject Alternative Names.
	if len(domain) <= 64:
		subject = ["-subj", f"/C={country_code}/CN={domain}"]
	else:
		subject = ["-subj", f"/C={country_code}", "-addext", f"subjectAltName=DNS:{domain}"]
	return shell("check_output", [
				"openssl", "req", "-new",
				"-key", ssl_key,
				"-sha256",
				*subject])

def install_cert(domain, ssl_cert, ssl_chain, env, raw=False):
	# Write the combined cert+chain to a temporary path and validate that it is OK.
	# The certificate always goes above the chain.
	import tempfile
	fd, fn = tempfile.mkstemp('.pem')
	os.write(fd, (ssl_cert + '\n' + ssl_chain).encode("ascii"))
	os.close(fd)

	# Do validation on the certificate before installing it.
	ssl_private_key = os.path.join(os.path.join(env["STORAGE_ROOT"], 'ssl', 'ssl_private_key.pem'))
	cert_status, cert_status_details = check_certificate(domain, fn, ssl_private_key)
	if cert_status != "OK":
		if cert_status == "SELF-SIGNED":
			cert_status = "This is a self-signed certificate. I can't install that."
		os.unlink(fn)
		if cert_status_details is not None:
			cert_status += " " + cert_status_details
		return cert_status

	# Copy certificate into ssl directory.
	install_cert_copy_file(fn, env)

	# Run post-install steps.
	ret = post_install_func(env)
	if raw: return ret
	return "\n".join(ret)


def certificate_file_name(cert):
	# The name of a certificate's file in ssl/ (tools/ssl_cleanup moves it
	# away by the expiration date in it).
	from cryptography.hazmat.primitives import hashes
	from binascii import hexlify
	_all_domains, cn = get_certificate_domains(cert)
	# The name part at most 200 bytes: a first SAN can have up to 253
	# characters, and a file name more than 255 bytes (with room for the
	# temporary names of tls_key.py's writer); the fingerprint keeps the
	# names apart (B233).
	return "{}-{}-{}.pem".format(
		safe_domain_name(cn or "certificate")[:200], # common name (or the first SAN, B233), which should be filename safe because it is IDNA-encoded, but in case of a malformed cert make sure it's ok to use as a filename
		cert.not_valid_after_utc.date().isoformat().replace("-", ""), # expiration date
		hexlify(cert.fingerprint(hashes.SHA256())).decode("ascii")[0:8], # fingerprint prefix
		)

def install_cert_copy_file(fn, env):
	# Where to put it?
	# Make a unique path for the certificate.
	cert = load_pem(load_cert_chain(fn)[0])
	path = certificate_file_name(cert)
	ssl_certificate = os.path.join(os.path.join(env["STORAGE_ROOT"], 'ssl', path))

	# Install the certificate.
	os.makedirs(os.path.dirname(ssl_certificate), exist_ok=True)
	shutil.move(fn, ssl_certificate)


def replace_symlink(target, link):
	# Makes `link` a symbolic link to `target` in one step (rename(2)), so
	# that there is no moment without it (B232).
	import secrets
	tmp = os.path.join(os.path.dirname(link), "." + os.path.basename(link) + "." + secrets.token_hex(6))
	os.symlink(target, tmp)
	try:
		os.replace(tmp, link)
	except BaseException:
		try:
			os.unlink(tmp)
		except OSError:
			pass
		raise

def post_install_func(env, update_dns=True):
	ret = []

	# Get the certificate to use for PRIMARY_HOSTNAME.
	system_ssl_certificate = os.path.join(os.path.join(env["STORAGE_ROOT"], 'ssl', 'ssl_certificate.pem'))
	ssl_certificates = get_ssl_certificates(env)
	cert = get_domain_ssl_files(env['PRIMARY_HOSTNAME'], ssl_certificates, env, use_main_cert=False)
	if not cert or cert['certificate'] == system_ssl_certificate:
		# Ruh-row, we don't have any certificate usable
		# for the primary hostname. get_domain_ssl_files then returns the
		# system certificate, the link below itself, which became a link to
		# itself: Postfix lost its certificate and Dovecot did not start
		# again (B231). The link stays as it is.
		ret.append("there is no valid certificate for " + env['PRIMARY_HOSTNAME'])
		cert = None

	# Symlink the best cert for PRIMARY_HOSTNAME to the system
	# certificate path, which is hard-coded for various purposes, and then
	# restart postfix and dovecot.
	if cert and os.readlink(system_ssl_certificate) != cert['certificate']:
		# Update symlink: a new link under a name of its own, renamed over
		# the old one. Removing the old link first left a moment without
		# it, in which a starting service found no certificate, and an
		# interruption there left none at all; setup then made a new
		# self-signed certificate (B232).
		ret.append("updating primary certificate")
		ssl_certificate = cert['certificate']
		replace_symlink(ssl_certificate, system_ssl_certificate)

		# Restart postfix and dovecot so they pick up the new file.
		shell('check_call', ["/usr/sbin/service", "postfix", "restart"])
		shell('check_call', ["/usr/sbin/service", "dovecot", "restart"])
		ret.append("mail services restarted")

		# The DANE TLSA record will remain valid so long as the private key
		# hasn't changed. We don't ever change the private key automatically.
		# If the user does it, they must manually update DNS.

	# Update the web configuration so nginx picks up the new certificate file.
	from web_update import do_web_update
	ret.append( do_web_update(env) )

	# dns_update.py publishes the "_mta-sts" TXT record of a mail domain only
	# when its policy host (mta-sts.<domain>) has a valid certificate. After the
	# first certificate of a box the record was missing until the next DNS
	# update (the daily one at the latest), and the status checks reported the
	# MTA-STS policy as missing (B139). Update DNS now, after nginx serves the
	# policy with the new certificate.
	if update_dns:
		from dns_update import do_dns_update
		ret.append(do_dns_update(env))

	return ret

# VALIDATION OF CERTIFICATES

def check_certificate(domain, ssl_certificate, ssl_private_key, warn_if_expiring_soon=10, rounded_time=False, just_check_domain=False):
	# Check that the ssl_certificate & ssl_private_key files are good
	# for the provided domain.

	from cryptography.hazmat.primitives.asymmetric import rsa, dsa, ec
	from cryptography.x509 import Certificate

	# The ssl_certificate file may contain a chain of certificates. We'll
	# need to split that up before we can pass anything to openssl or
	# parse them in Python. Parse it with the cryptography library.
	try:
		ssl_cert_chain = load_cert_chain(ssl_certificate)
		cert = load_pem(ssl_cert_chain[0])
		if not isinstance(cert, Certificate): raise ValueError("This is not a certificate file.")
	except ValueError as e:
		return (f"There is a problem with the certificate file: {e!s}", None)

	# First check that the domain name is one of the names allowed by
	# the certificate.
	if domain is not None:
		certificate_names, _cert_primary_name = get_certificate_domains(cert)

		# Check that the domain appears among the acceptable names, or a wildcard
		# form of the domain name (which is a stricter check than the specs but
		# should work in normal cases).
		wildcard_domain = re.sub(r"^[^\.]+", "*", domain)
		if domain not in certificate_names and wildcard_domain not in certificate_names:
			return ("The certificate is for the wrong domain name. It is for {}.".format(", ".join(sorted(certificate_names))), None)

	# Second, check that the certificate matches the private key.
	if ssl_private_key is not None:
		try:
			with open(ssl_private_key, 'rb') as f:
				priv_key = load_pem(f.read())
		except ValueError as e:
			return (f"The private key file {ssl_private_key} is not a private key file: {e!s}", None)

		if (not isinstance(priv_key, rsa.RSAPrivateKey)
			and not isinstance(priv_key, dsa.DSAPrivateKey)
			and not isinstance(priv_key, ec.EllipticCurvePrivateKey)):
			return (f"The private key file {ssl_private_key} is not a private key file.", None)

		if priv_key.public_key().public_numbers() != cert.public_key().public_numbers():
			return (f"The certificate does not correspond to the private key at {ssl_private_key}.", None)

		# We could also use the openssl command line tool to get the modulus
		# listed in each file. The output of each command below looks like "Modulus=XXXXX".
		# $ openssl rsa -inform PEM -noout -modulus -in ssl_private_key
		# $ openssl x509 -in ssl_certificate -noout -modulus

	# Third, check if the certificate is self-signed. Return a special flag string.
	if cert.issuer == cert.subject:
		return ("SELF-SIGNED", None)

	# When selecting which certificate to use for non-primary domains, we check if the primary
	# certificate or a www-parent-domain certificate is good for the domain. There's no need
	# to run extra checks beyond this point.
	if just_check_domain:
		return ("OK", None)

	# Check that the certificate hasn't expired. The not_valid_*_utc datetimes
	# (cryptography >= 42) are timezone-aware UTC, so compare with an aware
	# current time. The naive not_valid_before/after are deprecated.
	from datetime import datetime, timezone
	now = datetime.now(timezone.utc)
	if not(cert.not_valid_before_utc <= now <= cert.not_valid_after_utc):
		return (f"The certificate has expired or is not yet valid. It is valid from {cert.not_valid_before_utc} to {cert.not_valid_after_utc}.", None)

	# Next validate that the certificate is valid. This checks whether the certificate
	# is self-signed, that the chain of trust makes sense, that it is signed by a CA
	# that Ubuntu has installed on this machine's list of CAs, and I think that it hasn't
	# expired.

	# The certificate chain has to be passed separately and is given via STDIN.
	# This command returns a non-zero exit status in most cases, so trap errors.
	retcode, verifyoutput = shell('check_output', [
		"openssl",
		"verify", "-verbose",
		"-purpose", "sslserver", "-policy_check",]
		+ ([] if len(ssl_cert_chain) == 1 else ["-untrusted", "/proc/self/fd/0"])
		+ [ssl_certificate],
		input=b"\n\n".join(ssl_cert_chain[1:]),
		trap=True)

	if "self signed" in verifyoutput:
		# Certificate is self-signed. Probably we detected this above.
		return ("SELF-SIGNED", None)

	if retcode != 0:
		if "unable to get local issuer certificate" in verifyoutput:
			return (f"The certificate is missing an intermediate chain or the intermediate chain is incorrect or incomplete. ({verifyoutput})", None)

		# There is some unknown problem. Return the `openssl verify` raw output.
		return ("There is a problem with the certificate.", verifyoutput.strip())

	# `openssl verify` returned a zero exit status so the cert is currently
	# good.

	# But is it expiring soon?
	cert_expiration_date = cert.not_valid_after_utc
	ndays = (cert_expiration_date-now).days
	if not rounded_time or ndays <= 10:
		# Yikes better renew soon!
		expiry_info = "The certificate expires in %d days on %s." % (ndays, cert_expiration_date.date().isoformat())
	else:
		# We'll renew it with Lets Encrypt.
		expiry_info = f"The certificate expires on {cert_expiration_date.date().isoformat()}."

	if warn_if_expiring_soon and ndays <= warn_if_expiring_soon:
		# Warn on day 10 to give 4 days for us to automatically renew the
		# certificate, which occurs on day 14.
		return ("The certificate is expiring soon: " + expiry_info, None)

	# Return the special OK code.
	return ("OK", expiry_info)

def load_cert_chain(pemfile):
	# A certificate .pem file may contain a chain of certificates.
	# Load the file and split them apart.
	with open(pemfile, "rb") as f:
		return split_pem(f.read())

def split_pem(data):
	# The PEM blocks in data (bytes); ValueError when there are none.
	re_pem = rb"(-+BEGIN (?:.+)-+[\r\n]+(?:[A-Za-z0-9+/=]{1,64}[\r\n]+)+-+END (?:.+)-+[\r\n]+)"
	pem = data + b"\n" # ensure trailing newline
	pemblocks = re.findall(re_pem, pem)
	if len(pemblocks) == 0:
		msg = "File does not contain valid PEM data."
		raise ValueError(msg)
	return pemblocks

def load_pem(pem):
	# Parse a "---BEGIN .... END---" PEM string and return a Python object for it
	# using classes from the cryptography package.
	from cryptography.x509 import load_pem_x509_certificate
	from cryptography.hazmat.primitives import serialization
	from cryptography.hazmat.backends import default_backend
	pem_type = re.match(b"-+BEGIN (.*?)-+[\r\n]", pem)
	if pem_type is None:
		msg = "File is not a valid PEM-formatted file."
		raise ValueError(msg)
	pem_type = pem_type.group(1)
	if pem_type.endswith(b"PRIVATE KEY"):
		return serialization.load_pem_private_key(pem, password=None, backend=default_backend())
	if pem_type == b"CERTIFICATE":
		return load_pem_x509_certificate(pem, default_backend())
	raise ValueError("Unsupported PEM object type: " + pem_type.decode("ascii", "replace"))

def get_certificate_domains(cert):
	# (all the names the certificate is good for, its primary name). The
	# primary name is the Subject Common Name (CN), or, when the certificate
	# has none, the first DNS name of its Subject Alternative Names in the
	# certificate's own order; None only when it has neither. A certificate
	# need not have a CN: Let's Encrypt leaves it out in its tlsserver and
	# shortlived profiles, and in its classic profile when the name would
	# have more than 64 characters, and other ACME CAs leave it out too. The
	# primary name names the certificate's file (install_cert_copy_file),
	# which raised TypeError for None and threw the new certificate away
	# (B233).
	from cryptography.x509 import DNSName, ExtensionNotFound, OID_COMMON_NAME, OID_SUBJECT_ALTERNATIVE_NAME
	import idna

	names = set()
	cn = None

	# The domain may be found in the Subject Common Name (CN). This comes back as an IDNA (ASCII)
	# string, which is the format we store domains in - so good.
	try:
		cn = cert.subject.get_attributes_for_oid(OID_COMMON_NAME)[0].value
		names.add(cn)
	except IndexError:
		# No common name? Certificate is probably generated incorrectly.
		# But we'll let it error-out when it doesn't find the domain.
		pass

	# ... or be one of the Subject Alternative Names. The cryptography library handily IDNA-decodes
	# the names for us. We must encode back to ASCII, but wildcard certificates can't pass through
	# IDNA encoding/decoding so we must special-case. See https://github.com/pyca/cryptography/pull/2071.
	def idna_decode_dns_name(dns_name):
		if dns_name.startswith("*."):
			return "*." + idna.encode(dns_name[2:]).decode('ascii')
		return idna.encode(dns_name).decode('ascii')

	try:
		sans = cert.extensions.get_extension_for_oid(OID_SUBJECT_ALTERNATIVE_NAME).value.get_values_for_type(DNSName)
		sans = [idna_decode_dns_name(san) for san in sans]
		names.update(sans)
		if cn is None and sans:
			cn = sans[0]
	except ExtensionNotFound:
		pass

	return names, cn

# THE TLS KEY AND THE STAGED KEYS NEXT TO IT (DANE TLSA RECORDS)

# Every certificate of the box is made for one key, ssl/ssl_private_key.pem,
# which Postfix, Dovecot and nginx read. The box's DANE TLSA records
# (dns_update.py) pin the public key of that key, so they stay right when a
# certificate is renewed. Replacing the key needs the record of the new key in
# DNS before the switch: RFC 7671, section 8.1 publishes it next to the current
# one, waits at least two TTLs, switches, then removes the old one. Two
# optional files next to the key hold the keys around a switch:
#
#   ssl/ssl_private_key_next.pem   the next key, staged before a switch
#   ssl/ssl_private_key_prev.pem   the previous key, kept for a while after one
#
# The box publishes a TLSA record for each of them whose public key differs
# from that of the current certificate, after the current one. tls_key.py
# makes these files and switches the keys.
#
# A TLSA record vouches for a key to every sender that validates DANE, so no
# account but root may be able to make the box publish one. The storage user
# owns $STORAGE_ROOT and can rename ssl/ and put a directory of its own there
# (B212). The files are therefore read like the other files of root's below
# $STORAGE_ROOT: ssl/ is opened once and checked through its descriptor
# (utils.open_root_dir: a directory, not a symbolic link, of root's own that no
# group or other account may write), and each file only through it, without
# following a symbolic link: a regular file of root's that no group or other
# account may read or write (setup makes the current key 0600, and the
# services read it as root), at most 64 kB, an unencrypted private key in PEM
# form, RSA or EC (the kinds of key that the box's certificates use). Anything
# else gives no record and the reason, which the status checks show. The
# record of the current key still comes from ssl/ssl_certificate.pem, read by
# path as before (and as the services read the certificate and the key).

TLS_STAGED_KEY_FILES = (
	("keyfile", "ssl_private_key.pem"),
	("next", "ssl_private_key_next.pem"),
	("prev", "ssl_private_key_prev.pem"),
)
TLS_KEY_FILE_LIMIT = 65536

def tlsa_record_value(public_key):
	# The DANE TLSA record of a public key: "3 1 1 <SHA-256>". We used to use
	# "3 0 1", which pins the (leaf) certificate itself, but certificates change
	# often. "3 1 1" pins the leaf certificate's (3) subject public key (1) with
	# SHA-256 (1), the hash of its DER SubjectPublicKeyInfo, so it stays valid
	# for every certificate made for the same key. See RFC 6698, section 2.1,
	# http://blog.huque.com/2012/10/dnssec-and-certificates.html,
	# https://community.letsencrypt.org/t/please-avoid-3-0-1-and-3-0-2-dane-tlsa-records-with-le-certificates/7022
	# and https://github.com/mail-in-a-box/mailinabox/issues/268#issuecomment-167160243.
	import hashlib
	from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
	subject_public_key = public_key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
	return "3 1 1 " + hashlib.sha256(subject_public_key).hexdigest()

def describe_tls_key(public_key):
	# ("RSA" or "EC", size in bits, the EC curve's name or None); (None, None,
	# None) for another kind of key.
	from cryptography.hazmat.primitives.asymmetric import rsa, ec
	if isinstance(public_key, rsa.RSAPublicKey):
		return ("RSA", public_key.key_size, None)
	if isinstance(public_key, ec.EllipticCurvePublicKey):
		return ("EC", public_key.key_size, public_key.curve.name)
	return (None, None, None)

def read_staged_tls_key(dfd, name):
	# The public key of the private key file `name` in ssl/ (dfd, from
	# utils.open_root_dir). FileNotFoundError when there is no such file,
	# ValueError with the reason when it is not used.
	return read_tls_private_key(dfd, name).public_key()

def read_tls_private_key(dfd, name):
	# The private key (a cryptography object) of the key file `name` in ssl/
	# (dfd, from utils.open_root_dir), with the checks of a staged key above
	# (also for tls_key.py). FileNotFoundError when there is no such file,
	# ValueError with the reason when it is not used.
	import errno, stat, utils
	from cryptography.exceptions import UnsupportedAlgorithm
	from cryptography.hazmat.primitives import serialization
	from cryptography.hazmat.primitives.asymmetric import rsa, ec
	try:
		# O_NONBLOCK: a FIFO in its place must not block.
		fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
	except FileNotFoundError:
		raise
	except OSError as e:
		if e.errno == errno.ELOOP:
			raise ValueError("it is a symbolic link") from e
		raise ValueError(f"it cannot be opened: {e.strerror}") from e
	try:
		# Checked through the descriptor before it becomes a file object
		# (which refuses a directory with an exception of its own).
		st = os.fstat(fd)
		mode = stat.S_IMODE(st.st_mode)
		if not stat.S_ISREG(st.st_mode):
			raise ValueError("it is not a regular file")
		if st.st_uid != utils.ROOT_DIR_OWNER:
			raise ValueError(f"it belongs to the user ID {st.st_uid}, not to root")
		if mode & 0o022:
			raise ValueError(f"group or other accounts may write it (mode {mode:04o}; it must be readable and writable by root only, like 0600)")
		if mode & 0o044:
			raise ValueError(f"group or other accounts may read it (mode {mode:04o}; it must be readable and writable by root only, like 0600)")
		with os.fdopen(fd, "rb", closefd=False) as f:
			data = f.read(TLS_KEY_FILE_LIMIT + 1)
	except OSError as e:
		raise ValueError(f"it cannot be read: {e.strerror}") from e
	finally:
		os.close(fd)
	if len(data) > TLS_KEY_FILE_LIMIT:
		raise ValueError(f"it is larger than {TLS_KEY_FILE_LIMIT} bytes")
	try:
		key = serialization.load_pem_private_key(data, password=None)
	except TypeError as e:
		raise ValueError("it is encrypted (the services need the key without a passphrase)") from e
	except (ValueError, UnsupportedAlgorithm) as e:
		raise ValueError(f"it holds no private key in PEM form that can be read ({str(e).split('. ')[0]})") from e
	if not isinstance(key, (rsa.RSAPrivateKey, ec.EllipticCurvePrivateKey)):
		kind = type(key).__name__.replace("PrivateKey", "") or "unknown"
		raise ValueError(f"it is a key of the kind {kind}; the box's certificates use RSA or EC keys")
	return key

def get_tls_key_states(env):
	# The key of the current certificate and the staged keys next to it, in
	# this order: current, keyfile, next, prev. One implementation for the
	# TLSA records of the zones, the status checks and a tool that switches
	# keys. "keyfile" is ssl_private_key.pem itself, read like the staged
	# files: normally the key of the current certificate (same_as "current",
	# no record of its own). It differs only for a moment of a switch, after
	# the key file moved and before the link to the certificate does (or when
	# a switch stopped there): its record is then published too, so that no
	# DNS update in that state withdraws the record of the key that the
	# services are about to present. Each is a dict:
	#   which     "current", "keyfile", "next" or "prev"
	#   file      the file read (current: the certificate ssl_certificate.pem)
	#   present   whether the file is there
	#   error     why it is not used (None when it is used or not there)
	#   key_type, key_size, curve
	#             "RSA" or "EC", the size in bits, the curve's name (EC only)
	#   tlsa      its TLSA record value, None when it is not used
	#   same_as   "current", "keyfile" or "next" when it is the same public
	#             key as that one: it gets no record of its own
	#   publish   whether the box publishes its TLSA record
	# Like the single record before, the current one raises when the
	# certificate cannot be read; the staged files never raise.
	import utils
	ssl_root = os.path.join(env["STORAGE_ROOT"], "ssl")

	def state(which, fn, present, error=None, public_key=None):
		key_type, key_size, curve = describe_tls_key(public_key) if public_key is not None else (None, None, None)
		return { "which": which, "file": fn, "present": present, "error": error,
			"key_type": key_type, "key_size": key_size, "curve": curve,
			"tlsa": tlsa_record_value(public_key) if public_key is not None else None,
			"same_as": None, "publish": False }

	cert_fn = os.path.join(ssl_root, "ssl_certificate.pem")
	states = [state("current", cert_fn, True, public_key=load_pem(load_cert_chain(cert_fn)[0]).public_key())]

	try:
		dfd, dir_error = utils.open_root_dir(ssl_root), None
	except OSError as e:
		dfd, dir_error = None, str(e)
	try:
		for which, name in TLS_STAGED_KEY_FILES:
			fn = os.path.join(ssl_root, name)
			if dfd is None:
				# ssl/ cannot be trusted: none of its files is used. Whether
				# one is there (not following a link) only decides whether
				# the status checks name the reason.
				present = os.path.lexists(fn)
				states.append(state(which, fn, present, dir_error if present else None))
				continue
			try:
				states.append(state(which, fn, True, public_key=read_staged_tls_key(dfd, name)))
			except FileNotFoundError:
				states.append(state(which, fn, False))
			except ValueError as e:
				states.append(state(which, fn, True, str(e)))
			except Exception as e:
				# Whatever else goes wrong with a staged file must not end
				# the DNS update or the status checks.
				states.append(state(which, fn, True, f"it cannot be read ({type(e).__name__}: {e})"))
	finally:
		if dfd is not None:
			os.close(dfd)

	# One record per public key: the current one always, a staged key only
	# when it is not the same key as one before it.
	seen = { }
	for s in states:
		if s["tlsa"] is None:
			continue
		if s["tlsa"] in seen:
			s["same_as"] = seen[s["tlsa"]]
		else:
			seen[s["tlsa"]] = s["which"]
			s["publish"] = True
	return states

if __name__  == "__main__":
	# Provision certificates.
	provision_certificates_cmdline()
