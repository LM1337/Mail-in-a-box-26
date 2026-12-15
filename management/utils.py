import os.path

# DO NOT import non-standard modules. This module is imported by
# migrate.py which runs on fresh machines before anything is installed
# besides Python.

# THE ENVIRONMENT FILE AT /etc/mailinabox.conf

def load_environment():
    # Load settings from /etc/mailinabox.conf.
    return load_env_vars_from_file("/etc/mailinabox.conf")

def load_env_vars_from_file(fn):
    # Load settings from a KEY=VALUE file.
    import collections
    env = collections.OrderedDict()
    with open(fn, encoding="utf-8")  as f:
        for line in f:
            env.setdefault(*line.strip().split("=", 1))
    return env

def save_environment(env):
    with open("/etc/mailinabox.conf", "w", encoding="utf-8") as f:
        f.writelines(f"{k}={v}\n" for k, v in env.items())

# THE SETTINGS FILE AT STORAGE_ROOT/settings.yaml.

# STORAGE_ROOT belongs to the storage user, not to root, so settings.yaml may be
# replaced by a symbolic link there. Root writes a new file under a random name
# (mkstemp: O_EXCL, never through a link) and renames it over the old one, and
# reads it without following a link (B87).

def write_settings(config, env):
    import rtyaml, stat, tempfile
    fn = os.path.join(env['STORAGE_ROOT'], 'settings.yaml')
    mode = 0o600
    try:
        st = os.lstat(fn)
        if stat.S_ISREG(st.st_mode):
            # Keep the read bits of the old file, nothing more: the storage
            # user may have put it there with any mode (0666, setuid).
            mode = stat.S_IMODE(st.st_mode) & 0o644
    except FileNotFoundError:
        pass
    fd, tmp = tempfile.mkstemp(dir=env['STORAGE_ROOT'], prefix='.settings.yaml.')
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(rtyaml.dump(config))
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, fn)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

# DIRECTORIES OF ROOT'S OWN BELOW STORAGE_ROOT (B212)

# backup/ and dns/ belong to root, but they are in STORAGE_ROOT, which the
# storage user owns: it can rename either and put a directory of its own in
# its place, with a backup target and a passphrase of its choice, or DNS
# records. As in tools/update-check.sh (B117), such a directory is opened
# once and checked through its descriptor: a directory (not a symbolic link)
# of root's own that no group or other account may write. Its files are then
# read and written only through that descriptor, so a directory put there
# later does not count.

ROOT_DIR_OWNER = 0 # root (the offline tests run as another user)

def open_root_dir(path, dir_fd=None):
    # The descriptor of the directory `path` (relative to the directory
    # dir_fd, when given), or OSError (FileNotFoundError when it does not
    # exist) with the reason.
    import stat
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        raise
    except OSError as e:
        try:
            is_link = stat.S_ISLNK(os.lstat(path, dir_fd=dir_fd).st_mode)
        except OSError:
            is_link = False
        if is_link:
            raise OSError(f"{path} is a symbolic link") from e
        raise OSError(f"{path} cannot be opened as a directory: {e.strerror}") from e
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != ROOT_DIR_OWNER or st.st_mode & 0o022:
        os.close(fd)
        raise OSError(f"{path} is not a directory of root's own (owned by root, not writable by group or others)")
    return fd

def read_root_file(dfd, name, limit=1 << 20):
    # The content (bytes) of the regular file `name` of root's in the
    # directory dfd (open_root_dir), not through a link; FileNotFoundError
    # when it is missing, OSError for anything else.
    import stat
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != ROOT_DIR_OWNER:
            raise OSError(f"{name} is not a regular file of root's")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"{name} is larger than {limit} bytes")
    return data

def write_root_file(dfd, name, data, mode):
    # Writes data (bytes) as `name` in the directory dfd (open_root_dir): a new
    # file of root's with `mode` under a random name (O_EXCL, never through a
    # link), renamed over the old one.
    import secrets
    for _ in range(100):
        tmp = f".{name}.{secrets.token_hex(6)}"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
            break
        except FileExistsError:
            continue
    else:
        raise OSError(f"cannot create a temporary file for {name}")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
        os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except OSError:
            pass
        raise

# DIRECTORIES OF ROOT'S OWN OUTSIDE STORAGE_ROOT (backup.py, tls_key.py)

def open_root_path(names, create, fs_root="/"):
    # The directory names (a tuple such as ("var", "lib", "mailinabox", "x"))
    # as a descriptor, opened one directory at a time from fs_root (the
    # offline tests use a directory of their own) without following a
    # symbolic link; each directory must belong to root (ROOT_DIR_OWNER) and
    # be writable by no group or other account, so that nobody else can put
    # or swap a file there. With create, the last two are made if they are
    # missing. The last one gets mode 0700. Raises OSError
    # (FileNotFoundError without create).
    import contextlib, stat
    fd = os.open(fs_root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for i, name in enumerate(names):
            last = i == len(names) - 1
            if create and i >= len(names) - 2:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o700 if last else 0o755, dir_fd=fd)
            nfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nfd
            st = os.fstat(fd)
            if st.st_uid != ROOT_DIR_OWNER or st.st_mode & 0o022:
                raise OSError("%s does not belong to root alone" % os.path.join(fs_root, *names[:i + 1]))
            if last and stat.S_IMODE(st.st_mode) != 0o700:
                os.fchmod(fd, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise

def load_settings(env):
    import rtyaml, stat
    fn = os.path.join(env['STORAGE_ROOT'], 'settings.yaml')
    try:
        # O_NONBLOCK: a FIFO in its place must not block the daemon; anything
        # but a regular file reads as no settings.
        fd = os.open(fn, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with open(fd, encoding="utf-8") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode): raise ValueError # caught below
            config = rtyaml.load(f)
        if not isinstance(config, dict): raise ValueError # caught below
        return config
    except:
        return { }

# UTILITIES

def safe_domain_name(name):
    # Sanitize a domain name so it is safe to use as a file name on disk.
    import urllib.parse
    return urllib.parse.quote(name, safe='')

def sort_domains(domain_names, env):
    # Put domain names in a nice sorted order.

    # The nice order will group domain names by DNS zone, i.e. the top-most
    # domain name that we serve that ecompasses a set of subdomains. Map
    # each of the domain names to the zone that contains them. Walk the domains
    # from shortest to longest since zones are always shorter than their
    # subdomains.
    zones = { }
    for domain in sorted(domain_names, key=len):
        for z in zones.values():
            if domain.endswith("." + z):
                # We found a parent domain already in the list.
                zones[domain] = z
                break
        else:
            # 'break' did not occur: there is no parent domain, so it is its
            # own zone.
            zones[domain] = domain

    # Sort the zones.
    zone_domains = sorted(zones.values(),
      key = lambda d : (
        # PRIMARY_HOSTNAME or the zone that contains it is always first.
        not (d == env['PRIMARY_HOSTNAME'] or env['PRIMARY_HOSTNAME'].endswith("." + d)),

        # Then just dumb lexicographically.
        d,
      ))

    # Now sort the domain names that fall within each zone.
    return sorted(domain_names,
      key = lambda d : (
        # First by zone.
        zone_domains.index(zones[d]),

        # PRIMARY_HOSTNAME is always first within the zone that contains it.
        d != env['PRIMARY_HOSTNAME'],

        # Followed by any of its subdomains.
        not d.endswith("." + env['PRIMARY_HOSTNAME']),

        # Then in right-to-left lexicographic order of the .-separated parts of the name.
        list(reversed(d.split("."))),
      ))


def sort_email_addresses(email_addresses, env):
    email_addresses = set(email_addresses)
    domains = {email.split("@", 1)[1] for email in email_addresses if "@" in email}
    ret = []
    for domain in sort_domains(domains, env):
        domain_emails = {email for email in email_addresses if email.endswith("@" + domain)}
        ret.extend(sorted(domain_emails))
        email_addresses -= domain_emails
    ret.extend(sorted(email_addresses)) # whatever is left
    return ret

def shell(method, cmd_args, env=None, capture_stderr=False, return_bytes=False, trap=False, input=None):
    # A safe way to execute processes.
    # Some processes like apt-get require being given a sane PATH.
    import subprocess

    if env is None:
        env = {}
    env.update({ "PATH": "/sbin:/bin:/usr/sbin:/usr/bin" })
    kwargs = {
        'env': env,
        'stderr': None if not capture_stderr else subprocess.STDOUT,
    }
    if method == "check_output" and input is not None:
        kwargs['input'] = input

    try:
        ret = getattr(subprocess, method)(cmd_args, **kwargs)
        code = 0
    except subprocess.CalledProcessError as e:
        if not trap:
            if False:
                import sys, shlex
                print(shlex.join(cmd_args), file=sys.stderr)
                raise
            raise
        ret = e.output
        code = e.returncode
    if not return_bytes and isinstance(ret, bytes): ret = ret.decode("utf8")
    if not trap:
        return ret
    return code, ret

def create_syslog_handler():
    import logging.handlers
    handler = logging.handlers.SysLogHandler(address='/dev/log')
    handler.setLevel(logging.WARNING)
    return handler

def du(path):
    # Computes the size of all files in the path, like the `du` command.
    # Based on http://stackoverflow.com/a/17936789. Takes into account
    # soft and hard links.
    total_size = 0
    seen = set()
    for dirpath, _dirnames, filenames in os.walk(path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            try:
                stat = os.lstat(fp)
            except OSError:
                continue
            if stat.st_ino in seen:
                continue
            seen.add(stat.st_ino)
            total_size += stat.st_size
    return total_size

def wait_for_service(port, public, env, timeout):
	# Block until a service on a given port (bound privately or publicly)
	# is taking connections, with a maximum timeout.
	import socket, time
	start = time.perf_counter()
	while True:
		s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		s.settimeout(timeout/3)
		try:
			s.connect(("127.0.0.1" if not public else env['PUBLIC_IP'], port))
			return True
		except OSError:
			if time.perf_counter() > start+timeout:
				return False
		time.sleep(min(timeout/4, 1))

def get_ssh_port():
	port_value = get_ssh_config_value("port")

	if port_value:
		return int(port_value)

	return None

def get_ssh_config_value(parameter_name):
	# Returns ssh configuration value for the provided parameter
	values = get_ssh_config_values(parameter_name)
	if values:
		return values[0] # space-delimited if there are multiple values

	# Did not find the parameter!
	return None

def get_ssh_config_values(parameter_name):
	# Returns all values of an ssh configuration parameter that `sshd -T`
	# prints on several lines (e.g. one "hostkey" line per host key).
	import subprocess
	try:
		output = shell('check_output', ['sshd', '-T'])
	except FileNotFoundError:
		# sshd is not installed. That's ok.
		return []
	except subprocess.CalledProcessError:
		# error while calling shell command
		return []

	values = []
	for line in output.split("\n"):
		if " " not in line: continue # there's a blank line at the end
		key, value = line.split(" ", 1)
		if key == parameter_name:
			values.append(value)
	return values

if __name__ == "__main__":
	from web_update import get_web_domains
	env = load_environment()
	domains = get_web_domains(env)
	for domain in domains:
		print(domain)
