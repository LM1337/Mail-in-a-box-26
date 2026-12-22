#!/usr/local/lib/mailinabox/env/bin/python
#
# Replaces the box's TLS key without a gap for DANE (RFC 7671, section 8.1).
#
# Every certificate of the box is made for one key, ssl/ssl_private_key.pem,
# and the box's DANE TLSA records ("3 1 1") are the hash of its public key. A
# sending server that checks DANE keeps the TLSA records it looked up for up to
# their TTL (Postfix also in its own memory), so a new key must have its record
# in DNS for that long before the box uses it. ssl_certificates.py publishes
# the records of two staged files next to the key (get_tls_key_states):
#
#   ssl/ssl_private_key_next.pem   the next key, staged before a switch
#   ssl/ssl_private_key_prev.pem   the previous key, kept for a while after one
#
# This tool makes the next key, waits until its record has been served by all
# authoritative name servers for twice its TTL, gets certificates for it and
# then switches. Run as root from the Mail-in-a-Box directory:
#
#   management/tls_key.py status          what is staged, what DNS says, when
#                                         the switch may run
#   management/tls_key.py prepare         make the next key (RSA 3072) and
#                                         publish its record
#   management/tls_key.py switch [--no-wait]
#                                         certificates for the next key, then
#                                         the switch, then a check of the ports
#   management/tls_key.py back            back to the previous key (while it is
#                                         kept); the key switched to is staged again
#   management/tls_key.py abort           remove the next key (before the switch)
#   management/tls_key.py csr [--previous] [NAME...]
#                                         a CSR for the next key (or the
#                                         previous one), for a certificate
#                                         that the box cannot get
#   management/tls_key.py install-cert FILE
#                                         put such a certificate in place
#   management/tls_key.py nightly         the step of daily_tasks.sh
#
# Root does no file operation by path in $STORAGE_ROOT/ssl here: ssl/ is opened
# once (utils.open_root_dir: a directory of root's own that nobody else may
# write) and every file is read, written, linked, renamed or removed only
# through that descriptor, without following a symbolic link. What this tool
# leaves to the existing code is named where it is called: the scan of the
# certificates (get_ssl_certificates), the post-install step (the link
# ssl_certificate.pem, the restarts, nginx, DNS) and certbot read and write
# by path, as the nightly provisioning does; before each of them the tool
# checks that the path still leads to the directory it checked.
#
# What it remembers (when the next key was made, when its record was first
# seen on all name servers, the switch) is in /var/lib/mailinabox/tls-key,
# a directory of root's own (utils.open_root_path). It does not travel with
# $STORAGE_ROOT: on a moved box the wait starts again at the next sighting.

import datetime, errno, json, os, os.path, secrets, stat, subprocess, sys, tempfile, time

import utils
import ssl_certificates as sslc

KEY_FILE = "ssl_private_key.pem"
NEXT_FILE = "ssl_private_key_next.pem"
PREV_FILE = "ssl_private_key_prev.pem"
LINK = "ssl_certificate.pem"

STATE_DIR = ("var", "lib", "mailinabox", "tls-key")
STATE_FILE = "state.json"
FS_ROOT = "/" # where STATE_DIR starts (the offline tests use their own)

NEW_KEY_BITS = 3072 # as setup/ssl.sh makes it for new boxes
DEFAULT_TTL = 86400 # the box's zones ($TTL), when no name server told another
CERT_FILE_LIMIT = 1 << 20

# The ports whose certificate the switch checks: (port, STARTTLS with SMTP).
PORTS = [(25, True), (587, True), (465, False), (993, False), (995, False), (443, False)]
PROBE_HOST = "127.0.0.1"
PROBE_TRIES = 3
PROBE_PAUSE = 3

def now():
	return time.time()

def sleep(seconds):
	time.sleep(seconds)

def when(t):
	return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

def hours(seconds):
	# "24 hours", "2 days", "5 minutes"
	if seconds >= 2 * 86400 and seconds % 86400 == 0:
		return f"{seconds // 86400} days"
	if seconds >= 3600:
		return f"{seconds / 3600:.3g} hours"
	return f"{max(1, round(seconds / 60))} minutes"

def out(*lines):
	for line in lines:
		print(line)

class Refused(Exception):
	# A command that cannot go on, with the reason; nothing was changed by it
	# unless the message says so.
	pass

########################################################################
# ssl/ through its descriptor

class SslDir:
	def __init__(self, env):
		self.path = os.path.join(env["STORAGE_ROOT"], "ssl")
		try:
			self.fd = utils.open_root_dir(self.path)
		except OSError as e:
			raise Refused(f"{e}. The tool works only on an ssl/ of root's own that no group or other account may write (chown root:root, chmod 755).") from e

	def close(self):
		if self.fd is not None:
			os.close(self.fd)
			self.fd = None

	def still_there(self):
		# Whether the path still leads to the directory that was checked, for
		# the code that works by path (get_ssl_certificates, the post-install
		# step, certbot).
		try:
			st = os.stat(self.path, follow_symlinks=False)
		except OSError:
			return False
		fst = os.fstat(self.fd)
		return stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == (fst.st_dev, fst.st_ino)

	def require_still_there(self):
		if not self.still_there():
			raise Refused(f"{self.path} is no longer the directory that was checked (it was renamed or replaced). Nothing more was done.")

	def lstat(self, name):
		try:
			return os.stat(name, dir_fd=self.fd, follow_symlinks=False)
		except FileNotFoundError:
			return None

	def open_subdir(self, name):
		return utils.open_root_dir(name, dir_fd=self.fd)

	def read_file(self, rel, limit=CERT_FILE_LIMIT):
		# The bytes of the regular file of root's at rel ("name" or
		# "dir/name"), not through a link; OSError with the reason.
		parts = rel.split("/")
		if len(parts) > 2 or any(p in ("", ".", "..") for p in parts):
			raise OSError(f"{rel} is not a file in {self.path} or one directory below it")
		dfd = self.fd if len(parts) == 1 else self.open_subdir(parts[0])
		try:
			return utils.read_root_file(dfd, parts[-1], limit=limit)
		finally:
			if dfd != self.fd:
				os.close(dfd)

	def write_file(self, name, data, mode, replace):
		# A new file under a name of its own (O_EXCL, never through a link),
		# written and synced, then put at name: renamed over an old file when
		# replace, else linked (an existing file is never overwritten,
		# FileExistsError).
		tmp = f".{name}.{secrets.token_hex(6)}"
		fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=self.fd)
		try:
			try:
				os.fchmod(fd, mode)
				view = memoryview(data)
				while view:
					view = view[os.write(fd, view):]
				os.fsync(fd)
			finally:
				os.close(fd)
			if replace:
				os.rename(tmp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
			else:
				os.link(tmp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
		finally:
			try:
				os.unlink(tmp, dir_fd=self.fd)
			except FileNotFoundError:
				pass
		os.fsync(self.fd)

	def link(self, src, dst):
		os.link(src, dst, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
		os.fsync(self.fd)

	def rename(self, src, dst):
		os.rename(src, dst, src_dir_fd=self.fd, dst_dir_fd=self.fd)
		os.fsync(self.fd)

	def unlink(self, name):
		os.unlink(name, dir_fd=self.fd)
		os.fsync(self.fd)

	def replace_link(self, target, name):
		# The symbolic link name -> target in one step (B232), through ssl/.
		tmp = f".{name}.{secrets.token_hex(6)}"
		os.symlink(target, tmp, dir_fd=self.fd)
		try:
			os.rename(tmp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
		except BaseException:
			try:
				os.unlink(tmp, dir_fd=self.fd)
			except OSError:
				pass
			raise
		os.fsync(self.fd)

	def certificates(self):
		# Every certificate file in ssl/ and one directory below it (as
		# get_ssl_certificates looks): (relative path, certificate, bytes).
		found = []
		for name in sorted(os.listdir(self.fd)):
			if name.startswith("."):
				continue
			st = self.lstat(name)
			if st is None:
				continue
			if stat.S_ISREG(st.st_mode):
				found.extend(self._certificate(name))
			elif stat.S_ISDIR(st.st_mode):
				try:
					sub = self.open_subdir(name)
				except OSError:
					continue
				try:
					for name1 in sorted(os.listdir(sub)):
						try:
							regular = stat.S_ISREG(os.stat(name1, dir_fd=sub, follow_symlinks=False).st_mode)
						except OSError:
							continue
						if regular and not name1.startswith("."):
							found.extend(self._certificate(name + "/" + name1))
				finally:
					os.close(sub)
		return found

	def _certificate(self, rel):
		try:
			data = self.read_file(rel)
			cert = parse_certificate(data)
		except (OSError, ValueError):
			return []
		return [(rel, cert, data)] if cert is not None else []

def parse_certificate(data):
	# The first certificate of a PEM file (bytes), None for another PEM
	# object; ValueError when there is no PEM.
	from cryptography.x509 import load_pem_x509_certificate
	block = sslc.split_pem(data)[0]
	if not block.lstrip(b"-").startswith(b"BEGIN CERTIFICATE"):
		return None
	return load_pem_x509_certificate(block)

class KeyFile:
	# One of the three key files of ssl/, read with the checks of a staged key
	# (ssl_certificates.read_tls_private_key).
	def __init__(self, sd, name):
		self.name = name
		self.path = os.path.join(sd.path, name)
		self.key = self.tlsa = self.error = self.inode = None
		st = sd.lstat(name)
		self.present = st is not None
		if not self.present:
			return
		if stat.S_ISREG(st.st_mode):
			self.inode = (st.st_dev, st.st_ino)
		try:
			self.key = sslc.read_tls_private_key(sd.fd, name)
			self.tlsa = sslc.tlsa_record_value(self.key.public_key())
		except FileNotFoundError:
			self.present = False
		except ValueError as e:
			self.error = str(e)
		except Exception as e:
			self.error = f"it cannot be read ({type(e).__name__}: {e})"

	def usable(self):
		return self.key is not None

	def describe(self):
		if not self.present:
			return "none"
		if self.error:
			return f"not usable: {self.error}"
		return f"{describe_key(self.key.public_key())}, {self.tlsa}"

def describe_key(public_key):
	kind, size, curve = sslc.describe_tls_key(public_key)
	return " ".join(x for x in (kind, curve, f"{size} bits" if size else None) if x) or "a key of another kind"

class Files:
	# The key files and the link to the current certificate, read now.
	def __init__(self, sd):
		self.current = KeyFile(sd, KEY_FILE)
		self.next = KeyFile(sd, NEXT_FILE)
		self.prev = KeyFile(sd, PREV_FILE)
		try:
			self.cert_rel, self.cert, self.cert_data = read_current_certificate(sd)
			self.cert_tlsa = sslc.tlsa_record_value(self.cert.public_key())
			self.cert_error = None
		except (OSError, ValueError) as e:
			self.cert_rel = self.cert = self.cert_data = self.cert_tlsa = None
			self.cert_error = str(e)

	def prev_is_current(self):
		# The previous key file holds the current key: the switch stopped
		# after its first step (a hard link of the current key file), or a
		# restore from a backup made that link two files with the same key.
		if self.prev.inode is not None and self.prev.inode == self.current.inode:
			return True
		return self.prev.tlsa is not None and self.prev.tlsa == self.current.tlsa

def read_current_certificate(sd):
	# (path relative to ssl/, the certificate, the file's bytes) of the link
	# ssl_certificate.pem, read through ssl/. ValueError with the reason.
	try:
		target = os.readlink(LINK, dir_fd=sd.fd)
	except FileNotFoundError:
		raise ValueError(f"{sd.path}/{LINK} does not exist")
	except OSError:
		raise ValueError(f"{sd.path}/{LINK} is not a symbolic link")
	if target.startswith(sd.path + "/"):
		rel = target[len(sd.path) + 1:]
	elif not os.path.isabs(target):
		rel = target
	else:
		raise ValueError(f"{sd.path}/{LINK} points outside {sd.path} ({target})")
	try:
		data = sd.read_file(rel)
		cert = parse_certificate(data)
	except OSError as e:
		raise ValueError(f"the certificate of {sd.path}/{LINK} cannot be read: {e}")
	if cert is None:
		raise ValueError(f"{sd.path}/{LINK} leads to no certificate")
	return rel, cert, data

def is_self_signed(cert):
	return cert.issuer == cert.subject

########################################################################
# What the tool remembers

def open_state_dir(create):
	try:
		return utils.open_root_path(STATE_DIR, create, FS_ROOT)
	except FileNotFoundError:
		if create:
			raise
		return None
	except OSError as e:
		raise Refused(f"{e}: the tool keeps what it remembers there and cannot use it.") from e

def load_state(create=False):
	# What is remembered ({} when nothing is); the directory is made only
	# when something is saved.
	dfd = open_state_dir(create)
	if dfd is None:
		return {}
	try:
		try:
			data = utils.read_root_file(dfd, STATE_FILE, limit=1 << 20)
		except FileNotFoundError:
			return {}
		except OSError as e:
			raise Refused(f"{os.path.join(FS_ROOT, *STATE_DIR, STATE_FILE)}: {e}") from e
		try:
			state = json.loads(data.decode("utf-8"))
		except ValueError:
			return {}
		return state if isinstance(state, dict) else {}
	finally:
		os.close(dfd)

def save_state(state):
	dfd = open_state_dir(True)
	try:
		data = json.dumps(state, indent=1, sort_keys=True).encode("utf-8")
		tmp = f".{STATE_FILE}.{secrets.token_hex(6)}"
		fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
		try:
			with os.fdopen(fd, "wb") as f:
				f.write(data)
				f.flush()
				os.fsync(f.fileno())
			os.rename(tmp, STATE_FILE, src_dir_fd=dfd, dst_dir_fd=dfd)
		except BaseException:
			try:
				os.unlink(tmp, dir_fd=dfd)
			except OSError:
				pass
			raise
		os.fsync(dfd)
	finally:
		os.close(dfd)

def next_state(state, files):
	# What is remembered about the staged next key; started afresh when the
	# file holds another key than the one remembered. A key that a way back
	# made the next one again keeps the first sighting of the switch to it
	# (its record stayed in DNS): it is in the way back's record from before
	# the files moved, and in the switch's record, also when the way back
	# stopped before it noted the new next key.
	nxt = state.get("next")
	if not isinstance(nxt, dict) or nxt.get("tlsa") != files.next.tlsa:
		nxt = {"tlsa": files.next.tlsa, "prepared": None, "first_seen": None, "ttl": None, "notice": False}
		for key in ("back", "switch"):
			rec = state.get(key)
			if isinstance(rec, dict) and rec.get("first_seen") and files.next.tlsa and rec.get("from" if key == "back" else "to") == files.next.tlsa:
				nxt.update(prepared=rec.get("prepared"), first_seen=rec["first_seen"], ttl=rec.get("ttl"))
				break
		state["next"] = nxt
	return nxt

def forget_sighting(state, tlsa):
	# The record of this key left DNS, or a name server lost it: its first
	# sighting counts no more, also where next_state takes it from.
	for key, field in (("next", "tlsa"), ("back", "from"), ("switch", "to")):
		rec = state.get(key)
		if isinstance(rec, dict) and rec.get(field) == tlsa:
			rec["first_seen"] = None

########################################################################
# DNS: the box's validating resolver and the authoritative name servers

def _resolver():
	import dns.resolver, dns.flags
	res = dns.resolver.Resolver(configure=False)
	res.nameservers = ["127.0.0.1"] # bind9, which validates DNSSEC (setup/system.sh)
	res.timeout = 5
	res.lifetime = 15
	res.use_edns(0, dns.flags.DO, 1232)
	res.flags = dns.flags.RD | dns.flags.AD
	return res

def dns_validated_lookup(qname):
	# ("validated" or "unvalidated", values, ttl), or ("absent", [], None)
	# when there is no TLSA record. Raises when the lookup fails.
	import dns.resolver, dns.flags
	try:
		answer = _resolver().resolve(qname, "TLSA", raise_on_no_answer=False)
	except dns.resolver.NXDOMAIN:
		return ("absent", [], None)
	if answer.rrset is None or len(answer.rrset) == 0:
		return ("absent", [], None)
	values = sorted(rd.to_text() for rd in answer.rrset)
	validated = bool(answer.response.flags & dns.flags.AD)
	return ("validated" if validated else "unvalidated", values, answer.rrset.ttl)

def dns_resolver_validates():
	# Whether the box's resolver validates DNSSEC: it sets the AD flag for
	# the root zone's SOA, which is signed. False when it does not; raises
	# when the lookup fails.
	import dns.flags
	answer = _resolver().resolve(".", "SOA")
	return bool(answer.response.flags & dns.flags.AD)

def dns_zone_has_ds(zone):
	# Whether the parent has DS records for the zone (DNSSEC is switched on
	# at the registrar). Raises when the lookup fails.
	import dns.resolver
	try:
		answer = _resolver().resolve(zone, "DS", raise_on_no_answer=False)
	except dns.resolver.NXDOMAIN:
		return False
	return answer.rrset is not None and len(answer.rrset) > 0

def dns_authoritative_servers(name):
	# (zone, [(name server, [addresses])]) of the zone that holds name, from
	# the box's resolver. Raises when they cannot be found.
	import dns.resolver
	res = _resolver()
	zone = dns.resolver.zone_for_name(name, resolver=res)
	servers = []
	for ns in sorted({rd.target.to_text() for rd in res.resolve(zone, "NS")}):
		addresses = []
		for rdtype in ("A", "AAAA"):
			try:
				answer = res.resolve(ns, rdtype, raise_on_no_answer=False)
			except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
				continue
			if answer.rrset is not None:
				addresses.extend(rd.address for rd in answer.rrset)
		servers.append((ns.rstrip("."), addresses))
	return zone.to_text().rstrip("."), servers

def dns_ask(address, qname, rdtype="TLSA", timeout=5):
	# The authoritative answer of one name server at address, asked
	# directly (not through a cache): {"values": [...], "ttl": n} or
	# {"error": reason}. UDP, and TCP when the answer is truncated or UDP
	# gets none. A CNAME at qname (External DNS setups use one) is followed
	# within the answer; when its target is not in it, the same server is
	# asked for the target once, and an error names the alias when it does
	# not answer for it. "via" is the name that holds the records then.
	r = _dns_ask_once(address, qname, rdtype, timeout)
	if "alias" not in r:
		return r
	again = _dns_ask_once(address, r["alias"], rdtype, timeout)
	if "values" in again:
		return {"values": again["values"], "ttl": max(again["ttl"] or 0, r["alias_ttl"]), "via": again.get("via") or r["alias"].rstrip(".")}
	why = again.get("error") or f"it is an alias (CNAME) of {again['alias']} too"
	# The target may be in another provider's zone: check_dns asks the name
	# servers of that zone (alias, alias_ttl).
	return {"error": f"{qname} is an alias (CNAME) of {r['alias']}, which this name server does not answer for ({why})",
		"alias": r["alias"], "alias_ttl": r["alias_ttl"]}

def _dns_ask_once(address, qname, rdtype, timeout):
	# One query of dns_ask: its result, or {"alias": target, "alias_ttl": n}
	# when the answer leads through CNAMEs to a name it has no records of.
	import dns.message, dns.query, dns.flags, dns.rcode, dns.rdatatype, dns.name, dns.exception
	query = dns.message.make_query(qname, rdtype, use_edns=0, payload=1232)
	query.flags &= ~dns.flags.RD
	try:
		try:
			response = dns.query.udp(query, address, timeout=timeout)
			if response.flags & dns.flags.TC:
				response = dns.query.tcp(query, address, timeout=timeout)
		except (dns.exception.DNSException, OSError, EOFError):
			response = dns.query.tcp(query, address, timeout=timeout)
	except (dns.exception.DNSException, OSError, EOFError) as e:
		# (EOFError: the server closed the TCP connection without an answer.)
		return {"error": f"no answer ({type(e).__name__})"}
	if not response.flags & dns.flags.AA:
		return {"error": "the answer is not authoritative"}
	rcode = response.rcode()
	if rcode == dns.rcode.NXDOMAIN:
		return {"values": [], "ttl": None}
	if rcode != dns.rcode.NOERROR:
		return {"error": dns.rcode.to_text(rcode)}
	name, want_type = dns.name.from_text(qname), dns.rdatatype.from_text(rdtype)
	alias_ttls = []
	for _hop in range(8):
		found = alias = None
		for rrset in response.answer:
			if rrset.name == name and rrset.rdtype == want_type:
				found = rrset
			elif rrset.name == name and rrset.rdtype == dns.rdatatype.CNAME:
				alias = rrset
		if found is not None:
			# A sender keeps the records for their TTL and the alias for its
			# own; the longer one counts.
			r = {"values": sorted(rd.to_text() for rd in found), "ttl": max([found.ttl] + alias_ttls)}
			if alias_ttls:
				r["via"] = name.to_text().rstrip(".")
			return r
		if alias is None:
			break
		alias_ttls.append(alias.ttl)
		name = alias[0].target
	if not alias_ttls:
		return {"values": [], "ttl": None}
	return {"alias": name.to_text(), "alias_ttl": max(alias_ttls)}

def tlsa_qname(env):
	return "_25._tcp." + env["PRIMARY_HOSTNAME"]

def ask_server(address, qname):
	# dns_ask, where whatever goes wrong with one server's answer counts as
	# no answer of this server and does not end the command.
	try:
		return dns_ask(address, qname)
	except Exception as e:
		return {"error": f"no usable answer ({type(e).__name__}: {e})"}

def check_dns(env, next_tlsa):
	# What DNS says about the next key's record now: the box's validating
	# resolver, and each authoritative name server asked directly.
	qname = tlsa_qname(env)
	r = {"qname": qname, "dnssec": None, "dnssec_error": None, "zone": None, "servers": [], "servers_error": None,
		"all_serve": False, "some_lack": False, "ttl": None, "own_dns": False}
	try:
		r["dnssec"], r["resolver_values"], _ttl = dns_validated_lookup(qname)
	except Exception as e:
		r["dnssec_error"] = f"the lookup of {qname} failed ({type(e).__name__}: {e})"
	try:
		r["zone"], servers = dns_authoritative_servers(env["PRIMARY_HOSTNAME"])
	except Exception as e:
		r["servers_error"] = f"the name servers of {env['PRIMARY_HOSTNAME']} cannot be found ({type(e).__name__}: {e})"
		servers = []
	box_addresses = {env.get("PUBLIC_IP"), env.get("PUBLIC_IPV6")} - {None, ""}
	ttls = []
	targets = {}  # an alias's target in another zone: the answers of its name servers

	def ask_target(target):
		# The records of the target of an alias, from the authoritative name
		# servers of its own zone (each server's answers, as above). The
		# target may be an alias into another zone again, which is followed
		# the same way: each name once, eight at most.
		if target not in targets:
			if len(targets) >= 8:
				return f"the alias leads through too many names (up to {target.rstrip('.')})"
			targets[target] = f"the aliases lead back to {target.rstrip('.')}"
			try:
				_zone, target_servers = dns_authoritative_servers(target.rstrip("."))
				answers = [(f"{ns} (for {target.rstrip('.')})", [(a, ask_server(a, target)) for a in addresses]) for ns, addresses in target_servers]
				targets[target] = [(name, [(addr, through_alias(a) if "alias" in a else a) for addr, a in got]) for name, got in answers]
			except Exception as e:
				targets[target] = f"the name servers of {target.rstrip('.')} cannot be found ({type(e).__name__}: {e})"
		return targets[target]

	def through_alias(answer):
		# A server's answer that is an alias to a name it does not answer
		# for: the records as the target's own name servers give them (only
		# a record that all of them have), or an error.
		t = ask_target(answer["alias"])
		if isinstance(t, str):
			return {"error": t}
		answered = [a for _ns, answers in t for _addr, a in answers if "values" in a]
		if not answered:
			why = sorted({a["error"] for _ns, answers in t for _addr, a in answers})
			return {"error": f"no name server of {answer['alias'].rstrip('.')} answers with its records" + (f" ({'; '.join(why)})" if why else "")}
		common = set(answered[0]["values"]).intersection(*(set(a["values"]) for a in answered[1:]))
		return {"values": sorted(common), "ttl": max([answer["alias_ttl"]] + [a["ttl"] or 0 for a in answered]),
			"via": next((a["via"] for a in answered if a.get("via")), answer["alias"].rstrip("."))}

	for ns, addresses in servers:
		answers = [(address, ask_server(address, qname)) for address in addresses]
		answers = [(address, through_alias(a) if "alias" in a else a) for address, a in answers]
		# A name server counts as serving the record when it answered at one
		# address at least and every address that answered has it. An
		# address that does not answer (an IPv6 address the box cannot
		# reach) does not count against it; one that answers without it
		# does.
		answered = [a for _, a in answers if "values" in a]
		lacks = any(next_tlsa not in a["values"] for a in answered)
		serves = bool(answered) and next_tlsa is not None and not lacks
		ttls.extend(a["ttl"] for a in answered if a.get("ttl"))
		if box_addresses & set(addresses):
			r["own_dns"] = True
		r["servers"].append({"name": ns, "answers": answers, "serves": serves, "lacks": lacks})
	# The target's name servers are listed too (they decide).
	for target, t in targets.items():
		if isinstance(t, str):
			continue
		for name, answers in t:
			answered = [a for _addr, a in answers if "values" in a]
			lacks = any(next_tlsa not in a["values"] for a in answered)
			ttls.extend(a["ttl"] for a in answered if a.get("ttl"))
			r["servers"].append({"name": name, "answers": answers, "serves": bool(answered) and next_tlsa is not None and not lacks, "lacks": lacks})
	r["all_serve"] = bool(r["servers"]) and all(s["serves"] for s in r["servers"])
	r["some_lack"] = any(s["lacks"] for s in r["servers"])
	r["authoritative_values"] = sorted({v for s in r["servers"] for _a, a in s["answers"] for v in a.get("values", [])})
	# A TLSA RRset without the AD flag is only proof that no sender uses it
	# when the resolver validates at all, or when the zone has no DS record.
	r["resolver_validates"] = r["zone_has_ds"] = None
	r["validates_error"] = False
	if r["dnssec"] == "unvalidated":
		try:
			r["resolver_validates"] = dns_resolver_validates()
		except Exception:
			r["validates_error"] = True
		if not r["resolver_validates"] and r["zone"]:
			try:
				r["zone_has_ds"] = dns_zone_has_ds(r["zone"])
			except Exception:
				pass
	r["ttl"] = max(ttls) if ttls else None
	return r

def dns_readiness(env, state, files, record):
	# Whether the next key's record is out long enough for the switch, and
	# why (a dict). With record, the first sighting on all name servers is
	# remembered in state (the caller saves it), and forgotten when a name
	# server no longer serves the record (the wait starts again).
	nxt = next_state(state, files)
	dns = check_dns(env, files.next.tlsa)
	t = now()
	if dns["ttl"]:
		nxt["ttl"] = max(nxt.get("ttl") or 0, dns["ttl"])
	ttl = nxt.get("ttl") or DEFAULT_TTL
	event = None
	if dns["all_serve"] and not nxt.get("first_seen"):
		if record:
			nxt["first_seen"] = t
		event = "seen"
	elif dns["some_lack"] and nxt.get("first_seen"):
		# A name server answers without the record (a zone that went back,
		# a provider that lost it): senders may cache that RRset again, so
		# the wait starts again. One that does not answer at all only
		# holds the switch back.
		if record:
			nxt["notice"] = False
			forget_sighting(state, files.next.tlsa)
		event = "lost"
	first_seen = nxt.get("first_seen") or (t if event == "seen" else None)
	earliest = first_seen + 2 * ttl if first_seen else None
	r = {"dns": dns, "ttl": ttl, "first_seen": first_seen, "earliest": earliest, "event": event}
	# Without the AD flag the shortcut (nothing to wait for) needs proof that
	# no sender uses the records: a resolver that validates, or no DS record
	# for the zone. Without that proof, or when the lookup failed, the full
	# wait applies, which is safe whether senders check DANE or not; what
	# could not be told is kept as a note.
	note = None
	if dns["dnssec_error"]:
		note = f"{dns['dnssec_error']}; whether senders check DANE for the box cannot be told, so the full wait applies."
	elif dns["dnssec"] == "unvalidated" and dns["resolver_validates"]:
		r.update(ready=True, no_dane=True, why="No sending server checks DANE for the box: its TLSA records are not DNSSEC-validated "
			+ "(the box's resolver validates, and answers them without the AD flag), so there is nothing to wait for.")
		return r
	elif dns["dnssec"] == "unvalidated" and dns["zone_has_ds"] is False:
		r.update(ready=True, no_dane=True, why=f"No sending server checks DANE for the box: the zone {dns['zone']} has no DS record "
			+ "(DNSSEC is not switched on at the registrar), so there is nothing to wait for.")
		return r
	elif dns["dnssec"] == "unvalidated":
		note = ("The box's resolver answers the TLSA records without the AD flag, but "
			+ ("the check whether it validates DNSSEC failed" if dns.get("validates_error") else "it does not validate DNSSEC (no AD flag for the root zone either)")
			+ (f", and the zone {dns['zone']} has DS records" if dns["zone_has_ds"] else f", and whether the zone {dns['zone']} has DS records cannot be found out")
			+ ": whether senders check DANE for the box cannot be told, so the full wait applies.")
	elif dns["dnssec"] == "absent" and not dns["authoritative_values"] and not dns["servers_error"]:
		r.update(ready=True, no_dane=True, why="No sending server checks DANE for the box: there is no TLSA record in DNS "
			+ "(neither through the box's resolver nor at the name servers), so there is nothing to wait for.")
		return r
	r["note"] = note
	if dns["servers_error"]:
		r.update(ready=False, why=dns["servers_error"] + ".")
	elif not dns["all_serve"]:
		missing = [s["name"] for s in dns["servers"] if not s["serves"]]
		r.update(ready=False, why=f"Not every authoritative name server of {dns['zone']} serves the record of the next key (not confirmed: {', '.join(missing) or 'none found'}).")
	elif t < earliest:
		r.update(ready=False, why=f"The record of the next key has been served by all name servers since {when(first_seen)}; senders may keep the old records for {hours(ttl)} (the TTL), so the switch waits twice that, until {when(earliest)}.")
	else:
		r.update(ready=True, why=f"The record of the next key has been served by all name servers since {when(first_seen)}, more than twice its TTL ({hours(ttl)}).")
	if note:
		r["why"] = note + " " + r["why"]
	return r

def dns_report(env, readiness, files):
	dns = readiness["dns"]
	lines = []
	if dns["dnssec_error"]:
		lines.append(f"  DNSSEC: {dns['dnssec_error']}")
	else:
		lines.append("  DNSSEC: " + {"validated": "the TLSA records are validated (senders that check DANE use them)",
			"unvalidated": "the box's resolver answers the TLSA records without the AD flag"
				+ ("; it validates (the root zone has it), so they are not validated" if dns.get("resolver_validates")
					else ("; the check whether it validates failed" if dns.get("validates_error") else "; it does not validate")
					+ ", the zone has " + {True: "DS records", False: "no DS record", None: "DS records or not (lookup failed)"}[dns.get("zone_has_ds")]),
			"absent": "there is no TLSA record in DNS"}[dns["dnssec"]] + f", {dns['qname']}")
	if dns["servers_error"]:
		lines.append(f"  Name servers: {dns['servers_error']}")
	else:
		lines.append(f"  Authoritative name servers of {dns['zone']}, asked directly for {dns['qname']}:")
		for s in dns["servers"]:
			if not s["answers"]:
				lines.append(f"    {s['name']}: no address")
			for address, a in s["answers"]:
				if "error" in a:
					lines.append(f"    {s['name']} ({address}): {a['error']}")
				else:
					values = "; ".join(mark(v, files) for v in a["values"]) or "no TLSA record"
					lines.append(f"    {s['name']} ({address}): " + (f"an alias of {a['via']}: " if a.get("via") else "") + values + (f", TTL {a['ttl']}" if a["ttl"] else ""))
	return lines

def mark(value, files):
	for kf, label in ((files.current, "current"), (files.next, "next"), (files.prev, "previous")):
		if kf.tlsa == value:
			return f"{value} ({label})"
	if files.cert_tlsa == value:
		return f"{value} (the certificate's)"
	return value

def records_to_publish(env, value, dns):
	# The records to add by hand. A name that is an alias (CNAME) cannot
	# have records of its own: they belong at the name it leads to.
	via = sorted({a["via"] for s in dns["servers"] for _addr, a in s["answers"] if a.get("via")})
	lines = [f"{owner}. TLSA {value}" for owner in via or [tlsa_qname(env)]]
	lines.append(f"_443._tcp.{env['PRIMARY_HOSTNAME']}. TLSA {value}")
	if via:
		lines.append(f"({tlsa_qname(env)} is an alias of {', '.join(via)}, so its record belongs there. _443._tcp was not looked up: if it is an alias too, its record belongs at that alias's target.)")
	return lines

########################################################################
# Certificates for a key

def check_cert(domain, data, renew_within=0):
	# check_certificate (the names, the chain, the dates) of a certificate
	# file's bytes, on a private copy outside ssl/. With renew_within, a
	# certificate that runs out within that many days is "expiring soon",
	# as the nightly renewal counts it.
	with tempfile.TemporaryDirectory(prefix="mailinabox-tls-key-") as d:
		fn = os.path.join(d, "cert.pem")
		with open(fn, "wb") as f:
			f.write(data)
		return sslc.check_certificate(domain, fn, None, warn_if_expiring_soon=renew_within)

def days_left(cert):
	return (cert.not_valid_after_utc - datetime.datetime.now(datetime.timezone.utc)).total_seconds() / 86400

def certificates_for(sd, tlsa):
	return [(rel, cert, data) for rel, cert, data in sd.certificates() if sslc.tlsa_record_value(cert.public_key()) == tlsa]

def valid_certificate(certs, domain, ca_signed, renew_within=0):
	# The first of certs that is valid for domain now (CA-signed with its
	# chain, or self-signed); with renew_within, one that the nightly
	# renewal would not renew yet. None when there is none.
	for rel, cert, data in sorted(certs, key=lambda c: c[1].not_valid_after_utc, reverse=True):
		if days_left(cert) <= 0:
			continue
		status = check_cert(domain, data, renew_within)[0]
		if (ca_signed and status == "OK") or (not ca_signed and status == "SELF-SIGNED"):
			return rel
	return None

def install_certificate(sd, data):
	# A certificate with its chain (bytes) into ssl/, under the name that
	# install_cert_copy_file gives it.
	cert = parse_certificate(data)
	name = sslc.certificate_file_name(cert)
	sd.write_file(name, data, 0o644, replace=True)
	return name

def make_self_signed(env, sd, key):
	# A self-signed certificate for the box's name and key, as setup/ssl.sh
	# makes the first one (365 days, SHA-256), with the name also as a
	# Subject Alternative Name (and only there when it is too long for the
	# Common Name, B234).
	from cryptography import x509
	from cryptography.hazmat.primitives import hashes, serialization
	subject = sslc.csr_subject(env["PRIMARY_HOSTNAME"])
	start = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
	cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
		.public_key(key.public_key()).serial_number(x509.random_serial_number())
		.not_valid_before(start).not_valid_after(start + datetime.timedelta(days=365))
		.add_extension(x509.SubjectAlternativeName([x509.DNSName(env["PRIMARY_HOSTNAME"])]), critical=False)
		.sign(key, hashes.SHA256()))
	return install_certificate(sd, cert.public_bytes(serialization.Encoding.PEM))

def names_with_ca_certificates(env):
	# The domains whose certificate in use now is CA-signed, from the scan
	# of the certificates (get_ssl_certificates, by path).
	from web_update import get_web_domains
	in_use = sslc.get_ssl_certificates(env)
	names = set()
	for domain in get_web_domains(env):
		c = sslc.get_domain_ssl_files(domain, in_use, env, use_main_cert=False, allow_missing_cert=True)
		if c and not is_self_signed(c["certificate_object"]):
			names.add(domain)
	return names, in_use

def plan_certificates(env, sd, files, key_tlsa):
	# What the switch needs for the certificates of the next key. A dict:
	# self_signed (the box's name has a self-signed certificate now),
	# primary_ok (a certificate of the next key that the switch can use for
	# the box's name is there), have/request/cant (other names).
	primary = env["PRIMARY_HOSTNAME"]
	if files.cert is None:
		raise Refused(f"The current certificate cannot be read: {files.cert_error}.")
	certs = certificates_for(sd, key_tlsa)
	plan = {"certs": certs, "self_signed": is_self_signed(files.cert), "have": set(), "request": set(), "cant": {}}
	if plan["self_signed"]:
		plan["primary_ok"] = valid_certificate(certs, primary, ca_signed=False) or valid_certificate(certs, primary, ca_signed=True)
		return plan
	sd.require_still_there()
	names, _in_use = names_with_ca_certificates(env)
	names.add(primary)
	for domain in sorted(names):
		# Not requested again when the nightly renewal would not renew it
		# either (a second run after a partial failure asks the CA for
		# nothing twice).
		if valid_certificate(certs, domain, ca_signed=True, renew_within=sslc.RENEW_WITHIN_DAYS):
			plan["have"].add(domain)
	ok, cant = sslc.get_provisionable_domains(env, names - plan["have"])
	plan["request"], plan["cant"] = ok, cant
	plan["primary_ok"] = valid_certificate(certs, primary, ca_signed=True)
	return plan

ME = "management/tls_key.py" # run from the Mail-in-a-Box directory

def by_hand_instructions(env, reason):
	me = ME
	return [
		f"The box's name {env['PRIMARY_HOSTNAME']} has a certificate from a CA, but the box cannot request one for the next key itself: {reason}",
		"Nothing was changed. Supply a certificate for the next key by hand, then run the switch again:",
		f"  1. sudo {me} csr > next.csr",
		"     (a request with the next key for the names of the current certificate; more names as arguments)",
		"  2. Have the CA sign it. Put the certificate and then its chain into one PEM file.",
		f"  3. sudo {me} install-cert FILE",
		"     (checks that the certificate is for the next key and valid, and puts it into ssl/)",
		"The control panel's installation cannot be used for this: it checks certificates against the current key.",
	]

########################################################################
# The ports

def probe(port, starttls, server_name):
	# The TLSA value of the public key that the port presents, or raises.
	# The certificate is not verified here: the point is which key the
	# service presents, compared with the key it must have.
	import socket, ssl, smtplib
	from cryptography.x509 import load_der_x509_certificate
	context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
	context.check_hostname = False
	context.verify_mode = ssl.CERT_NONE
	if starttls:
		with smtplib.SMTP(PROBE_HOST, port, timeout=15) as smtp:
			smtp.ehlo()
			smtp.starttls(context=context)
			der = smtp.sock.getpeercert(binary_form=True)
	else:
		with socket.create_connection((PROBE_HOST, port), timeout=15) as raw:
			with context.wrap_socket(raw, server_hostname=server_name) as tls:
				der = tls.getpeercert(binary_form=True)
	return sslc.tlsa_record_value(load_der_x509_certificate(der).public_key())

def check_ports(env, expected_tlsa, files):
	# [(port, ok, what it presents)] for the ports of PORTS, each tried a few
	# times (the services were just restarted).
	results = []
	for port, starttls in PORTS:
		got = None
		for attempt in range(PROBE_TRIES):
			try:
				got = probe(port, starttls, env["PRIMARY_HOSTNAME"])
			except Exception as e:
				got = f"no TLS ({type(e).__name__}: {e})"
			if got == expected_tlsa:
				break
			if attempt < PROBE_TRIES - 1:
				sleep(PROBE_PAUSE)
		results.append((port, got == expected_tlsa, mark(got, files) if got.startswith("3 1 1 ") else got))
	return results

def way_back(env):
	return [f"To go back to the previous key: sudo {ME} back (the key you switched to becomes the staged next key again; its record stays in DNS, so a later switch needs no new wait)."]

########################################################################
# Commands

def lock():
	# The provisioning's lock, held until the end: the nightly provisioning
	# and this tool never run at the same time.
	from exclusiveprocess import Lock
	Lock(name=sslc.PROVISIONING_LOCK_NAME, die=True).forever()

def cmd_status(env, args):
	sd = SslDir(env)
	try:
		files = Files(sd)
		state = load_state(create=False)
		out(f"TLS key of {env['PRIMARY_HOSTNAME']} ({sd.path})", "")
		out(f"  current: {files.current.describe()}")
		if files.cert_error:
			out(f"  certificate: {files.cert_error}")
		else:
			match = "matches the current key" if files.cert_tlsa == files.current.tlsa else ("is for the next key" if files.cert_tlsa == files.next.tlsa else "does NOT match the current key")
			out(f"  certificate: {files.cert_rel}, {'self-signed' if is_self_signed(files.cert) else 'from a CA'}, until {files.cert.not_valid_after_utc.strftime('%Y-%m-%d')}, {match}")
		out(f"  next:    {files.next.describe()}")
		out(f"  previous: {files.prev.describe()}" + (" (the current key: a switch stopped after its first step)" if files.prev_is_current() else ""))
		out("")
		remembered(state, files)
		out("")
		if files.next.present and files.next.usable() and files.next.tlsa != files.current.tlsa and not files.prev_is_current():
			readiness = dns_readiness(env, state, files, record=True)
			if readiness["event"]:
				save_state(state)
			out("DNS:", *dns_report(env, readiness, files))
			out("", "Switch:")
			if readiness["earliest"]:
				out(f"  earliest switch: {when(readiness['earliest'])}")
			out(f"  {readiness['why']}")
			try:
				plan = plan_certificates(env, sd, files, files.next.tlsa)
				for rel, cert, _data in plan["certs"]:
					names, _cn = sslc.get_certificate_domains(cert)
					out(f"  certificate of the next key: {rel} ({', '.join(sorted(names))}), {'self-signed' if is_self_signed(cert) else 'from a CA'}, until {cert.not_valid_after_utc.strftime('%Y-%m-%d')}")
				for line in describe_plan(env, plan):
					out("  " + line)
			except Refused as e:
				out(f"  {e}")
			out(f"  {switch_verdict(env, files, state, readiness)}")
			if back_unfinished(files, state):
				out("  A return to the previous key (back) has not been finished. " + BACK_OPTIONS[back_progress(files, state)])
		else:
			for line in what_switch_does(env, files, state):
				out(line)
		if files.prev.present or state.get("switch"):
			out("", "Ports (which key they present now):")
			expected = files.current.tlsa
			for port, ok, got in check_ports(env, expected, files):
				out(f"  {port}: {'the current key' if ok else 'NOT the current key: ' + got}")
		return 0
	finally:
		sd.close()

def remembered(state, files=None):
	nxt, sw, prev, bk, ab = (state.get(k) for k in ("next", "switch", "prev", "back", "abort"))
	out("Remembered (" + os.path.join(FS_ROOT, *STATE_DIR) + "):")
	if not (nxt or sw or prev or bk or ab):
		out("  nothing")
	if isinstance(nxt, dict):
		out(f"  next key {nxt.get('tlsa')}: made {when(nxt['prepared']) if nxt.get('prepared') else 'not by this tool'}, "
			+ (f"first served by all name servers {when(nxt['first_seen'])}" if nxt.get("first_seen") else "not yet seen on all name servers")
			+ (f", TTL {nxt['ttl']}" if nxt.get("ttl") else ""))
	if isinstance(sw, dict):
		out(f"  switch from {sw.get('from')} to {sw.get('to')}: started {when(sw['started']) if sw.get('started') else '?'}, "
			+ (f"keys switched {when(sw['files'])}" if sw.get("files") else "keys not yet switched") + ", "
			+ (f"done {when(sw['done'])}" if sw.get("done") else "not finished") + ", "
			+ {"ok": "the ports present the new key", "failed": "a port presented another key"}.get(sw.get("proof"), "ports not checked"))
	if isinstance(prev, dict):
		out(f"  previous key {prev.get('tlsa')}: kept since {when(prev['since']) if prev.get('since') else '?'}")
	if isinstance(bk, dict):
		out(f"  way back from {bk.get('from')} to {bk.get('to')}: started {when(bk['started']) if bk.get('started') else '?'}, "
			+ (f"keys moved {when(bk['files'])}" if bk.get("files") else ("keys moved (it stopped before it noted that)" if files is not None and back_progress(files, state) == "moved" else "keys not yet moved")) + ", "
			+ (f"done {when(bk['done'])}" if bk.get("done") else "not finished") + ", "
			+ {"ok": "the ports present the previous key", "failed": "not every step went through"}.get(bk.get("proof"), "ports not checked"))

	if isinstance(ab, dict):
		out(f"  abort of the next key {ab.get('tlsa')}: started {when(ab['started']) if ab.get('started') else '?'}, not finished")

def describe_plan(env, plan):
	primary = env["PRIMARY_HOSTNAME"]
	lines = []
	if plan["self_signed"]:
		lines.append(f"The box's name has a self-signed certificate: " + ("one for the next key is there." if plan["primary_ok"] else "the switch makes one for the next key."))
		return lines
	if plan["have"]:
		lines.append("Certificates for the next key are there for: " + ", ".join(sorted(plan["have"])))
	if plan["request"]:
		lines.append("The switch requests certificates for the next key for: " + ", ".join(sorted(plan["request"])))
	if primary in plan["cant"] and not plan["primary_ok"]:
		lines.append(f"The box cannot request a certificate for {primary}: {plan['cant'][primary]} The switch refuses until one is supplied (tls_key.py csr, install-cert).")
	others = {d: why for d, why in plan["cant"].items() if d != primary}
	if others:
		lines.append("Names that keep their certificate of the current key (through the previous key file after the switch): "
			+ "; ".join(f"{d}: {why}" for d, why in sorted(others.items())))
	return lines

def switch_verdict(env, files, state, readiness):
	if isinstance(state.get("abort"), dict):
		return "The switch would refuse: " + ABORT_UNFINISHED
	if files.cert_error:
		return f"The switch would refuse: {files.cert_error}."
	if files.cert_tlsa != files.current.tlsa and not link_left_behind(files, state):
		return "The switch would refuse: the current certificate does not match the current key."
	if not readiness["ready"]:
		return "The switch would refuse now (switch --no-wait would not wait, at the risk it names)."
	return "The switch may run now: tls_key.py switch."

def link_left_behind(files, state):
	# A way back that stopped after it moved the key and before the link: the
	# link still leads to the next key's certificate. Both back and switch
	# make the pair match again.
	return back_progress(files, state) == "moved" and files.cert_tlsa == files.next.tlsa

def what_switch_does(env, files, state):
	if isinstance(state.get("abort"), dict):
		return ["Switch: refuses: " + ABORT_UNFINISHED]
	if back_unfinished(files, state):
		return ["Switch: a return to the previous key (back) has not been finished. " + BACK_OPTIONS[back_progress(files, state)]]
	if files.prev_is_current():
		return ["Switch: a switch stopped after its first step (the previous key file holds the current key). Run switch to go on, or abort."]
	if files.next.present and not files.next.usable():
		return [f"Switch: refuses: {NEXT_FILE} is not used: {files.next.error}"]
	if files.next.present and files.next.tlsa == files.current.tlsa:
		return [f"Switch: refuses: {NEXT_FILE} is the current key."]
	if files.cert_tlsa is not None and files.current.tlsa is not None and files.cert_tlsa != files.current.tlsa:
		return ["Switch: the current certificate does not match the current key: the keys were switched, but the link still leads to a certificate of another key. Run switch to repair it."]
	if switch_unfinished(files, state):
		return ["Switch: a switch has not been finished (its ports were not shown to present the new key). Run switch to finish it."]
	if not files.next.present:
		return ["Switch: no next key is staged; nothing to switch. tls_key.py prepare makes one."]
	return []

def back_progress(files, state):
	# How far a way back (tls_key.py back) that has not been finished got:
	# "moved" (the previous key is the current one again; the link, the
	# services or the ports are left), "nothing moved" (started, the files
	# as before: at most the hard link of the current key as the next one),
	# or None.
	bk = state.get("back") if isinstance(state.get("back"), dict) else None
	if not bk or bk.get("proof") == "ok":
		return None
	if files.current.tlsa == bk.get("to") and not files.prev.present:
		return "moved"
	if files.current.tlsa == bk.get("from"):
		return "nothing moved"
	return None

def back_unfinished(files, state):
	return back_progress(files, state) is not None

BACK_OPTIONS = {
	# What may follow a way back that stopped, by how far it got.
	"moved": f"Run back again (it goes on where it stopped), or {ME} switch to switch to the next key again.",
	"nothing moved": f"Run back again (it goes on where it stopped), or {ME} abort to drop it.",
}

ABORT_UNFINISHED = f"an abort of the next key has not been finished. Run {ME} abort again (it goes on where it stopped)."

def refuse_if_abort_unfinished(state):
	if isinstance(state.get("abort"), dict):
		raise Refused(ABORT_UNFINISHED[0].upper() + ABORT_UNFINISHED[1:])

def switch_unfinished(files, state):
	# A switch that stopped: after its first step (the hard link), with the
	# key moved and the link not, or with the keys moved and the ports not
	# shown to present the new key. Not one that was undone by hand (the
	# current key is not the one it switched to). Also a way back that
	# stopped (back_unfinished).
	sw = state.get("switch") if isinstance(state.get("switch"), dict) else None
	if back_unfinished(files, state):
		return True
	if files.prev_is_current():
		return True
	if files.cert_tlsa and files.current.tlsa and files.cert_tlsa != files.current.tlsa:
		return True
	return bool(sw and sw.get("proof") != "ok" and sw.get("to") and sw.get("to") == files.current.tlsa)

def refuse_if_back_unfinished(files, state, allow=()):
	# A way back that stopped: only back and what BACK_OPTIONS names.
	progress = back_progress(files, state)
	if progress and progress not in allow:
		raise Refused(f"A return to the previous key ({ME} back) has not been finished. " + BACK_OPTIONS[progress])

def cmd_prepare(env, args):
	lock()
	sd = SslDir(env)
	try:
		state = load_state()
		files = Files(sd)
		refuse_if_abort_unfinished(state)
		refuse_if_back_unfinished(files, state)
		if files.prev_is_current():
			raise Refused("A switch stopped after its first step (the previous key file holds the current key). Run switch to finish it, or abort.")
		if files.prev.present and not files.prev.usable():
			raise Refused(f"{files.prev.path} is there but is not used ({files.prev.error}). Remove it by hand first.")
		if files.prev.present:
			raise Refused(f"A previous key is still kept ({files.prev.path}), for a way back after the last switch. The nightly step removes it once no certificate in use needs it and twice the TTL has passed; no new key can be staged until then.")
		if files.current.error or not files.current.present:
			raise Refused(f"The current key {files.current.path} cannot be used: {files.current.error or 'it does not exist'}.")
		made = False
		if files.next.present:
			if not files.next.usable():
				raise Refused(f"{files.next.path} is there but is not used, so its record would not be published: {files.next.error}. Remove or fix it first.")
			if files.next.tlsa == files.current.tlsa:
				raise Refused(f"{files.next.path} holds the current key. Remove it first (tls_key.py abort).")
			out(f"Using the next key that is there already: {describe_key(files.next.key.public_key())} ({files.next.path}).")
		else:
			from cryptography.hazmat.primitives.asymmetric import rsa
			from cryptography.hazmat.primitives import serialization
			key = rsa.generate_private_key(public_exponent=65537, key_size=NEW_KEY_BITS)
			pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
			try:
				sd.write_file(NEXT_FILE, pem, 0o600, replace=False)
			except FileExistsError:
				raise Refused(f"{files.next.path} appeared while the key was made; nothing was overwritten. Run prepare again.")
			made = True
			files = Files(sd)
			out(f"Made the next key: RSA {NEW_KEY_BITS} bits, {files.next.path} (root, 0600).")
		nxt = next_state(state, files)
		if made or not nxt.get("prepared"):
			nxt["prepared"] = now()
		save_state(state)
		out(f"Its TLSA record: {files.next.tlsa}")
		sd.require_still_there()
		from dns_update import do_dns_update
		result = do_dns_update(env)
		out(result.strip() or "The box's DNS zones already had the record.")
		readiness = dns_readiness(env, state, files, record=True)
		save_state(state)
		out("", *dns_report(env, readiness, files), "")
		dns = readiness["dns"]
		if readiness.get("no_dane"):
			out(readiness["why"], "The switch may run at any time: tls_key.py switch.")
			return 0
		if not dns["own_dns"] and dns["servers"]:
			out("The box's name is in a zone of another DNS provider (External DNS): the box cannot publish the record.",
				"Add these records at your DNS provider, next to the records of the current key (do not remove those):",
				*("  " + r for r in records_to_publish(env, files.next.tlsa, dns)))
		elif not dns["all_serve"]:
			out("Not every name server serves the record yet; secondary name servers get it with their next zone transfer.")
		out(f"The switch waits until all authoritative name servers have served the record for twice its TTL ({hours(readiness['ttl'])} now).",
			"tls_key.py status shows the earliest time; the nightly job says when it has come. Then run: tls_key.py switch")
		return 0
	finally:
		sd.close()

def cmd_abort(env, args):
	lock()
	sd = SslDir(env)
	try:
		state = load_state()
		files = Files(sd)
		refuse_if_back_unfinished(files, state, allow=("nothing moved",))
		if back_progress(files, state) == "nothing moved":
			# A way back that moved nothing: its hard link of the current key
			# as the next one goes, the previous key stays kept.
			if files.next.present and files.next.tlsa == files.current.tlsa:
				sd.unlink(NEXT_FILE)
				out(f"Removed {files.next.path} (the current key, from the way back that stopped).")
			state.pop("back", None)
			save_state(state)
			out("The return to the previous key is dropped; nothing had moved. The previous key stays kept.")
			return 0
		# An abort that stopped (its record in the state goes only once DNS
		# and nginx are updated) goes on, also when the file is gone already.
		# A next key put there since then is another one and stays.
		pending = state.get("abort") if isinstance(state.get("abort"), dict) else None
		if not pending and not files.next.present and not files.prev_is_current():
			if switch_unfinished(files, state):
				raise Refused(f"The keys have been switched already; abort works only before that. Run switch to finish, or {ME} back to go back.")
			raise Refused("No next key is staged; nothing to abort.")
		st = sd.lstat(NEXT_FILE)
		if st is not None and stat.S_ISDIR(st.st_mode):
			raise Refused(f"{files.next.path} is a directory; remove it by hand.")
		if not pending:
			pending = state["abort"] = {"tlsa": files.next.tlsa, "started": now()}
			save_state(state)
		elif files.next.present and files.next.tlsa != pending.get("tlsa"):
			out(f"The next key that is staged now is not the one of the abort that stopped; it stays: {files.next.path}.")
			st = None
		if files.prev_is_current():
			# The switch stopped after making the previous key a hard link of
			# the current one: undo that too.
			sd.unlink(PREV_FILE)
			out(f"Removed {files.prev.path} (it held the current key, from a switch that stopped).")
		if st is not None:
			# nginx first: its configuration may name this file, for names with
			# a newer certificate of the next key. Killed in between, an nginx
			# that is started then would not find the file, and stay down.
			from web_update import do_web_update
			sd.require_still_there()
			try:
				web_result = do_web_update(env, without_key_file=files.next.path).strip()
			except Exception as e:
				out(f"nginx's configuration was not updated ({describe_failure(e)}), so {files.next.path} stays for now.",
					f"Run {ME} abort again once the cause is fixed.")
				return 2
			if web_result:
				out(web_result)
			sd.unlink(NEXT_FILE)
			out(f"Removed {files.next.path}.")
		for k in ("next", "switch", "back"):
			state.pop(k, None)
		save_state(state)
		if not finish_abort(env, sd, state):
			return 2
		tlsa = pending.get("tlsa")
		if tlsa and tlsa in (files.current.tlsa, files.prev.tlsa):
			# prepare sends an administrator here who staged the current key.
			out("That file held a key that the box still uses: its certificates and its records in DNS stay.")
			return 0
		if tlsa and certificates_for(sd, tlsa):
			out("Certificates made for that key stay in ssl/ as files without a key; the box does not use them, and tools/ssl_cleanup moves them away after they expire.")
		if tlsa and not readiness_own_dns(env):
			out(f"With External DNS, remove the records of that key at your DNS provider: {tlsa}")
		return 0
	finally:
		sd.close()

def withdraw_key(env, sd):
	# DNS and nginx's configuration after a staged key file went: its record
	# goes, and names with a newer certificate of that key (from a switch or
	# install-cert), for which nginx's configuration names that key file, go
	# back to their certificate of the current key; without the file nginx
	# would refuse its next reload. Both are tried; what failed is returned.
	from dns_update import do_dns_update
	from web_update import do_web_update
	sd.require_still_there()
	results, problems = [], []
	for what, update in (("DNS", do_dns_update), ("nginx's configuration", do_web_update)):
		try:
			results.append(update(env).strip())
		except Exception as e:
			results.append("")
			problems.append(f"{what} was not updated ({describe_failure(e)})")
	return results, problems

def finish_abort(env, sd, state):
	# The updates of an abort, whose record goes when both went through.
	(dns_result, web_result), problems = withdraw_key(env, sd)
	if dns_result or not problems:
		out(dns_result or "DNS unchanged.")
	if web_result:
		out(web_result)
	start_stopped_nginx(problems)
	if problems:
		out(*(p + "." for p in problems), f"Run {ME} abort again once the cause is fixed; the nightly step tries again too.")
		return False
	state.pop("abort", None)
	save_state(state)
	return True

def readiness_own_dns(env):
	try:
		_zone, servers = dns_authoritative_servers(env["PRIMARY_HOSTNAME"])
	except Exception:
		return True
	box = {env.get("PUBLIC_IP"), env.get("PUBLIC_IPV6")} - {None, ""}
	return any(box & set(addresses) for _ns, addresses in servers)

def cmd_csr(env, args):
	from cryptography import x509
	from cryptography.hazmat.primitives import hashes, serialization
	sd = SslDir(env)
	try:
		files = Files(sd)
		# --previous: for the previous key while it is kept (for back).
		previous = "--previous" in args
		args = [a for a in args if a != "--previous"]
		if previous:
			if not files.prev.usable():
				raise Refused(f"No usable previous key: {files.prev.error or 'none is kept'}.")
			key = files.prev.key
		else:
			if not files.next.usable():
				raise Refused(f"No usable next key: {files.next.error or 'none is staged (tls_key.py prepare)'}.")
			key = files.next.key
		names = [env["PRIMARY_HOSTNAME"]]
		if files.cert is not None:
			cert_names, _cn = sslc.get_certificate_domains(files.cert)
			names += sorted(n for n in cert_names if n not in names)
		names += [n for n in args if n not in names]
		request = (x509.CertificateSigningRequestBuilder()
			.subject_name(sslc.csr_subject(names[0]))
			.add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
			.sign(key, hashes.SHA256()))
		sys.stdout.write(request.public_bytes(serialization.Encoding.PEM).decode("ascii"))
		return 0
	finally:
		sd.close()

def cmd_install_cert(env, args):
	if len(args) != 1:
		raise Refused("Usage: tls_key.py install-cert FILE (the certificate, then its chain, in PEM)")
	lock()
	with open(args[0], "rb") as f:
		data = f.read(CERT_FILE_LIMIT + 1)
	if len(data) > CERT_FILE_LIMIT:
		raise Refused(f"{args[0]} is larger than {CERT_FILE_LIMIT} bytes.")
	try:
		cert = parse_certificate(data)
	except ValueError as e:
		raise Refused(f"{args[0]}: {e}")
	if cert is None:
		raise Refused(f"{args[0]} does not start with a certificate.")
	sd = SslDir(env)
	try:
		state = load_state()
		files = Files(sd)
		cert_tlsa = sslc.tlsa_record_value(cert.public_key())
		# A certificate of the next key; after a switch that moved the key and
		# found no certificate for it, of the current key; or of the previous
		# key while it is kept (for back).
		for_current = cert_tlsa == files.current.tlsa and files.cert_tlsa != files.current.tlsa
		for_prev = files.prev.usable() and cert_tlsa == files.prev.tlsa and cert_tlsa != files.current.tlsa
		if not (for_current or for_prev):
			if not files.next.usable():
				raise Refused(f"No usable next key: {files.next.error or 'none is staged'}.")
			if cert_tlsa != files.next.tlsa:
				raise Refused("The certificate is not for the next key.")
		names, _cn = sslc.get_certificate_domains(cert)
		domain = env["PRIMARY_HOSTNAME"] if env["PRIMARY_HOSTNAME"] in names else sorted(names)[0]
		status, details = check_cert(domain, data)
		if status != "OK":
			raise Refused(f"The certificate is not valid for {domain}: {status}" + (f" {details}" if details else ""))
		name = install_certificate(sd, data)
		if for_current:
			again = "back" if back_unfinished(files, state) else "switch"
			out(f"Installed {os.path.join(sd.path, name)} for the current key ({', '.join(sorted(names))}). Run {again} again to link it.")
		elif for_prev:
			out(f"Installed {os.path.join(sd.path, name)} for the previous key ({', '.join(sorted(names))}). {ME} back uses it.")
		else:
			others = sorted(n for n in names if n != env["PRIMARY_HOSTNAME"])
			out(f"Installed {os.path.join(sd.path, name)} for the next key ({', '.join(sorted(names))})."
				+ (" The box's name uses it after the switch." if env["PRIMARY_HOSTNAME"] in names else "")
				+ (f" nginx serves it for {', '.join(others)} from its next configuration update on already (through {NEXT_FILE}), where it runs longer than the certificate in use." if others else ""))
		return 0
	finally:
		sd.close()

def cmd_switch(env, args):
	no_wait = "--no-wait" in args
	lock()
	sd = SslDir(env)
	try:
		state = load_state()
		files = Files(sd)
		refuse_if_abort_unfinished(state)
		# After a way back that moved the files, the key switched away from
		# is the staged next key: switching to it again is a switch.
		refuse_if_back_unfinished(files, state, allow=("moved",))
		if back_progress(files, state) == "moved":
			# What the way back notes once the files moved (it may have
			# stopped before): the key switched away from is staged again with
			# its first sighting, so no new wait.
			back_files_moved(state, state["back"], state.get("switch") if isinstance(state.get("switch"), dict) else {})
			save_state(state)
		sw = state.get("switch") if isinstance(state.get("switch"), dict) else None
		if sw and sw.get("to") != files.current.tlsa and isinstance(state.get("back"), dict) and state["back"].get("to") == files.current.tlsa:
			sw = None  # undone by a way back
		if files.next.present:
			return switch_before(env, sd, state, files, no_wait)
		# No next key: a switch that is under way or done.
		if sw and sw.get("proof") == "ok" and files.cert_tlsa == files.current.tlsa:
			out(f"The switch was done {when(sw['done'])}; no next key is staged. Nothing to do.")
			return 0
		if not (sw or files.prev.present) and files.cert_tlsa == files.current.tlsa:
			raise Refused("No next key is staged; nothing to switch. tls_key.py prepare makes one.")
		return switch_after(env, sd, state, files)
	finally:
		sd.close()

def switch_before(env, sd, state, files, no_wait):
	primary = env["PRIMARY_HOSTNAME"]
	# a. Preconditions.
	if not files.next.usable():
		raise Refused(f"{files.next.path} is not used: {files.next.error}.")
	if files.current.error or not files.current.present:
		raise Refused(f"The current key {files.current.path} cannot be used: {files.current.error or 'it does not exist'}.")
	if files.next.tlsa == files.current.tlsa:
		raise Refused(f"{files.next.path} is the current key; there is nothing to switch to.")
	if files.prev.present and not files.prev_is_current():
		raise Refused(f"A previous key is still kept ({files.prev.path}); a new switch waits until the nightly step has removed it.")
	if files.cert_error:
		raise Refused(f"The current certificate cannot be read: {files.cert_error}.")
	if files.cert_tlsa != files.current.tlsa and not link_left_behind(files, state):
		raise Refused(f"The current certificate ({files.cert_rel}) does not match the current key. Repair that first (management/ssl_certificates.py -q relinks the certificate of the key).")

	# b. DNS.
	if no_wait:
		out("--no-wait: the switch does not wait for the next key's DANE record and does not ask the name servers.",
			"A sending server that checks DANE and still has the box's old TLSA records cached (up to their TTL,",
			f"{hours(DEFAULT_TTL)} with the box's own DNS) defers its mail to the box until they expire: mail is",
			"delayed, and lost only if that takes longer than the sender keeps trying (usually five days).")
	else:
		readiness = dns_readiness(env, state, files, record=True)
		save_state(state)
		if not readiness["ready"]:
			raise Refused("Not yet: " + readiness["why"] + "\n" + "\n".join(dns_report(env, readiness, files)))
		out(readiness["why"])

	# c. Certificates for the next key, before the key moves.
	plan = plan_certificates(env, sd, files, files.next.tlsa)
	if plan["self_signed"]:
		if not plan["primary_ok"]:
			name = make_self_signed(env, sd, files.next.key)
			out(f"Made a self-signed certificate for the next key: {os.path.join(sd.path, name)}.")
		primary_rel = plan["primary_ok"] or valid_certificate(certificates_for(sd, files.next.tlsa), primary, ca_signed=False)
	else:
		if primary in plan["cant"] and not plan["primary_ok"]:
			raise Refused("\n".join(by_hand_instructions(env, plan["cant"][primary])))
		if plan["have"]:
			out("Certificates for the next key are there already for: " + ", ".join(sorted(plan["have"])) + " (not requested again).")
		failed, failed_groups = {}, []
		if plan["request"]:
			sd.require_still_there()
			key = files.next.key
			results = sslc.request_certificates(env, sslc.group_domains_for_certificates(plan["request"], env),
				lambda: key, lambda cert_file: install_into(sd, cert_file))
			for r in results:
				if r.get("result") == "installed":
					out("Got a certificate for the next key: " + ", ".join(r["domains"]))
				else:
					# certbot's log once per group (one request), with its names.
					failed_groups.append((r["domains"], " ".join(r["log"]).strip()))
					for d in r["domains"]:
						failed[d] = failed_groups[-1][1]
		primary_rel = valid_certificate(certificates_for(sd, files.next.tlsa), primary, ca_signed=True)
		if not primary_rel:
			raise Refused("There is no valid certificate for the next key for " + primary + ", so the key was not switched (nothing changed but the certificates that came)."
				+ (f" The CA's answer: {failed[primary]}" if primary in failed else ""))
		keep = [(", ".join(domains), why) for domains, why in failed_groups if primary not in domains]
		keep += [(d, why) for d, why in sorted(plan["cant"].items()) if d != primary]
		if keep:
			out("These names keep their certificate of the current key for now, through the previous key file after the switch; the nightly step requests new ones:",
				*(f"  {names}: {why}" for names, why in keep))

	# d. The switch of the files, through ssl/ (re-checked first).
	now_files = Files(sd)
	if now_files.next.tlsa != files.next.tlsa or now_files.current.tlsa != files.current.tlsa:
		raise Refused("The key files changed while the certificates were made; nothing was switched. Run switch again.")
	nxt = state.get("next") if isinstance(state.get("next"), dict) and state["next"].get("tlsa") == files.next.tlsa else {}
	state["switch"] = {"from": files.current.tlsa, "to": files.next.tlsa, "started": now(), "files": None, "done": None, "proof": None, "restarted": False,
		"ttl": nxt.get("ttl") or DEFAULT_TTL, "first_seen": nxt.get("first_seen"), "prepared": nxt.get("prepared")}
	# A way back that stopped after it moved the files is replaced by this
	# switch.
	state.pop("back", None)
	save_state(state)
	if not now_files.prev.present:
		sd.link(KEY_FILE, PREV_FILE)
	check = KeyFile(sd, PREV_FILE)
	if check.tlsa != files.current.tlsa:
		raise Refused(f"{check.path} is not the current key after linking it; nothing more was done. Run status.")
	sd.rename(NEXT_FILE, KEY_FILE)
	out(f"Switched the keys: {KEY_FILE} is the new key, {PREV_FILE} the previous one.")
	sd.replace_link(os.path.join(sd.path, primary_rel), LINK)
	state["switch"]["files"] = now()
	state["prev"] = {"tlsa": files.current.tlsa, "since": now(), "ttl": state["switch"]["ttl"], "notices": []}
	state.pop("next", None)
	save_state(state)
	return switch_after(env, sd, state, Files(sd))

def cmd_back(env, args):
	# Back to the previous key, while it is kept: the switch's steps the
	# other way round. The current key becomes the staged next key again
	# (its record stays in DNS, so a later switch needs no new wait), the
	# previous key the current one, the link leads to a valid certificate of
	# it at once; then the post-install step, the restarts and the ports.
	# Like switch, it can be run again after an interruption.
	lock()
	sd = SslDir(env)
	try:
		state = load_state()
		files = Files(sd)
		bk = state.get("back") if isinstance(state.get("back"), dict) else None
		done_text = "Back on the previous key. The key you switched to is the staged next key again; its record stays in DNS, so switch needs no new wait."
		undo = [f"To switch to the next key again: sudo {ME} switch."]
		sw = state.get("switch") if isinstance(state.get("switch"), dict) else {}
		if bk and bk.get("proof") != "ok" and files.current.tlsa == bk.get("to") and not files.prev.present:
			# The files moved already (also when it stopped before it noted
			# that): the state, the link, the services, the ports.
			back_files_moved(state, bk, sw)
			save_state(state)
			return apply_key_change(env, sd, state, bk, files, "the previous key", done_text, undo)
		if bk and bk.get("proof") == "ok" and files.current.tlsa == bk.get("to") and not files.prev.present:
			out(f"The return to the previous key was done {when(bk['done'])}. Nothing to do.")
			return 0
		if not files.prev.present:
			raise Refused("No previous key is kept; there is nothing to go back to.")
		if not files.prev.usable():
			raise Refused(f"{files.prev.path} cannot be used: {files.prev.error}.")
		if files.prev.tlsa == files.current.tlsa:
			raise Refused(f"{files.prev.path} holds the current key: a switch stopped after its first step. Run abort (or switch) instead.")
		if files.current.error or not files.current.present:
			raise Refused(f"The current key {files.current.path} cannot be used: {files.current.error or 'it does not exist'}.")
		if files.next.present and files.next.tlsa != files.current.tlsa:
			raise Refused(f"A next key is staged ({files.next.path}). Abort it first ({ME} abort): the way back makes the current key the next one again.")
		if "--no-wait" not in args:
			# The previous key's record must still be in DNS: with External
			# DNS it may have been removed early. A sender that checks DANE
			# and looks the records up now would not find the key the box is
			# about to present.
			dns = check_dns(env, files.prev.tlsa)
			senders_may_check = dns["dnssec"] == "validated" or bool(dns["dnssec_error"]) or (
				dns["dnssec"] == "unvalidated" and not dns["resolver_validates"] and dns["zone_has_ds"] is not False)
			lacking = [s["name"] for s in dns["servers"] if s["lacks"]]
			if senders_may_check and lacking:
				raise Refused(f"Name servers answer without the previous key's record ({files.prev.tlsa}): {', '.join(lacking)}. "
					+ "A sender that checks DANE and looks the records up now would not find the key the box would present. Nothing was changed. "
					+ "Add the record again (with External DNS at your DNS provider), wait until every name server has served it for its TTL "
					+ f"({hours(dns['ttl'] or DEFAULT_TTL)}; senders that looked the records up without it keep that answer so long, and back does not check this), and run back then; "
					+ f"or run {ME} back --no-wait, and senders that check DANE defer their mail until they see the record.\n"
					+ "\n".join(dns_report(env, {"dns": dns}, files)))
		certs = certificates_for(sd, files.prev.tlsa)
		rel = valid_certificate(certs, env["PRIMARY_HOSTNAME"], ca_signed=True)
		if rel is None:
			rel = valid_certificate(certs, env["PRIMARY_HOSTNAME"], ca_signed=False)
			made = rel is None and files.cert is not None and is_self_signed(files.cert)
			if made:
				# A box without a CA whose first certificate has run out (365
				# days): a new one, as the switch makes one for the next key.
				rel = make_self_signed(env, sd, files.prev.key)
				out(f"Made a self-signed certificate for the previous key: {os.path.join(sd.path, rel)}.")
			if rel is None:
				raise Refused(f"There is no valid certificate of the previous key for {env['PRIMARY_HOSTNAME']} in {sd.path} any more, so the box cannot go back to it. "
					+ f"Nothing was changed. Put one in place ({ME} csr --previous, have it signed, {ME} install-cert FILE) and run back again.")
			if files.cert is not None and not is_self_signed(files.cert) and "--accept-self-signed" not in args:
				# The box's certificate is from a CA now; a self-signed one
				# makes mail programs and browsers warn, and senders that
				# enforce MTA-STS defer their mail.
				raise Refused(f"Of the previous key only a self-signed certificate is left ({rel}); the box's certificate is from a CA now. "
					+ "Mail programs and browsers would warn, and senders that enforce MTA-STS would defer their mail. Nothing was changed. "
					+ f"Supply a certificate of the CA for the previous key ({ME} csr --previous, have it signed, {ME} install-cert FILE) and run back again, "
					+ f"or accept the self-signed one with {ME} back --accept-self-signed.")
			if not made:
				out(f"Of the previous key only a self-signed certificate is left; the box uses it: {rel}.")
		# The first sighting of the key switched to goes into the way back's
		# record before any file moves: if it stops after the rename, the
		# key is staged again without the state's note of it (next_state).
		kept = sw if sw.get("to") == files.current.tlsa else {}
		state["back"] = bk = {"from": files.current.tlsa, "to": files.prev.tlsa, "started": now(), "files": None, "done": None, "proof": None, "restarted": False,
			"first_seen": kept.get("first_seen"), "ttl": kept.get("ttl"), "prepared": kept.get("prepared")}
		save_state(state)
		if not files.next.present:
			sd.link(KEY_FILE, NEXT_FILE)
		check = KeyFile(sd, NEXT_FILE)
		if check.tlsa != files.current.tlsa:
			raise Refused(f"{check.path} is not the current key after linking it; nothing more was done. Run status.")
		sd.rename(PREV_FILE, KEY_FILE)
		sd.replace_link(os.path.join(sd.path, rel), LINK)
		out(f"Went back: {KEY_FILE} is the previous key again, {NEXT_FILE} the key you switched to; {LINK} leads to {rel}.")
		back_files_moved(state, bk, sw)
		save_state(state)
		return apply_key_change(env, sd, state, bk, Files(sd), "the previous key", done_text, undo)
	finally:
		sd.close()

def back_files_moved(state, bk, sw):
	# What is remembered once the way back moved the files: the key switched
	# to is staged again, and its record has been in DNS all the time (as
	# the next key's, then the current one's), so the first sighting of the
	# switch still counts; no previous key is kept.
	bk["files"] = bk.get("files") or now()
	nxt = state.get("next") if isinstance(state.get("next"), dict) else None
	if not nxt or nxt.get("tlsa") != bk["from"]:
		kept = bk if bk.get("first_seen") else (sw if sw.get("to") == bk["from"] else {})
		state["next"] = {"tlsa": bk["from"], "prepared": kept.get("prepared"), "first_seen": kept.get("first_seen"),
			"ttl": kept.get("ttl"), "notice": False}
	# (An entry that status or the nightly step made in between has the
	# sighting from next_state, or none when the record was lost since.)
	state.pop("prev", None)

def install_into(sd, cert_file):
	with open(cert_file, "rb") as f:
		data = f.read(CERT_FILE_LIMIT + 1)
	sd.require_still_there()
	install_certificate(sd, data)

def switch_after(env, sd, state, files):
	# e. After the keys moved: the link, the services, nginx, DNS, then the
	# check of the ports. Also the repair of a switch that stopped.
	sw = state.get("switch") if isinstance(state.get("switch"), dict) else None
	if sw is None:
		sw = state["switch"] = {"from": files.prev.tlsa, "to": files.current.tlsa, "started": None, "files": None, "done": None, "proof": None, "restarted": False, "ttl": DEFAULT_TTL}
	if files.current.tlsa != sw.get("to"):
		raise Refused(f"The current key ({files.current.tlsa}) is not the one the switch was to ({sw.get('to')}); it was changed by hand. Run status and decide.")
	if not isinstance(state.get("prev"), dict) and files.prev.present:
		state["prev"] = {"tlsa": files.prev.tlsa, "since": now(), "ttl": sw.get("ttl") or DEFAULT_TTL, "notices": []}
	# A switch that stopped before it saved the state after the rename: the
	# next key is the current one now. With its entry left, the nightly step
	# would take it for a next key that is gone and forget its first sighting.
	if not files.next.present and isinstance(state.get("next"), dict) and state["next"].get("tlsa") == files.current.tlsa:
		state.pop("next")
	return apply_key_change(env, sd, state, sw, files, "the new key", "The switch is done. The previous key is kept for a way back; the nightly step moves the other names to the new key and removes it after twice the TTL.")

def certificate_for_link(env, sd, tlsa):
	# A valid certificate of the key tlsa for the box's name in ssl/: one of
	# a CA if there is one, else a self-signed one. None when there is none.
	certs = certificates_for(sd, tlsa)
	primary = env["PRIMARY_HOSTNAME"]
	return valid_certificate(certs, primary, ca_signed=True) or valid_certificate(certs, primary, ca_signed=False)

def describe_failure(e):
	import subprocess
	if isinstance(e, subprocess.CalledProcessError):
		cmd = e.cmd if isinstance(e.cmd, (list, tuple)) else [str(e.cmd)]
		return f"{' '.join(os.path.basename(str(c)) if i == 0 else str(c) for i, c in enumerate(cmd))} failed (exit code {e.returncode})"
	return f"{type(e).__name__}: {e}"

def start_stopped_nginx(problems):
	# nginx does not start while its key and certificate do not match or a key
	# file that it names is gone (a reboot in the middle of a switch or of an
	# abort), and a reload does not bring it back.
	import subprocess
	if utils.shell("call", ["/bin/systemctl", "is-active", "--quiet", "nginx.service"]) != 0:
		try:
			utils.shell("check_call", ["/usr/sbin/service", "nginx", "start"])
			out("nginx did not run; started")
		except subprocess.CalledProcessError as e:
			problems.append(f"nginx does not run and did not start ({describe_failure(e)})")

def apply_key_change(env, sd, state, rec, files, label, done_text, undo=None):
	# After the key files moved (a switch, or the way back): the link to a
	# certificate of the current key, the post-install step (Postfix,
	# Dovecot, nginx, DNS), then the check of the ports. rec is the state's
	# record of the switch or of the way back. A step that fails does not
	# end it: the other steps still run, the ports are checked, the failures
	# are named, and it ends with exit code 2 and the way back; the next run
	# does the steps again.
	import subprocess
	if files.cert_tlsa == files.current.tlsa and rec.get("restarted") and not rec.get("problems"):
		results = check_ports(env, files.current.tlsa, files)
		if all(ok for _port, ok, _got in results):
			return finish(env, state, rec, results, [], label, done_text, undo)
	problems = []
	# The link first, to a valid certificate of the current key (the post-
	# install step then picks among those): a switch that stopped after
	# the key moved is repaired here.
	if files.cert_tlsa != files.current.tlsa:
		rel = certificate_for_link(env, sd, files.current.tlsa)
		if rel is None:
			save_state(state)
			raise Refused(f"There is no valid certificate of the current key ({files.current.tlsa}) for {env['PRIMARY_HOSTNAME']} in {sd.path}, "
				+ f"so {LINK} still leads to {files.cert_rel or files.cert_error}, which does not match the key. "
				+ f"Put one in place ({ME} install-cert) and run this again, or go back.\n" + "\n".join(undo or way_back(env)))
		sd.replace_link(os.path.join(sd.path, rel), LINK)
		out(f"{LINK} now leads to {rel}.")
	# The post-install step picks the certificate of the box's name (only
	# one of the current key can be its certificate), restarts Postfix and
	# Dovecot when the link changes, updates nginx and DNS. It works by
	# path: ssl/ must still be the directory that was checked.
	sd.require_still_there()
	post_ok = True
	try:
		messages = sslc.post_install_func(env)
	except Exception as e:
		messages, post_ok = [], False
		problems.append(f"the post-install step stopped: {describe_failure(e)}")
	for m in messages:
		if m.strip():
			out(m.strip())
	files = Files(sd)
	if files.cert_tlsa != files.current.tlsa:
		problems.append(f"{LINK} leads to {files.cert_rel or files.cert_error}, which is not a certificate of the current key")
	restart_failed = False
	if not post_ok or "mail services restarted" not in messages:
		for service in ("postfix", "dovecot"):
			try:
				utils.shell("check_call", ["/usr/sbin/service", service, "restart"])
				out(f"{service} restarted")
			except subprocess.CalledProcessError as e:
				restart_failed = True
				problems.append(f"{service} did not restart ({describe_failure(e)})")
	if not post_ok:
		# What the post-install step did not get to.
		from web_update import do_web_update
		from dns_update import do_dns_update
		for name, step in (("nginx's configuration", do_web_update), ("DNS", do_dns_update)):
			try:
				result = step(env)
				if result.strip():
					out(result.strip())
			except Exception as e:
				problems.append(f"{name} was not updated ({describe_failure(e)})")
	start_stopped_nginx(problems)
	rec["restarted"] = not restart_failed
	rec["problems"] = problems
	save_state(state)
	results = check_ports(env, files.current.tlsa, files)
	return finish(env, state, rec, results, problems, label, done_text, undo)

def finish(env, state, rec, results, problems, label, done_text, undo=None):
	for port, ok, got in results:
		out(f"  port {port}: " + (label if ok else f"NOT {label.upper()}: {got}"))
	if all(ok for _port, ok, _got in results) and not problems:
		rec["proof"] = "ok"
		rec["done"] = rec.get("done") or now()
		save_state(state)
		out("", done_text)
		return 0
	rec["proof"] = "failed"
	save_state(state)
	out("")
	if problems:
		out("!!! NOT EVERYTHING WENT THROUGH:", *(f"  {p}" for p in problems))
	if not all(ok for _port, ok, _got in results):
		out(f"!!! NOT EVERY PORT PRESENTS {label.upper()}. Mail from senders that check DANE may be deferred.")
	out(f"Fix the cause and run this command again (it does the steps again), or:", *(undo or way_back(env)))
	return 2

def cmd_nightly(env, args):
	# Silent unless something happened (daily_tasks.sh mails the output).
	from exclusiveprocess import Lock, CannotAcquireLock
	ssl_path = os.path.join(env["STORAGE_ROOT"], "ssl")
	staged = any(os.path.lexists(os.path.join(ssl_path, n)) for n in (NEXT_FILE, PREV_FILE))
	if not staged and open_state_dir(False) is None:
		return 0
	try:
		Lock(name=sslc.PROVISIONING_LOCK_NAME).forever()
	except CannotAcquireLock:
		out("The TLS key step was skipped tonight: another run of the certificate provisioning or of tls_key.py was busy.")
		return 0
	state = load_state()
	if not staged and not state:
		return 0
	try:
		sd = SslDir(env)
	except Refused as e:
		out(f"The staged TLS keys are not used: {e}")
		return 1
	try:
		files = Files(sd)
		changed = False
		if isinstance(state.get("abort"), dict):
			if files.next.present or files.prev_is_current():
				out("In the replacement of the TLS key, " + ABORT_UNFINISHED)
				return 0
			for k in ("next", "switch", "back"):
				state.pop(k, None)
			if finish_abort(env, sd, state):
				out("An abort of the next TLS key that had stopped is finished.")
			return 0
		if back_unfinished(files, state):
			out("A return to the previous TLS key has not been finished. " + BACK_OPTIONS[back_progress(files, state)] + " See tls_key.py status.")
			return 0
		if switch_unfinished(files, state):
			out(f"A switch of the TLS key has not been finished. Run: sudo {ME} switch (it goes on where it stopped), and see tls_key.py status.")
			return 0
		# After a switch: the names still on the previous key, and its
		# removal. Whatever else is staged: a next key put there by hand
		# meanwhile must not keep the previous key for ever.
		if files.prev.present and files.prev.usable() and files.prev.tlsa != files.current.tlsa:
			changed = nightly_after_switch(env, sd, state, files)
			files = Files(sd)
		if files.next.present and files.next.usable() and files.next.tlsa != files.current.tlsa:
			readiness = dns_readiness(env, state, files, record=True)
			nxt = state["next"]
			changed = True
			if readiness["event"] == "lost":
				out(f"The record of the next TLS key is no longer served by all name servers; the wait starts again when it is. ({readiness['why']})")
			elif readiness["ready"] and not nxt.get("notice") and not files.prev.present:
				# Not while the previous key is kept: the switch would refuse.
				nxt["notice"] = True
				out("The TLS key may be switched now: " + readiness["why"], "Run: sudo management/tls_key.py switch")
		gone = [k for k, kf in (("prev", files.prev), ("next", files.next)) if state.get(k) and not kf.present]
		if gone:
			# A staged file that is gone (removed by hand, or by a run that
			# stopped before it updated DNS): make sure that DNS no longer has
			# its record and nginx's configuration does not name it, and
			# forget it (when that failed, it is tried again the next night).
			(dns_result, web_result), problems = withdraw_key(env, sd)
			if dns_result or web_result:
				out("A staged TLS key file is gone; DNS and nginx's configuration no longer use it.", *(r for r in (dns_result, web_result) if r))
			if problems:
				out("A staged TLS key file is gone, but " + "; ".join(problems) + ". The nightly step tries again.")
			else:
				for k in gone:
					if k == "next" and isinstance(state["next"], dict):
						forget_sighting(state, state["next"].get("tlsa"))
					state.pop(k, None)
				changed = True
		if changed:
			save_state(state)
		return 0
	finally:
		sd.close()

def nightly_after_switch(env, sd, state, files):
	# After a switch: new certificates for the names still served through the
	# previous key, then the removal of the previous key.
	prev = state.get("prev")
	if not isinstance(prev, dict) or prev.get("tlsa") != files.prev.tlsa:
		prev = state["prev"] = {"tlsa": files.prev.tlsa, "since": now(), "ttl": DEFAULT_TTL, "notices": []}
	sd.require_still_there()
	in_use = sslc.get_ssl_certificates(env)
	from web_update import get_web_domains, do_web_update
	on_prev = sorted(d for d in get_web_domains(env)
		if (c := sslc.get_domain_ssl_files(d, in_use, env, use_main_cert=False, allow_missing_cert=True)) and c["private-key"] == files.prev.path)
	if on_prev:
		if not files.current.usable():
			out(f"The current key cannot be read for new certificates: {files.current.error}")
			return True
		ok, cant = sslc.get_provisionable_domains(env, on_prev)
		new_cant = sorted(d for d in cant if d not in prev.setdefault("notices", []))
		if new_cant:
			out("These names are served with a certificate of the previous TLS key, and the box cannot request a new one for them; the previous key stays until they have one:",
				*(f"  {d}: {cant[d]}" for d in new_cant))
			prev["notices"].extend(new_cant)
		if ok:
			key = files.current.key
			results = sslc.request_certificates(env, sslc.group_domains_for_certificates(ok, env),
				lambda: key, lambda cert_file: install_into(sd, cert_file))
			for r in results:
				if r.get("result") == "installed":
					out("New certificate of the current TLS key: " + ", ".join(r["domains"]))
				else:
					out("No certificate of the current TLS key yet for " + ", ".join(r["domains"]) + " (tried again tomorrow): " + " ".join(r["log"]).strip())
			if any(r.get("result") == "installed" for r in results):
				sd.require_still_there()
				web = do_web_update(env)
				if web.strip():
					out(web.strip())
		return True
	ttl = prev.get("ttl") or DEFAULT_TTL
	if now() < prev["since"] + 2 * ttl:
		return True
	again = KeyFile(sd, PREV_FILE)
	if again.tlsa != files.prev.tlsa or again.tlsa == files.current.tlsa:
		return True
	# nginx first, as in cmd_abort: its configuration may still name the file.
	sd.require_still_there()
	try:
		web = do_web_update(env, without_key_file=files.prev.path)
	except Exception as e:
		out(f"The previous TLS key is no longer needed, but nginx's configuration was not updated ({describe_failure(e)}), so {files.prev.path} stays. The nightly step tries again.")
		return True
	if web.strip():
		out(web.strip())
	sd.unlink(PREV_FILE)
	state.pop("prev", None)
	from dns_update import do_dns_update
	out(f"Removed the previous TLS key {files.prev.path}: no certificate in use needs it, and twice the TTL has passed since the switch.")
	dns_result = do_dns_update(env)
	if dns_result.strip():
		out(dns_result.strip())
	if not readiness_own_dns(env):
		out(f"With External DNS, remove the records of the previous key at your DNS provider: {files.prev.tlsa}")
	return True

def stopped_hint(command):
	if command in ("switch", "back"):
		return f"Run {ME} status to see the state; {command} goes on where it stopped when it is run again."
	return f"Run {ME} status to see the state, and {command} again once the cause is fixed."

COMMANDS = {
	"status": cmd_status,
	"prepare": cmd_prepare,
	"switch": cmd_switch,
	"back": cmd_back,
	"abort": cmd_abort,
	"csr": cmd_csr,
	"install-cert": cmd_install_cert,
	"nightly": cmd_nightly,
}

def main(argv):
	if len(argv) < 1 or argv[0] not in COMMANDS:
		print("Usage: tls_key.py status | prepare | switch [--no-wait] | back [--accept-self-signed] [--no-wait] | abort | csr [--previous] [NAME...] | install-cert FILE | nightly", file=sys.stderr)
		return 1
	env = utils.load_environment()
	try:
		return COMMANDS[argv[0]](env, argv[1:])
	except Refused as e:
		print(str(e))
		return 1
	except OSError as e:
		# A file operation that failed: what was done before it stays, and
		# the next run goes on from there.
		print(f"Stopped: {e}. " + stopped_hint(argv[0]))
		return 1
	except subprocess.CalledProcessError as e:
		print(f"Stopped: {describe_failure(e)}. " + stopped_hint(argv[0]))
		return 1

if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
