#!/bin/bash
#########################################################
# Move a Mail-in-a-Box to a new machine running Ubuntu 26.04.
#
# Run this as root on the NEW machine, a fresh Ubuntu 26.04 install. Check
# first, then migrate (started from a terminal outside tmux or screen, it runs
# itself in the tmux session migrate-2604, see run_in_multiplexer):
#
#   /root/mailinabox/tools/migrate-to-2604.sh --check --from root@old.example.com
#   /root/mailinabox/tools/migrate-to-2604.sh --from root@old.example.com
#
# or without a checkout of this repository (like setup/bootstrap.sh):
#
#   curl -s https://raw.githubusercontent.com/LM1337/Mail-in-a-box-26/main/tools/migrate-to-2604.sh \
#     | sudo bash -s -- --from root@old.example.com
#
# Supported old boxes: official Mail-in-a-Box v60 or later on Ubuntu 22.04
# with Nextcloud 26 or later (v68+), and boxes that were release-upgraded in
# place to Ubuntu 24.04 and still run Mail-in-a-Box v7x.
#
# This does what upstream documents for moving a box ("restore your backup
# on a new machine, then run setup", https://mailinabox.email/maintenance.html#upgrade),
# in one command:
#
#  1. preflight    check both machines (also alone, with --check)
#  2. sync-live    rsync $STORAGE_ROOT while the old box keeps running
#                  (optional: --rehearse runs setup on that copy once)
#  3. stop-old     stop and mask (until reboot) the mail/web services, cron and
#                  the apt timers on the old box (asks first)
#  4. sync-final   wait until nothing uses $STORAGE_ROOT there, rsync the changes
#  5. prepare      /etc/mailinabox.conf with the new IPs, backups paused,
#                  ownership placeholders
#  6. setup        this fork's setup/start.sh, non-interactive
#  7. ownership    map file owners to this machine's user IDs
#  8. extras       Z-Push device state and munin graphs (outside $STORAGE_ROOT)
#  9. verify       compare keys and counts, status checks, next steps
#
# The data on the old box is never changed. Its services are only stopped
# and masked in /run, and "--rollback" starts them again. The state of a
# migration is kept in /root/migration, so the command can be run again after
# an interruption and continues where it stopped.
#
# See README-fork.md ("Migration from Mail-in-a-Box") and --help.
#########################################################

# Everything below is inside functions and the last line calls main, so a
# partially downloaded script (curl | bash) does nothing.

set -euo pipefail
set -E # the ERR trap (see on_err) also fires inside functions

STATE_DIR=${MIGRATE_STATE_DIR:-/root/migration}
STATE_FILE=$STATE_DIR/state
LOG_FILE=$STATE_DIR/migrate.log
MARKER=.migrate-to-2604
# Files that a copy replaces or deletes on this machine after it already ran
# as the mail server are kept below $STORAGE_ROOT/$OVERWRITTEN (same file system).
OVERWRITTEN=.migrate-overwritten
# rsync keeps interrupted files in a directory of this name next to them, and
# leaves out (and keeps) every directory of this name at any depth: a name of
# this tool's own, so that no mail folder (Maildir++ ".rsync-partial") or
# Nextcloud folder is skipped (B164).
PARTIAL_DIR=.migrate-to-2604-partial
# --from-backup: duplicity restores into this directory in $STORAGE_ROOT (B241).
RESTORE_DIR=.migrate-to-2604-restore
# File owners that this machine does not know yet are parked at old ID + ID_OFFSET
# until setup has created the system users (see phase_prepare / phase_ownership).
ID_OFFSET=2000000000
DEFAULT_SOURCE=https://github.com/LM1337/Mail-in-a-box-26
# Raw files of the branch main (GitHub serves them from another host).
DEFAULT_RAW=https://raw.githubusercontent.com/LM1337/Mail-in-a-box-26/main
DEFAULT_TAG=v78-r2604.6 # keep in sync with setup/bootstrap.sh
CLONE_DIR=/root/mailinabox
PHP_VER=8.5        # keep in sync with setup/functions.sh
PHP_LEGACY_VER=8.2 # keep in sync with setup/functions.sh
# Roundcube (setup/webmail.sh) on the old box: what this tool keeps of it, and
# the local changes that are still open after the final check (System Status
# warns while the file exists, see management/status_checks.py).
RC_DIR=/usr/local/lib/roundcubemail
OLD_RC=$STATE_DIR/old-roundcube
LOCAL_CHANGES=$STATE_DIR/local-changes.json
QUIET_TIMEOUT=${MIGRATE_QUIET_TIMEOUT:-900}
# How long to wait for a Mail-in-a-Box backup on the old box (wait_backup_done).
BACKUP_WAIT=${MIGRATE_BACKUP_WAIT:-7200}
# Where --push-zones-to-old keeps the old box's own zone files (on the old box).
OLD_NSD_SAVE=/root/migrate-to-2604-nsd-orig
TMUX_SESSION=migrate-2604
# The environment variables this script and setup read (passed into that
# session); SSH_AUTH_SOCK for an SSH agent that logs in on the old box.
# PROBE_ADDRESS: setup keeps it in /etc/mailinabox.conf; DISABLE_FIREWALL:
# setup leaves ufw alone (B153, as in tools/upgrade-in-place-to-2604.sh).
MUX_ENV=(MIGRATE_STATE_DIR MIGRATE_QUIET_TIMEOUT MIGRATE_BACKUP_WAIT MIGRATE_REEXEC TAG SOURCE SSH_AUTH_SOCK FTS NEXTCLOUD_SHARE_SCOPE FAVICON
	PROBE_ADDRESS DISABLE_FIREWALL)
MUX_TERM=
MUX_TTY=
MUX_RAW_TTY=

# Phases that are recorded in the state file, in order.
PHASES_SSH=(sync_live stop_old sync_final prepare setup ownership extras verify)
PHASES_BACKUP=(restore prepare setup ownership verify)

# The units on THIS machine that serve users or write to $STORAGE_ROOT. They
# are stopped (and masked in /run) before a copy into $STORAGE_ROOT once setup
# has run here, and on --rollback.
LOCAL_UNITS=(cron.service mailinabox.service nginx.service "php$PHP_VER-fpm.service" php8.2-fpm.service
	postfix.service postfix@-.service dovecot.socket dovecot.service spampd.service postgrey.service
	opendkim.service opendmarc.service munin.service munin-node.service)

declare -A OLD=() OLDFP=() NEWFP=() STATE_MEM=()
SSH_ARGS=()
SSH_TARGET=
RSYNC_TARGET=
NET_BLOCKERS=()
CHECK_BLOCKERS=()
VERIFY_PROBLEMS=()
CHECK_ONLY=
CHECK_TMP=
BACKUP_WAITED=
LOCAL_WAITED=
BACKUP_DIR=
BACKUP_DIR_FD=
BACKUP_DIR_WHY=
LOG_READY=
IN_DIE=
USER_STOPPED=
FAILED_CMD=
VERIFY_FAILED=
SESSION_CHECKED=
SELF=$CLONE_DIR/tools/migrate-to-2604.sh
SELF_FILE=

say() { echo "$*"; }
warn() { echo "WARNING: $*" >&2; }
die() {
	IN_DIE=1
	echo >&2
	echo "ERROR: $*" >&2
	exit 1
}
# A reason not to start the migration. --check collects them, otherwise stop.
blocker() {
	if [ -n "$CHECK_ONLY" ]; then
		CHECK_BLOCKERS+=("$*")
		echo "BLOCKER: $*" >&2
	else
		die "$*"
	fi
}
section() {
	echo
	echo "-----------------------------------------------"
	echo "$*"
	echo "-----------------------------------------------"
}
# Text from the old box, or from processes of other accounts here, for the
# terminal and the reports: control characters other than tab become "?", so
# that it cannot send escape sequences to the terminal (B154). The carriage
# return of a line that ends in CR LF (ssh's own messages) is dropped, not
# shown as "?".
printable() { sed 's/\r$//; s/[^[:print:][:blank:]]/?/g'; }
# Run a command whose standard error comes from the old box (ssh and the
# remote command's messages, rsync with its remote side) with that error
# output passed through printable, line by line (B154). Standard input and
# output stay as they are; the exit code is the command's. The pipeline ends
# when the command has ended and its messages are written (ssh's master
# connection, which outlives it, keeps no copy of its standard error).
old_side() { # COMMAND...
	local rc=0
	{ "$@" 2>&1 1>&3 3>&- | sed -u 's/\r$//; s/[^[:print:][:blank:]]/?/g' >&2; } 3>&1 || rc=$?
	return "$rc"
}
human() { numfmt --to=iec-i --suffix=B "${1:-0}" 2> /dev/null || echo "${1:-0} bytes"; }
fmt_dur() { # seconds -> "7 min" / "2 h 05 min"
	local m=$(((${1:-0} + 59) / 60))
	if [ "$m" -lt 60 ]; then echo "$m min"; else printf '%d h %02d min\n' $((m / 60)) $((m % 60)); fi
}

usage() {
	cat <<'EOF'
Usage: migrate-to-2604.sh --check --from [USER@]OLD_HOST [options]    (start here)
       migrate-to-2604.sh --from [USER@]OLD_HOST [options]
       migrate-to-2604.sh --from-backup DIR|URL --backup-key FILE [options]
       migrate-to-2604.sh --status [--verbose] | --check-old | --rollback
                          | --finish | --push-zones-to-old | --ack-local

Moves a Mail-in-a-Box (official v68 or later on Ubuntu 22.04, or a box
release-upgraded in place to Ubuntu 24.04) to THIS machine, a fresh Ubuntu
26.04 install. Run it as root on the new machine. The copy and setup take
hours, and a dropped SSH connection would stop them halfway: started from a
terminal outside tmux or screen, it runs itself in the tmux session
"migrate-2604" (it installs tmux if needed) and attaches to it. If the SSH
connection drops, log in again and run "sudo tmux attach -t migrate-2604".
The old machine's data is never changed; only its services are stopped for
the final copy, after you confirm. Running the command again continues an
interrupted migration.

Source (one of):
  --from [USER@]HOST      the old box, over SSH. USER defaults to root; a user
                          with passwordless sudo ("sudo -n") works as well.
  --from-backup DIR|URL   a Mail-in-a-Box backup (duplicity) instead, e.g. a
                          copy of the old /home/user-data/backup/encrypted
  --backup-key FILE       the old box's backup/secret_key.txt (--from-backup)

SSH:
  --ssh-key FILE          private key for the login on the old box
  --ssh-port PORT         SSH port of the old box (default 22)

New box (defaults: taken from the old box or detected):
  --hostname NAME         PRIMARY_HOSTNAME (default: the old box's)
  --public-ip IP          public IPv4 address of this machine
  --public-ipv6 IP        public IPv6 address of this machine. If this machine
                          has a public IPv6 address, setup always uses it (also
                          on later runs); to have no IPv6, remove it from the
                          machine instead.
  --private-ip IP         private IPv4 address (default: detected by setup)
  --private-ipv6 IP       private IPv6 address (default: detected by setup)
  --storage-root DIR      only with --from-backup (default /home/user-data)
  --keep-timezone         keep this machine's time zone (default: the old box's)

Steps:
  --check, --dry-run      only check both machines and show the plan, the
                          downtime estimate and what blocks the move. Changes
                          nothing (no state, no copy, no packages, no clone).
  --sync-only             only copy the data while the old box keeps running,
                          then stop. Repeat it to keep the copy fresh; run the
                          command without it for the switch-over.
  --rehearse              after the live copy, run setup once on that copy (the
                          old box keeps running): installs the packages ahead
                          of time and measures how long setup takes. The real
                          switch-over copies the data again and is shorter.
  --switch-over           needed together with --yes to stop the old box
                          without asking (see --yes)

Copy:
  --bwlimit KBPS          limit the live copy to KBPS KiB/s (not the final one)
  --compress              compress the rsync stream (slow links)
  --with-owncloud-backup  also copy owncloud-backup/ (copies from old Nextcloud
                          upgrades, not part of Mail-in-a-Box backups either)
  --skip-local-backups    do not copy backup/encrypted/ (local backups)
  --no-extras             do not copy Z-Push device state and munin graphs
  --skip-network-checks   stop the old box even though outbound port 25 is
                          blocked here or the new IP is on the Spamhaus list

Control:
  --yes                   do not ask for confirmation (unattended use). --yes
                          never starts the downtime on its own: use
                          "--sync-only --yes" for unattended copying, and add
                          --switch-over only if the old box may be stopped
                          unattended right after the live copy.
  --no-tmux               do not start a tmux session of its own (see above)
  --redo-from PHASE       run PHASE and the phases after it again:
                          sync-final, setup, extras or verify
  --status [--verbose]    show the state of the migration (--verbose: raw)
  --check-old             show whether anything runs again on the old box
  --rollback              start the old box's services again (and stop and
                          disable the mail and web services here, pause the
                          backups here)
  --finish                accept a final check with differences: resume the
                          backups here and mark the migration finished
  --push-zones-to-old     after the migration: let the old box's nsd serve this
                          box's DNS zones (new IPs) until the glue records have
                          propagated. The one change to files on the old box;
                          --rollback undoes it.
  --ack-local             after the migration: end System Status's warning
                          about local Roundcube changes of the old box that
                          were not carried over (removes
                          /root/migration/local-changes.json)
  -h, --help              show this help

Environment: SOURCE and TAG choose the repository and tag when the script
is run through curl, e.g.
  curl -s .../tools/migrate-to-2604.sh | sudo TAG=main bash -s -- --from root@old.example.com
MIGRATE_STATE_DIR (default /root/migration) holds the state, the log and the
copy of the old /etc. MIGRATE_QUIET_TIMEOUT (default 900) is how many seconds
to wait for processes that still use the data, MIGRATE_BACKUP_WAIT (default
7200) how many seconds to wait for a Mail-in-a-Box backup that runs on the old
box (e.g. the nightly one) before it is stopped.
EOF
}

# ---------------------------------------------------------------------------
# State file: KEY=VALUE lines. Values never contain newlines. With --check,
# values are only kept in memory.

state_get() {
	if [ -n "${STATE_MEM[$1]+x}" ]; then
		printf '%s\n' "${STATE_MEM[$1]}"
		return 0
	fi
	[ -f "$STATE_FILE" ] || return 0
	sed -n "s/^$1=//p" "$STATE_FILE" | tail -n 1
}

state_set() {
	if [ -n "$CHECK_ONLY" ]; then
		STATE_MEM[$1]=$2
		return 0
	fi
	local tmp
	tmp=$(mktemp "$STATE_DIR/.state.XXXXXX")
	{
		if [ -f "$STATE_FILE" ]; then grep -v "^$1=" "$STATE_FILE" || true; fi
		printf '%s=%s\n' "$1" "$2"
	} > "$tmp"
	mv "$tmp" "$STATE_FILE"
}

phase_is_done() { [ "$(state_get "PHASE_$1")" = "done" ]; }
phase_mark_done() {
	state_set "PHASE_$1" "done"
	private_state
}

# The files and directories in STATE_DIR are root's only (0600, 0700), among
# them the copies of the old box's backup key and passwd: the directory is
# 0700, and this takes away what group and others have of what is in it
# (also of files left by an older version of this tool). Run at the start,
# after each phase and at the end; the writers of the copies of the old box
# use umask 077 themselves. STATE_DIR is root's (0700), so no other account
# can put a link there.
private_state() {
	[ -d "$STATE_DIR" ] && [ ! -L "$STATE_DIR" ] && [ "$(id -u)" = 0 ] || return 0
	find "$STATE_DIR" -mindepth 1 -maxdepth 1 \( -type f -o -type d \) -perm /077 -exec chmod go= {} + 2> /dev/null || true
}

# Forget PHASE and all phases after it.
phases_reset_from() {
	local from=$1 p found=
	local -a list
	if [ "$(state_get SOURCE_MODE)" = backup ]; then list=("${PHASES_BACKUP[@]}"); else list=("${PHASES_SSH[@]}"); fi
	for p in "${list[@]}"; do
		if [ "$p" = "$from" ]; then found=1; fi
		if [ -n "$found" ]; then state_set "PHASE_$p" ""; fi
	done
	[ -n "$found" ] || die "Unknown phase $from."
}

old_box_is_down() {
	[ -f "$STATE_FILE" ] && [ "$(state_get SOURCE_MODE)" = ssh ] && phase_is_done stop_old && ! phase_is_done verify
}

# ---------------------------------------------------------------------------
# Error reporting. Every way out of the script with an error ends here: die,
# a failed command under set -e, Ctrl-C.

on_err() {
	# Remember the last failed command of the main shell for the exit message.
	if [ "$BASH_SUBSHELL" = 0 ]; then FAILED_CMD="line $1: $2"; fi
}

on_exit() {
	local rc=$?
	ssh_close
	if [ -n "$CHECK_TMP" ]; then rm -rf "$CHECK_TMP"; fi
	if [ -z "$CHECK_ONLY" ]; then private_state; fi
	[ "$rc" != 0 ] || return 0
	[ -z "$CHECK_ONLY" ] || return 0
	{
		if [ -z "$IN_DIE" ]; then
			echo
			echo "ERROR: the migration stopped (exit code $rc)${FAILED_CMD:+ at $FAILED_CMD}."
		fi
		if [ -n "$LOG_READY" ] && [ -z "$VERIFY_FAILED" ] && [ -z "$USER_STOPPED" ]; then
			echo "The full output is in $LOG_FILE."
			echo "Fix the cause and run the command again; it continues where it stopped."
		fi
		if old_box_is_down; then
			echo
			echo "The old box is STOPPED (downtime). To bring it back: $SELF --rollback"
		fi
	} >&2
	return 0
}

# Ask on the terminal (also when the script came through curl | bash).
# "confirm always ..." asks even with --yes.
confirm() {
	if [ "$1" = always ]; then
		shift
	elif [ -n "$ASSUME_YES" ]; then
		return 0
	fi
	if ! (: < /dev/tty) 2> /dev/null; then
		die "There is no terminal to ask: $1 Run with --yes for unattended use."
	fi
	local answer=
	printf '\n%s [y/N] ' "$1" > /dev/tty
	read -r answer < /dev/tty || true
	if ! [[ $answer =~ ^[Yy]([Ee][Ss])?$ ]]; then
		IN_DIE=1 USER_STOPPED=1
		echo "Stopped. Nothing was changed by this step. Run the command again to continue." >&2
		exit 1
	fi
}

# Long phases must survive a dropped SSH connection. Keep in sync with
# tools/upgrade-in-place-to-2604.sh.
in_multiplexer() {
	[ -z "${TMUX:-}${STY:-}" ] || return 0
	# sudo drops TMUX and STY, so look at the parent processes as well.
	local p=$$ c
	while [ -n "$p" ] && [ "$p" -gt 1 ]; do
		c=$(cat "/proc/$p/comm" 2> /dev/null) || return 1
		case "$c" in tmux* | screen* | SCREEN* | byobu* | zellij | mosh-server) return 0 ;; esac
		p=$(awk '/^PPid:/ {print $2}' "/proc/$p/status" 2> /dev/null)
	done
	return 1
}

session_check() {
	[ -z "$SESSION_CHECKED" ] || return 0
	SESSION_CHECKED=1
	in_multiplexer && return 0
	# Started with nohup (SIGHUP ignored) or without a terminal (nothing to hang up).
	if trap -p HUP | grep -q "''"; then return 0; fi
	if ! (: < /dev/tty) 2> /dev/null; then return 0; fi
	if [ -n "$CHECK_ONLY" ] && [ -z "$NO_TMUX" ]; then
		# Through curl | bash the run uses the copy of the release tag. rc1 to
		# rc3 are older than run_in_multiplexer.
		if [ -z "$SELF_FILE" ]; then
			case "${TAG:-$DEFAULT_TAG}" in
				v78-r2604.0-rc[123])
					say "Through curl | bash the command runs the copy of ${TAG:-$DEFAULT_TAG}, which does not start"
					say "tmux by itself. Start the command inside tmux: tmux new -s $TMUX_SESSION"
					return 0
					;;
			esac
		fi
		say "Started from this terminal, the command runs itself in the tmux session $TMUX_SESSION"
		say "(tmux is installed if needed; reattach after a disconnect with: sudo tmux attach -t $TMUX_SESSION)."
		return 0
	fi
	warn "This does not run inside tmux or screen. If your SSH connection drops, the copy
or setup stops halfway (a Nextcloud upgrade stopped in the middle stays in maintenance mode).
Better: install tmux (apt-get install tmux) and run the command again without --no-tmux:
it then runs itself in tmux (reattach after a disconnect with: sudo tmux attach -t $TMUX_SESSION)."
	if [ -z "$CHECK_ONLY" ]; then confirm "Continue without tmux or screen?"; fi
}

# A command that changes something, started from a terminal outside tmux and
# screen, runs itself in a tmux session (or screen) of its own: a dropped SSH
# connection then only ends the terminal that is attached to it. Not with
# --no-tmux, --check or --resumed, not without a terminal (automation, nohup)
# and not without a script file. Needs tmux 3.0 or later (a command with
# arguments). Keep in sync with tools/upgrade-in-place-to-2604.sh.

mux_has() { # TOOL: is there a session named $TMUX_SESSION?
	case "$1" in
		tmux) tmux has-session -t "=$TMUX_SESSION" 2> /dev/null ;;
		# screen -ls exits with 1 even when it lists sessions (pipefail).
		screen) { screen -ls 2> /dev/null || true; } | grep -qE "^[[:space:]]+[0-9]+\.${TMUX_SESSION}[[:space:]]" ;;
	esac
}

# The process in the session's window: the shell of mux_start or of the
# resume unit.
mux_pane_pid() { # TOOL
	local p
	case "$1" in
		tmux) tmux list-panes -t "=$TMUX_SESSION" -F '#{pane_pid}' 2> /dev/null | head -n 1 ;;
		screen)
			p=$({ screen -ls 2> /dev/null || true; } | sed -nE "s/^[[:space:]]+([0-9]+)\.${TMUX_SESSION}[[:space:]].*/\1/p" | head -n 1)
			if [ -n "$p" ]; then pgrep -P "$p" | head -n 1; fi
			;;
	esac
}

# Is the session a window of this tool whose command has ended, so that it
# only waits for Enter? Its shell has no child process then.
mux_finished() { # TOOL
	local p
	p=$(mux_pane_pid "$1" || true)
	[ -n "$p" ] || return 1
	grep -qa 'Press Enter to close this window' "/proc/$p/cmdline" 2> /dev/null || return 1
	[ -z "$(pgrep -P "$p" || true)" ]
}

mux_kill() { # TOOL
	case "$1" in
		tmux) tmux kill-session -t "=$TMUX_SESSION" ;;
		screen) screen -S "$TMUX_SESSION" -X quit ;;
	esac > /dev/null 2>&1 || true
}

# The terminal type to attach with. tmux and screen need its terminfo entry,
# which a server often lacks (xterm-ghostty, xterm-kitty, ...). Prints
# nothing for a terminal they cannot use.
mux_term() {
	local t
	case "${TERM:-dumb}" in dumb | unknown) return 0 ;; esac
	if ! command -v tput > /dev/null; then
		echo "$TERM"
		return 0
	fi
	for t in "$TERM" xterm-256color; do
		if tput -T "$t" clear > /dev/null 2>&1 && tput -T "$t" cup 0 0 > /dev/null 2>&1; then
			echo "$t"
			return 0
		fi
	done
}

# The terminal to attach (MUX_TTY), and the operator's terminal to put into
# raw mode meanwhile (MUX_RAW_TTY). With a terminal as stdin, that terminal.
# Through "curl ... | sudo bash" (stdin is the pipe), sudo with use_pty (22.04,
# 24.04) and sudo-rs (26.04) run this script in a terminal of sudo's own. Both
# pass its output on, but not the keys: classic sudo does not read the
# operator's terminal while stdin is a pipe, so attach that terminal (that of
# the first parent process on another terminal). sudo-rs does read it, and a
# client there would lose keys to it; it passes them on to its own terminal
# when the operator's terminal is in raw mode. Without a terminal (cron,
# nohup, ssh without -t) both stay empty.
mux_tty() {
	local t mine p sid exe rs
	MUX_TTY='' MUX_RAW_TTY=''
	if [ -t 0 ]; then
		t=$(tty 2> /dev/null || true)
		if [ -c "$t" ] && [ "$t" != /dev/tty ]; then MUX_TTY=$t; fi
		return 0
	fi
	(: <> /dev/tty) 2> /dev/null || return 0
	mine=$(ps -o tty= -p $$ 2> /dev/null | tr -d ' ' || true)
	case "$mine" in '' | '?') return 0 ;; esac
	MUX_TTY=/dev/$mine
	# Only when sudo itself has the pipe as stdin; with a terminal as its stdin
	# (sudo -i, then curl | bash) sudo passes the keys on.
	sid=$(ps -o sid= -p $$ 2> /dev/null | tr -d ' ' || true)
	case "$(ps -o comm= -p "${sid:-0}" 2> /dev/null || true)" in sudo | sudo.ws | sudo-rs) ;; *) return 0 ;; esac
	case "$(readlink "/proc/$sid/fd/0" 2> /dev/null || true)" in /dev/pts/* | /dev/tty*) return 0 ;; esac
	p=$$
	while [ -n "$p" ] && [ "$p" -gt 1 ]; do
		t=$(ps -o tty= -p "$p" 2> /dev/null | tr -d ' ' || true)
		if [ -n "$t" ] && [ "$t" != '?' ] && [ "$t" != "$mine" ]; then break; fi
		t=''
		p=$(ps -o ppid= -p "$p" 2> /dev/null | tr -d ' ' || true)
	done
	[ -n "$t" ] && [ -c "/dev/$t" ] || return 0
	# sudo-rs (26.04: /usr/lib/cargo/bin/sudo, also named /usr/bin/sudo-rs) is
	# told apart from sudo by the path of the binary, which is not run for it.
	exe=$(readlink "/proc/$sid/exe" 2> /dev/null || true)
	rs=$(readlink -f /usr/bin/sudo-rs 2> /dev/null || true)
	if [ -n "$exe" ] && { [ "$exe" = "$rs" ] || [ "${exe##*/}" = sudo-rs ]; }; then
		MUX_RAW_TTY=/dev/$t
	else
		MUX_TTY=/dev/$t
	fi
}

# Attach this terminal (also when stdin is the curl pipe, B71). tmux refuses
# the name /dev/tty, so the terminal's own device, opened for reading and
# writing: tmux draws on the descriptor of its stdin, and on one opened only
# for reading (rc4 and rc5) it drew nothing. screen -d -r: a client of a
# dropped SSH connection may still count as attached. Returns 1 without a
# terminal, so that the caller names the attach command.
mux_attach() { # TOOL
	local rc=0 saved=''
	mux_tty
	[ -n "$MUX_TTY" ] || return 1
	if [ -n "$MUX_RAW_TTY" ]; then
		saved=$(stty -g < "$MUX_RAW_TTY" 2> /dev/null || true)
		stty raw -echo < "$MUX_RAW_TTY" 2> /dev/null || true
	fi
	# shellcheck disable=SC2094 # a terminal, not a file
	case "$1" in
		tmux) TERM=${MUX_TERM:-${TERM:-}} tmux attach-session -t "=$TMUX_SESSION" ;;
		screen) TERM=${MUX_TERM:-${TERM:-}} screen -d -r "$TMUX_SESSION" ;;
	esac 0<> "$MUX_TTY" 1>&0 2>&0 || rc=$?
	if [ -n "$saved" ]; then stty "$saved" < "$MUX_RAW_TTY" 2> /dev/null || true; fi
	return "$rc"
}

# Start the session; the window stays open after the command until Enter is
# pressed (with --yes at most 10 minutes: a caller such as "ssh -t ... --yes"
# must not wait for someone to press it), and the exit code is kept in RC_FILE.
mux_start() { # TOOL RC_FILE HINT ARGS...
	local tool=$1 rc_file=$2 hint=$3 v scope=() env_file=$STATE_DIR/.multiplexer-env close=
	shift 3
	if [ -n "$ASSUME_YES" ]; then close=600; fi
	# A tmux server that runs already gives a new session its own environment,
	# not this one: pass what the script reads, and unset what is not set here.
	# In a file, not on the command line (ps shows that to every user, and
	# SOURCE may hold a token).
	rm -f "$rc_file" "$env_file"
	(
		umask 077
		for v in PATH HOME LANG LC_ALL "${MUX_ENV[@]}"; do
			if [ -n "${!v+x}" ]; then printf 'export %s=%q\n' "$v" "${!v}"; else printf 'unset %s\n' "$v"; fi
		done > "$env_file"
		echo 'export MIAB_2604_MUX=1' >> "$env_file"
	) || return 1
	# trap : INT: Ctrl-C stops the command, but not this shell (bash ends
	# itself after a child that died of SIGINT), so the window stays open.
	# shellcheck disable=SC2016 # expanded by that bash
	local cmd=(bash -c '
trap : INT QUIT
rc_file=$1 hint=$2 env_file=$3 close=$4
shift 4
wait_enter() { if [ -n "$close" ]; then read -r -t "$close" _; else read -r _; fi; }
if ! . "$env_file"; then
	echo "Could not read $env_file. Press Enter to close this window."
	wait_enter
	exit 1
fi
rm -f "$env_file"
printf "%s\n\n" "$hint"
"$@"
rc=$?
(umask 077 && echo "$rc" > "$rc_file")
echo
echo "The command ended with exit code $rc. Press Enter to close this window${close:+ (it closes by itself after $close seconds, --yes)}."
wait_enter
exit "$rc"' mux "$rc_file" "$hint" "$env_file" "$close" bash "$SELF_FILE" "$@")
	case "$tool" in
		tmux)
			# In a scope of its own (like the resume unit): logind must not end the
			# tmux server with the SSH session (KillUserProcesses=yes).
			if command -v systemd-run > /dev/null 2>&1 && [ -d /run/systemd/system ]; then
				# Without --description the multi-line command becomes the scope's
				# description (systemd 249 of 22.04 even complains about it at every
				# daemon-reload, see tools/upgrade-in-place-to-2604.sh).
				scope=(systemd-run --scope --quiet --collect "--unit=$TMUX_SESSION-$$"
					"--description=Mail-in-a-Box migration to Ubuntu 26.04 (tmux session $TMUX_SESSION)" --)
				"${scope[@]}" tmux new-session -d -s "$TMUX_SESSION" "${cmd[@]}" < /dev/null && return 0
			fi
			tmux new-session -d -s "$TMUX_SESSION" "${cmd[@]}" < /dev/null && return 0
			;;
		screen) screen -dmS "$TMUX_SESSION" "${cmd[@]}" < /dev/null && return 0 ;;
	esac
	rm -f "$env_file"
	return 1
}

run_in_multiplexer() { # ARGS (the original arguments)
	[ -z "$NO_TMUX$CHECK_ONLY${RESUMED:-}${MIAB_2604_MUX:-}" ] || return 0
	[ -n "$SELF_FILE" ] || return 0
	in_multiplexer && return 0
	if trap -p HUP | grep -q "''"; then return 0; fi
	(: < /dev/tty) 2> /dev/null || return 0
	MUX_TERM=$(mux_term)
	if [ -z "$MUX_TERM" ]; then
		say "tmux cannot use this terminal (TERM=${TERM:-}); running without it."
		return 0
	fi
	local tool='' again rc rc_file=$STATE_DIR/.multiplexer-exit-code pre=''
	if command -v tmux > /dev/null; then
		tool=tmux
	else
		say "Installing tmux, so that this run survives a dropped SSH connection..."
		if install_tmux && command -v tmux > /dev/null; then
			tool=tmux
		elif command -v screen > /dev/null; then
			warn "Could not install tmux; using screen."
			tool=screen
		else
			warn "Could not install tmux."
			return 0
		fi
	fi
	if [ "$MUX_TERM" != "${TERM:-}" ]; then pre="TERM=$MUX_TERM "; fi
	if [ -n "${SUDO_USER:-}" ]; then pre+="sudo "; fi
	case "$tool" in
		tmux) again="${pre}tmux attach -t $TMUX_SESSION" ;;
		screen) again="${pre}screen -d -r $TMUX_SESSION" ;;
	esac
	if mux_has "$tool" && mux_finished "$tool"; then
		say "The window of an earlier run in the $tool session $TMUX_SESSION only waits for Enter"
		say "(its output is in $LOG_FILE). Closing it and starting this run."
		mux_kill "$tool"
		sleep 1
	fi
	if mux_has "$tool"; then
		say "Something still runs in the $tool session $TMUX_SESSION (an earlier run?)."
		say "This command is NOT started; attaching to that session instead."
		sleep 3
		mux_attach "$tool" || warn "Could not attach this terminal; attach with: $again"
		trap - EXIT
		say "This command was NOT run, because the $tool session $TMUX_SESSION was in use."
		say "Run it again when the run there has ended."
		exit 1
	fi
	local hint="This runs in the $tool session $TMUX_SESSION and goes on if the SSH connection drops.
Then ssh in again and run: $again"
	if [ "$tool" = tmux ]; then hint+="     (detach without stopping it: Ctrl-b d)"; else hint+="     (detach: Ctrl-a d)"; fi
	if ! mux_start "$tool" "$rc_file" "$hint" "$@"; then
		warn "Could not start a $tool session; continuing without it."
		return 0
	fi
	say "$hint"
	local attached=1
	mux_attach "$tool" || attached=''
	# The output stays in the session; this process ends here.
	trap - EXIT
	if mux_has "$tool"; then
		if [ -n "$attached" ]; then
			say "Detached. The run goes on in the $tool session $TMUX_SESSION; back to it with: $again"
		else
			warn "Could not attach this terminal. The run goes on in the $tool session $TMUX_SESSION; attach with: $again"
		fi
		exit 0
	fi
	rc=$(cat "$rc_file" 2> /dev/null || true)
	if ! [[ $rc =~ ^[0-9]+$ ]]; then
		say "The $tool session $TMUX_SESSION has ended (the output is in $LOG_FILE)."
		exit 1
	fi
	say "The run in the $tool session ended with exit code $rc (the output is in $LOG_FILE)."
	exit "$rc"
}

# ---------------------------------------------------------------------------
# Running things on the old box.

ssh_init() {
	OLD_USER=root
	OLD_HOST=$FROM
	if [[ $FROM == *@* ]]; then
		OLD_USER=${FROM%%@*}
		OLD_HOST=${FROM#*@}
	fi
	# An IPv6 address: ssh takes it without brackets (it does not remove
	# them), rsync's HOST:PATH only in brackets (B167).
	if [[ $OLD_HOST == \[*\] ]]; then OLD_HOST=${OLD_HOST:1:-1}; fi
	[ -n "$OLD_HOST" ] || die "--from needs a host name."
	SSH_TARGET="$OLD_USER@$OLD_HOST"
	RSYNC_TARGET=$SSH_TARGET
	if [[ $OLD_HOST == *:* ]]; then RSYNC_TARGET="$OLD_USER@[$OLD_HOST]"; fi

	local ctl=$STATE_DIR
	if [ -n "$CHECK_ONLY" ]; then ctl=$CHECK_TMP; fi
	SSH_ARGS=(-o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=30 -o ServerAliveCountMax=10
		-o StrictHostKeyChecking=accept-new
		# One multiplexed connection for everything: Mail-in-a-Box rate-limits
		# new SSH connections with "ufw limit" (6 per 30 seconds).
		-o ControlMaster=auto -o "ControlPath=$ctl/ssh-%C" -o ControlPersist=900)
	if [ -n "$SSH_PORT" ]; then SSH_ARGS+=(-p "$SSH_PORT"); fi
	# --check changes nothing: a new host key goes to a temporary file, not to ~/.ssh/known_hosts.
	if [ -n "$CHECK_ONLY" ]; then SSH_ARGS+=(-o "UserKnownHostsFile=$ctl/known_hosts ~/.ssh/known_hosts"); fi
	if [ -n "$SSH_KEY" ]; then
		[ -r "$SSH_KEY" ] || die "Cannot read the SSH key $SSH_KEY."
		SSH_ARGS+=(-i "$SSH_KEY" -o IdentitiesOnly=yes)
	fi

	# rsync's -e takes one string, quoted with single quotes.
	local a
	RSYNC_RSH=ssh
	for a in "${SSH_ARGS[@]}"; do
		[[ $a != *\'* ]] || die "SSH options must not contain single quotes: $a"
		RSYNC_RSH+=" '$a'"
	done

	if [ "$OLD_USER" = root ]; then
		REMOTE_SUDO=
		RSYNC_PATH=rsync
	else
		REMOTE_SUDO="sudo -n "
		RSYNC_PATH="sudo -n rsync"
	fi

	say "Connecting to $SSH_TARGET..."
	if ! old_side ssh "${SSH_ARGS[@]}" "$SSH_TARGET" true < /dev/null; then
		die "Cannot log in to $SSH_TARGET with SSH (key authentication, no password prompts).
Set up the key login for root of THIS machine first:
  ssh-keygen -t ed25519                (here, as root; accept the defaults)
  cat /root/.ssh/id_ed25519.pub        (copy this line)
  on $OLD_HOST: append the line to /root/.ssh/authorized_keys
  test it here: ssh ${SSH_PORT:+-p $SSH_PORT }$SSH_TARGET true
Or give another key with --ssh-key, or use a user with passwordless sudo: --from USER@$OLD_HOST."
	fi
	if [ -n "$REMOTE_SUDO" ] && ! old_side ssh "${SSH_ARGS[@]}" "$SSH_TARGET" "sudo -n true" < /dev/null; then
		die "$OLD_USER on $OLD_HOST cannot use sudo without a password (sudo -n).
Allow it, e.g. with '$OLD_USER ALL=(ALL) NOPASSWD:ALL' in /etc/sudoers.d/, or log in as root."
	fi
}

ssh_from_state() {
	FROM=$(state_get FROM)
	[ -n "$FROM" ] || die "No old box is recorded in $STATE_FILE."
	SSH_KEY=${SSH_KEY:-$(state_get SSH_KEY)}
	SSH_PORT=${SSH_PORT:-$(state_get SSH_PORT)}
	ssh_init
}

ssh_close() {
	if [ ${#SSH_ARGS[@]} -gt 0 ] && [ -n "$SSH_TARGET" ]; then
		ssh "${SSH_ARGS[@]}" -O exit "$SSH_TARGET" > /dev/null 2>&1 || true
	fi
}

# Run a bash script (given as a string) as root on the old box. Further
# arguments are NAME=VALUE pairs that are set as variables for the script.
# The script is wrapped in a function so that bash has read all of it before
# anything runs, and it runs in / with stdin from /dev/null.
script_with_vars() {
	local body=$1 kv
	shift
	for kv in "$@"; do printf '%s=%q\n' "${kv%%=*}" "${kv#*=}"; done
	printf '__migrate() {\n%s\n}\ncd / && __migrate < /dev/null\n' "$body"
}

# shellcheck disable=SC2029 # REMOTE_SUDO is meant to expand here
remote_bash() {
	script_with_vars "$@" | old_side ssh "${SSH_ARGS[@]}" "$SSH_TARGET" "${REMOTE_SUDO}bash -s"
}

local_bash() {
	script_with_vars "$@" | bash -s
}

# Run one command line as root on the old box.
# shellcheck disable=SC2029 # the command line is built here on purpose
remote() {
	old_side ssh "${SSH_ARGS[@]}" "$SSH_TARGET" "$REMOTE_SUDO$1" < /dev/null
}

# Read KEY=VALUE lines into the associative array named by $1.
load_kv() {
	local -n _arr=$1
	local k v
	while IFS='=' read -r k v; do
		# shellcheck disable=SC2004 # associative array: the key must be expanded
		if [[ $k =~ ^[A-Z][A-Z0-9_]*$ ]]; then _arr[$k]=$v; fi
	done
}

# The forms of a host name, of addresses and of a systemd unit name.
HOSTNAME_FORM='^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$'
IPV4_FORM='^([0-9]{1,3}\.){3}[0-9]{1,3}$'
IPV6_FORM='^[0-9A-Fa-f.:]*:[0-9A-Fa-f.:]*$'
UNIT_FORM='[-A-Za-z0-9:_.@\\]+'

# An absolute path of letters, digits and . _ - / without . or .. in it, not /.
storage_root_ok() {
	[[ $1 =~ ^/[A-Za-z0-9._/-]+$ && $1 =~ [^/] && ! $1 =~ (^|/)\.\.?(/|$) ]]
}

# The values that the scripts below report about the old box, and the form each
# must have (B154). The old box may be the very reason for the move (broken
# into), and its values are used here as root: in arithmetic (where bash runs a
# $(...) found in a value), in /etc/mailinabox.conf (which setup sources), in
# paths and in commands. Returns 0 for the right form, 3 for a key that no
# script reports, 4 for a value that is only shown or compared (any form; its
# control characters are replaced), anything else for a wrong form.
old_value_ok() { # KEY VALUE
	local v=$2 units="^($UNIT_FORM( $UNIT_FORM)*)?\$"
	case "$1" in
		EPOCH | NC_DB_BYTES | POSTQUEUE | QUEUE_TOTAL | QUEUE_LOCAL | QUEUE_REMOTE | SIZE_TOTAL | SIZE_OWNCLOUD_BACKUP \
			| SIZE_BACKUP_CACHE | SIZE_BACKUP_ENCRYPTED | FILES_TOTAL | FILES_OWNCLOUD)
			[[ $v =~ ^(0|[1-9][0-9]{0,17})?$ ]] ;;
		HAS_CONF | NC_MAINTENANCE | NC_APPSTORE | BACKUP_RUNNING | APT_BUSY | HAS_BACKUP_SSH_KEY | HAS_ZPUSH | HAS_MUNIN)
			[[ $v =~ ^[01]?$ ]] ;;
		MACHINE_ID) [[ $v =~ ^[A-Za-z0-9]*$ ]] ;;
		NC_VERSION) [[ $v =~ ^[0-9.]*$ ]] ;;
		# A path below /usr/share/zoneinfo, given to timedatectl.
		TIMEZONE) [[ $v =~ ^([A-Za-z0-9_][A-Za-z0-9_+.-]*(/[A-Za-z0-9_][A-Za-z0-9_+.-]*)*)?$ ]] ;;
		ACTIVE_UNITS) [[ $v =~ $units ]] ;;
		CONF_STORAGE_ROOT) [ -z "$v" ] || storage_root_ok "$v" ;;
		CONF_STORAGE_USER) [[ $v =~ ^([a-z_][a-z0-9_-]{0,31})?$ ]] ;;
		CONF_PRIMARY_HOSTNAME) [ -z "$v" ] || [[ $v =~ $HOSTNAME_FORM ]] ;;
		CONF_MTA_STS_MODE) [[ $v =~ ^(enforce|testing|none)?$ ]] ;;
		# FINGERPRINT_SCRIPT's counts and key fingerprints as well: compare_fingerprints
		# only does arithmetic on them after checking that they are numbers.
		OS_ID | OS_VERSION | NTP_SYNC | RSYNC_VERSION | PHP_VERSIONS | MIAB_DIR | MIAB_VERSION | NC_EXTRA_APPS \
			| BACKUP_TARGET | CONF_PUBLIC_IP | CONF_PUBLIC_IPV6 | USERS | ALIASES | MAILBOXES | MESSAGES | SIEVE_SCRIPTS \
			| DKIM_KEY | DNSSEC_KEYS | TLS_KEY | BACKUP_KEY | LE_ACCOUNTS | BAYES_SPAM | BAYES_HAM | NC_ACCOUNTS | NC_CARDS \
			| NC_EVENTS)
			return 4 ;;
		*) return 3 ;;
	esac
}

# Check the values of the old box in the associative array named by $1 right
# after load_kv, and stop at a value of the wrong form. Keys that no script
# reports (e.g. other settings of the old /etc/mailinabox.conf) are dropped,
# so that nothing uses them unchecked. In values that are only shown, control
# characters (terminal escapes) become "?".
check_old_values() { # ARRAY
	local -n _vals=$1
	local k v rc what
	for k in "${!_vals[@]}"; do
		v=${_vals[$k]}
		rc=0
		old_value_ok "$k" "$v" || rc=$?
		case "$rc" in
			0) ;;
			3) unset "_vals[$k]" ;;
			4)
				# shellcheck disable=SC2004 # associative array: the key must be expanded
				_vals[$k]=${v//[[:cntrl:]]/?}
				;;
			*)
				what=$k
				if [[ $k == CONF_* ]]; then what="${k#CONF_} in its /etc/mailinabox.conf"; fi
				die "The old box reported a value of an unexpected form for $what: $(printf '%q' "$v")
Values from the old box are used here as root (in calculations, in /etc/mailinabox.conf,
in paths and commands), so only the form that Mail-in-a-Box itself gives is taken.
Check the old box (a setting: correct it there) and run the command again."
				;;
		esac
	done
}

# The PIDs of a running Mail-in-a-Box backup: a python running
# management/backup.py, or duplicity. From /proc and not with pgrep -f, which
# also matches any command line that only names them (the checking shell, a
# grep, an editor). Keep in sync with tools/upgrade-in-place-to-2604.sh.
BACKUP_PIDS_SCRIPT=$(cat <<'EOF'
for f in /proc/[0-9]*/cmdline; do
	a=()
	mapfile -d '' -t -n 3 a 2> /dev/null < "$f" || continue
	case "${a[0]:-}" in python* | */python* | duplicity | */duplicity) ;; *) continue ;; esac
	for x in "${a[@]}"; do
		case "$x" in
			management/backup.py | */management/backup.py | duplicity | */duplicity)
				f=${f#/proc/}
				echo "${f%/cmdline}"
				break
				;;
		esac
	done
done
EOF
)

# Facts about the old box. Cheap, runs on every start.
FACTS_SCRIPT="backup_pids() {
$BACKUP_PIDS_SCRIPT
}
$(cat <<'EOF'
. /etc/os-release 2> /dev/null || true
echo "OS_ID=${ID:-unknown}"
echo "OS_VERSION=${VERSION_ID:-unknown}"
echo "MACHINE_ID=$(cat /etc/machine-id 2> /dev/null)"
echo "EPOCH=$(date +%s)"
echo "NTP_SYNC=$(timedatectl show -p NTPSynchronized --value 2> /dev/null)"
echo "TIMEZONE=$(timedatectl show -p Timezone --value 2> /dev/null)"
echo "RSYNC_VERSION=$(rsync --version 2> /dev/null | sed -n '1s/^rsync *version *\([^ ]*\).*/\1/p')"
echo "PHP_VERSIONS=$(ls /etc/php 2> /dev/null | tr '\n' ' ')"
if [ ! -f /etc/mailinabox.conf ]; then
	echo "HAS_CONF=0"
	return 0
fi
echo "HAS_CONF=1"
sed -n 's/^\([A-Z_][A-Z0-9_]*\)=\(.*\)$/CONF_\1=\2/p' /etc/mailinabox.conf
SR=$(sed -n 's/^STORAGE_ROOT=//p' /etc/mailinabox.conf)

# The setup directory, from the "mailinabox" start script that setup writes.
d=$(sed -n 's/^cd //p' /usr/local/bin/mailinabox 2> /dev/null | head -n 1)
[ -n "$d" ] || d=/root/mailinabox
echo "MIAB_DIR=$d"
echo "MIAB_VERSION=$(git -c safe.directory='*' -C "$d" describe --always --tags 2> /dev/null)"

cfg=$SR/owncloud/config.php
if [ -f "$cfg" ]; then
	echo "NC_VERSION=$(sed -n "s/^[[:space:]]*'version'[[:space:]]*=>[[:space:]]*'\([0-9.]*\)'.*/\1/p" "$cfg" | head -n 1)"
	if grep -Eq "'maintenance'[[:space:]]*=>[[:space:]]*true" "$cfg"; then echo "NC_MAINTENANCE=1"; fi
	if grep -Eq "'appstoreenabled'[[:space:]]*=>[[:space:]]*false" "$cfg"; then echo "NC_APPSTORE=0"; else echo "NC_APPSTORE=1"; fi
fi
echo "NC_DB_BYTES=$(stat -c %s "$SR/owncloud/owncloud.db" 2> /dev/null || echo 0)"
# Nextcloud apps that are neither shipped with Nextcloud nor installed by
# Mail-in-a-Box live in /usr/local/lib/owncloud/apps, outside $STORAGE_ROOT.
if [ -f /usr/local/lib/owncloud/core/shipped.json ] && command -v python3 > /dev/null; then
	echo "NC_EXTRA_APPS=$(python3 -I - <<'PY' 2> /dev/null
import json, os
d = "/usr/local/lib/owncloud"
with open(d + "/core/shipped.json", encoding="utf-8") as f:
	s = json.load(f)
miab = ("contacts", "calendar", "user_external")
known = set(s.get("shippedApps", [])) | set(s.get("alwaysEnabled", [])) | set(miab)
def is_miab(a):
	# Older MIAB versions unpacked GitHub source archives next to the apps,
	# leaving directories like contacts-5.5.3 or calendar-4.7.6 behind.
	return any(a.startswith(m + "-") and a[len(m) + 1:][:1].isdigit() for m in miab)
print(" ".join(sorted(a for a in os.listdir(d + "/apps") if a not in known and not is_miab(a) and os.path.isdir(os.path.join(d, "apps", a)))))
PY
)"
fi

# Backup target (credentials in URLs masked).
echo "BACKUP_TARGET=$(sed -n 's/^target:[[:space:]]*//p' "$SR/backup/custom.yaml" 2> /dev/null | head -n 1 | sed 's#//[^/@]*@#//***@#')"

# Messages waiting in the Postfix queue live in /var/spool/postfix, not in $STORAGE_ROOT.
echo "POSTQUEUE=$(find /var/spool/postfix/deferred /var/spool/postfix/active /var/spool/postfix/incoming /var/spool/postfix/hold /var/spool/postfix/maildrop -type f 2> /dev/null | wc -l)"
if [ -n "$(backup_pids)" ]; then echo "BACKUP_RUNNING=1"; else echo "BACKUP_RUNNING=0"; fi
# A package run: the units of apt-daily (oneshot: "activating" while they run,
# B254), or anything that holds a dpkg or apt lock, such as apt or dpkg by
# hand (apt_locks_free, sent along by read_old_facts; only with a python3 that works).
if systemctl is-active apt-daily.service apt-daily-upgrade.service 2> /dev/null | grep -Eqx 'active|activating|reloading|deactivating' \
	|| pgrep -f 'bin/unattended-upgrade( |$)' > /dev/null \
	|| { python3 -I -c 'import fcntl' > /dev/null 2>&1 && ! apt_locks_free; }; then
	echo "APT_BUSY=1"
fi

# Units to stop for the switch-over, in this order: the timers that start
# package updates (whose postinst scripts restart services), cron (backups,
# Nextcloud cron), the services that serve users or write to $STORAGE_ROOT,
# and the socket units that would start one of them again on the next
# connection (e.g. dovecot.socket).
cand="apt-daily.timer apt-daily-upgrade.timer anacron.timer cron.service mailinabox.service nginx.service"
cand="$cand $(systemctl list-units --type=service --state=active --no-legend --plain 'php*-fpm.service' 2> /dev/null | awk '{print $1}' | tr '\n' ' ')"
cand="$cand postfix.service $(systemctl list-units --type=service --state=active --no-legend --plain 'postfix@*.service' 2> /dev/null | awk '{print $1}' | tr '\n' ' ')"
cand="$cand spampd.service postgrey.service opendkim.service opendmarc.service dovecot.service"
for sock in $(systemctl list-units --type=socket --state=active --no-legend --plain 2> /dev/null | awk '{print $1}'); do
	for t in $(systemctl show -p Triggers --value "$sock" 2> /dev/null); do
		case " $cand " in *" $t "*) cand="$cand $sock"; break ;; esac
	done
done
s=
for u in $cand; do
	if systemctl is-active --quiet "$u" 2> /dev/null; then s="$s $u"; fi
done
echo "ACTIVE_UNITS=${s# }"
if [ -f /root/.ssh/id_rsa_miab ]; then echo "HAS_BACKUP_SSH_KEY=1"; fi
if [ -d /var/lib/z-push ]; then echo "HAS_ZPUSH=1"; fi
if [ -d /var/lib/munin ]; then echo "HAS_MUNIN=1"; fi
EOF
)"

# Size and number of files of $STORAGE_ROOT and of the parts that may be left
# out. Slow on big boxes. A $STORAGE_ROOT that is a symbolic link (to another
# volume) is measured where it points: du does not follow a link it is given
# (B163).
SIZE_SCRIPT=$(cat <<'EOF'
r=$(readlink -f -- "$SR") && [ -n "$r" ] && SR=$r
sz() { if [ -e "$1" ]; then du -s -B1 "$1" 2> /dev/null | cut -f1; else echo 0; fi; }
nf() { if [ -e "$1" ]; then du -s --inodes "$1" 2> /dev/null | cut -f1; else echo 0; fi; }
echo "SIZE_TOTAL=$(sz "$SR")"
echo "SIZE_OWNCLOUD_BACKUP=$(sz "$SR/owncloud-backup")"
echo "SIZE_BACKUP_CACHE=$(sz "$SR/backup/cache")"
echo "SIZE_BACKUP_ENCRYPTED=$(sz "$SR/backup/encrypted")"
echo "FILES_TOTAL=$(nf "$SR")"
echo "FILES_OWNCLOUD=$(nf "$SR/owncloud")"
EOF
)

# The Postfix queue: how many messages wait for a local mailbox of the box
# itself, how many for other servers.
QUEUE_SCRIPT=$(cat <<'EOF'
if ! command -v python3 > /dev/null; then
	echo "QUEUE_TOTAL=$(find /var/spool/postfix/deferred /var/spool/postfix/active /var/spool/postfix/incoming /var/spool/postfix/hold /var/spool/postfix/maildrop -type f 2> /dev/null | wc -l)"
	return 0
fi
postqueue -j 2> /dev/null | python3 -I -c '
import json, sqlite3, sys
dom = set()
try:
	c = sqlite3.connect("file:%s?mode=ro" % sys.argv[1], uri=True)
	for (e,) in c.execute("SELECT email FROM users UNION SELECT source FROM aliases"):
		if "@" in e:
			dom.add(e.rsplit("@", 1)[1].lower())
except Exception:
	pass
t = l = 0
for line in sys.stdin:
	try:
		m = json.loads(line)
	except ValueError:
		continue
	t += 1
	if any(r.get("address", "").rsplit("@", 1)[-1].lower() in dom for r in m.get("recipients", [])):
		l += 1
print("QUEUE_TOTAL=%d" % t)
print("QUEUE_LOCAL=%d" % l)
print("QUEUE_REMOTE=%d" % (t - l))
' "$SR/mail/users.sqlite"
EOF
)

# Processes that still use $SR: a file open there, the working directory there
# (interactive shells excepted), or a known job (backup, Nextcloud cron, ...).
# cron.service has KillMode=process, so stopping cron does not end its jobs.
# /proc/PID/fd and cwd show resolved paths: a $SR that is a symbolic link is
# resolved first (B163).
QUIET_SCRIPT=$(cat <<'EOF'
r=$(readlink -f -- "$SR") && [ -n "$r" ] && SR=$r
pat='cron\.php|daily_tasks|management/backup\.py|/usr/bin/duplicity|sa-learn|owncloud/occ'
{
	find /proc/[0-9]*/fd -maxdepth 1 \( -lname "$SR" -o -lname "$SR/*" \) 2> /dev/null | cut -d/ -f3 | sed 's/$/ 1fd/'
	pgrep -f "$pat" | sed 's/$/ 2job/'
	find /proc/[0-9]*/cwd -maxdepth 0 \( -lname "$SR" -o -lname "$SR/*" \) 2> /dev/null | cut -d/ -f3 | sed 's/$/ 3cwd/'
} | sort -k1,1n -k2,2 | awk '!seen[$1]++' | while read -r pid why; do
	[ "$pid" != "$$" ] || continue
	comm=$(cat "/proc/$pid/comm" 2> /dev/null) || continue
	case "$comm" in nsd) continue ;; esac
	if [ "$why" = 3cwd ]; then
		case "$comm" in bash | sh | dash | zsh | fish | tmux* | screen | sudo | su | login | sshd) continue ;; esac
	fi
	echo "BUSY $pid ${why#?} $comm: $(tr '\0' ' ' < "/proc/$pid/cmdline" 2> /dev/null | cut -c1-150)"
done
EOF
)

# State of the units stopped on the old box: which are active, and when each
# was last started (changes if it was started again in between, even if it
# stopped again).
OLD_STATUS_SCRIPT=$(cat <<'EOF'
for u in $UNITS; do
	if systemctl is-active --quiet "$u" 2> /dev/null; then echo "ACTIVE $u"; fi
	echo "STAMP $u $(systemctl show -p ActiveEnterTimestampMonotonic --value "$u" 2> /dev/null)"
done
EOF
)

# Mask the units in /run (gone after a reboot), stop them, report the units
# that could not be masked (unit files in /etc/systemd/system take precedence).
OLD_STOP_SCRIPT=$(cat <<'EOF'
for u in $UNITS; do
	systemctl mask --runtime --quiet "$u" 2> /dev/null || true
	if [ "$(systemctl is-enabled "$u" 2> /dev/null)" != masked-runtime ]; then echo "NOMASK $u"; fi
done
systemctl stop $UNITS || echo "STOPFAILED"
EOF
)

# --rollback: set virtual_transport back to VT (if given) and stop a Postfix
# that runs outside systemd (both from the queue hint in handle_old_queue).
OLD_POSTFIX_RESET_SCRIPT=$(cat <<'EOF'
if [ -n "$VT" ] && command -v postconf > /dev/null; then
	cur=$(postconf -h virtual_transport 2> /dev/null || true)
	if [ "$cur" != "$VT" ]; then postconf -e "virtual_transport = $VT" && echo "VTFIXED $cur"; fi
fi
if command -v postfix > /dev/null && postfix status > /dev/null 2>&1 \
	&& ! systemctl is-active --quiet postfix@-.service && ! systemctl is-active --quiet postfix.service; then
	postfix stop > /dev/null 2>&1 && echo "PFSTOPPED"
fi
true
EOF
)

OLD_START_SCRIPT=$(cat <<'EOF'
for u in $UNITS; do systemctl unmask --runtime --quiet "$u" 2> /dev/null || true; done
systemctl start $START
EOF
)

# Counts and key fingerprints of a $STORAGE_ROOT. Runs on the old box after its
# services were stopped and on this box at the end, and the results are compared.
FINGERPRINT_SCRIPT=$(cat <<'EOF'
q() { if [ -f "$1" ]; then sqlite3 -readonly "$1" "$2" 2> /dev/null || echo "-"; else echo "-"; fi; }
h() { if [ -f "$1" ]; then sha256sum < "$1" | cut -c1-16; else echo "-"; fi; }
db=$SR/mail/users.sqlite
echo "USERS=$(q "$db" 'SELECT count(*) FROM users;')"
echo "ALIASES=$(q "$db" 'SELECT count(*) FROM aliases;')"
echo "MAILBOXES=$(find "$SR/mail/mailboxes" -mindepth 2 -maxdepth 2 -type d 2> /dev/null | wc -l)"
echo "MESSAGES=$(find "$SR/mail/mailboxes" -type f \( -path '*/cur/*' -o -path '*/new/*' \) 2> /dev/null | wc -l)"
echo "SIEVE_SCRIPTS=$(find "$SR/mail/sieve" -type f -name '*.sieve' 2> /dev/null | wc -l)"
echo "DKIM_KEY=$(h "$SR/mail/dkim/mail.private")"
if ls "$SR"/dns/dnssec/*.private > /dev/null 2>&1; then
	echo "DNSSEC_KEYS=$(cat "$SR"/dns/dnssec/*.private | sha256sum | cut -c1-16)"
else
	echo "DNSSEC_KEYS=-"
fi
echo "TLS_KEY=$(h "$SR/ssl/ssl_private_key.pem")"
echo "BACKUP_KEY=$(h "$SR/backup/secret_key.txt")"
echo "LE_ACCOUNTS=$(find "$SR/ssl/lets_encrypt/accounts" -name regr.json 2> /dev/null | wc -l)"
if id spampd > /dev/null 2>&1 && command -v sa-learn > /dev/null; then
	m=$(runuser -u spampd -- sa-learn --dump magic 2> /dev/null || true)
	echo "BAYES_SPAM=$(echo "$m" | awk '/non-token data: nspam/ {print $3}')"
	echo "BAYES_HAM=$(echo "$m" | awk '/non-token data: nham/ {print $3}')"
fi
nc=$SR/owncloud/owncloud.db
p=$(sed -n "s/^[[:space:]]*'dbtableprefix'[[:space:]]*=>[[:space:]]*'\([A-Za-z0-9_]*\)'.*/\1/p" "$SR/owncloud/config.php" 2> /dev/null | head -n 1)
p=${p:-oc_}
echo "NC_ACCOUNTS=$(q "$nc" "SELECT count(*) FROM ${p}accounts;")"
# Only the users' own address books: Nextcloud keeps a system address book of
# all accounts (principals/system/system) that newer versions fill differently.
echo "NC_CARDS=$(q "$nc" "SELECT count(*) FROM ${p}cards c JOIN ${p}addressbooks a ON c.addressbookid = a.id WHERE a.principaluri NOT LIKE 'principals/system/%';")"
# Only objects of real calendars that are not in the trash: the cached objects
# of webcal subscriptions (calendartype 1, calendarid is a subscription id) and
# the trash change with Nextcloud's background jobs (calendartype and the
# deleted_at columns exist since Nextcloud 22; the old box runs 26 or later).
echo "NC_EVENTS=$(q "$nc" "SELECT count(*) FROM ${p}calendarobjects o JOIN ${p}calendars c ON o.calendarid = c.id AND o.calendartype = 0 WHERE c.uri <> 'contact_birthdays' AND o.deleted_at IS NULL AND c.deleted_at IS NULL;")"
EOF
)

# Parks file owners at ID + offset (shift), or maps parked owners to this
# machine's IDs by the user/group names of the old box (map). Usage:
#   python3 -c "$UIDMAP_PY" shift|map ROOT OFFSET OLD_PASSWD OLD_GROUP [SKIP,NAMES]
# SKIP,NAMES are entries directly below ROOT that are left alone.
UIDMAP_PY=$(cat <<'EOF'
import grp, os, pwd, stat, sys

mode, root, offset = sys.argv[1], sys.argv[2], int(sys.argv[3])
skip = set(x for x in (sys.argv[6] if len(sys.argv) > 6 else "").split(",") if x)

def table(fn):
	t = {}
	with open(fn, encoding="utf-8", errors="replace") as f:
		for line in f:
			p = line.rstrip("\n").split(":")
			if len(p) >= 3 and p[2].isdigit():
				t.setdefault(int(p[2]), p[0])
	return t

old = {"user": table(sys.argv[4]), "group": table(sys.argv[5])}

def new_id(kind, name):
	try:
		return pwd.getpwnam(name).pw_uid if kind == "user" else grp.getgrnam(name).gr_gid
	except KeyError:
		return None

def name_here(kind, i):
	try:
		return pwd.getpwuid(i).pw_name if kind == "user" else grp.getgrgid(i).gr_name
	except KeyError:
		return None

cache = {"user": {}, "group": {}}
unmapped = {}
changes = {}

def target(kind, i):
	c = cache[kind]
	if i in c:
		return c[i]
	if mode == "shift":
		name = old[kind].get(i)
		# Root, and IDs that already belong to the same name here (mail, www-data, ...), stay.
		if i == 0 or i >= offset or (name is not None and new_id(kind, name) == i):
			r = (i, None)
		else:
			r = (i + offset, None)
	else:
		if i < offset:
			r = (i, None)
		else:
			o = i - offset
			name = old[kind].get(o)
			n = new_id(kind, name) if name is not None else None
			if n is not None:
				r = (n, None)
				changes[(kind, name, o, n)] = True
			else:
				label = "%s %s (old ID %d)" % (kind, name if name else "<no name>", o)
				here = name_here(kind, o)
				if here is not None:
					# The old number belongs to another account here: do not hand it the files.
					r = (0, "%s: does not exist here and ID %d is '%s' here, set to root" % (label, o, here))
				else:
					r = (o, "%s: does not exist here, kept the old number (unused here)" % label)
	c[i] = r
	return r

total = changed = errors = 0

def visit(path):
	global total, changed, errors
	try:
		st = os.lstat(path)
	except OSError as e:
		errors += 1
		print("  cannot stat %s: %s" % (path, e))
		return
	total += 1
	u, ux = target("user", st.st_uid)
	g, gx = target("group", st.st_gid)
	for x in (ux, gx):
		if x:
			unmapped[x] = unmapped.get(x, 0) + 1
	if (u, g) != (st.st_uid, st.st_gid):
		try:
			os.chown(path, u, g, follow_symlinks=False)
			# chown clears setuid/setgid bits, put them back: through a descriptor
			# of the file that lstat saw (device and inode), as a link put into
			# the path meanwhile would be followed by a chmod by path (B166).
			if (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)) and st.st_mode & (stat.S_ISUID | stat.S_ISGID):
				fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
				try:
					fst = os.fstat(fd)
					if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
						raise OSError("it changed while it was looked at, mode not restored")
					os.fchmod(fd, stat.S_IMODE(st.st_mode))
				finally:
					os.close(fd)
			changed += 1
		except OSError as e:
			errors += 1
			print("  cannot chown %s: %s" % (path, e))
	if total % 250000 == 0:
		print("  ... %d entries" % total, flush=True)

visit(root)
stack = [root]
while stack:
	d = stack.pop()
	try:
		it = os.scandir(d)
	except OSError as e:
		errors += 1
		print("  cannot list %s: %s" % (d, e))
		continue
	with it:
		for e in it:
			if d == root and e.name in skip:
				continue
			visit(e.path)
			try:
				if e.is_dir(follow_symlinks=False):
					stack.append(e.path)
			except OSError:
				pass

print("  %d entries checked, %d changed, %d errors." % (total, changed, errors))
for kind, name, o, n in sorted(changes):
	if o != n:
		print("  %s %s: %d -> %d" % (kind, name, o, n))
for x, cnt in sorted(unmapped.items()):
	print("  NOT MAPPED: %s; %d entries" % (x, cnt))
sys.exit(1 if errors else 0)
EOF
)

# Local changes to Roundcube: plugin directories that setup does not install,
# and the plugin list and other settings of config/config.inc.php that differ
# from what setup writes ("check"), or that the Roundcube after setup does
# not have ("verify", which also writes the file for System Status). Keep
# in sync with the other tool (tests/fork/roundcube-local.py compares the
# copies of tools/upgrade-in-place-to-2604.sh and tools/migrate-to-2604.sh).
ROUNDCUBE_PY=$(cat <<'EOF'
import json, os, re, sys, time, unicodedata

# Roundcube's own plugins (1.6 and 1.7) and the three that setup adds.
SETUP_PLUGIN_DIRS = set("""acl additional_message_headers archive attachment_reminder autologon autologout
database_attachments debug_logger emoticons enigma example_addressbook filesystem_attachments help
hide_blockquote http_authentication identicon identity_select jqueryui krb_authentication managesieve
markasjunk markdown_editor new_user_dialog new_user_identity newmail_notifier password reconnect
redundant_attachments show_additional_headers squirrelmail_usercopy subscriptions_option userinfo
vcard_attachments virtuser_file virtuser_query zipdownload persistent_login html5_notifier carddav""".split())
# The settings that setup writes into config/config.inc.php (setup/webmail.sh,
# normalized as by norm()). None: the value is the box's own (its key, name,
# paths, the support link of upstream or this fork).
SETUP_SETTINGS = {
	"log_dir": "'/var/log/roundcubemail/'",
	"temp_dir": "'/var/tmp/roundcubemail/'",
	"db_dsnw": None,
	"imap_host": "'ssl://localhost:993'",
	"imap_conn_options": "array('ssl'=>array('verify_peer'=>false,'verify_peer_name'=>false))",
	"imap_timeout": "15",
	"smtp_host": "'tls://127.0.0.1'",
	"smtp_conn_options": "array('ssl'=>array('verify_peer'=>false,'verify_peer_name'=>false))",
	"support_url": None,
	"product_name": None,
	"cipher_method": "'AES-256-CBC'",
	"des_key": None,
	"plugins": "array('html5_notifier','archive','zipdownload','password','managesieve','jqueryui','persistent_login','carddav')",
	"skin": "'elastic'",
	"login_autocomplete": "2",
	"login_username_filter": "'email'",
	"password_charset": "'UTF-8'",
	"junk_mbox": "'Spam'",
	"session_path": "'/mail/'",
	"session_samesite": "'Strict'",
	"quota_zero_as_unlimited": "true",
	"skin_logo": None,
}
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")
MAX_ITEMS = 100


def shown(s, n=120):
	# Text for the terminal, the report and System Status: control and format
	# characters (escape sequences, bidi overrides) become "?".
	s = "".join("?" if unicodedata.category(c)[0] == "C" else c for c in s)
	return s if len(s) <= n else s[:n - 3] + "..."


class Unreadable(Exception):
	pass


def statements(text):
	# The PHP statements of the file, normalized: comments removed, white space
	# only where two words meet, strings as written. Returns (line, text) pairs.
	out, cur, line, start, depth, i, n = [], [], 1, None, 0, 0, len(text)
	space = False

	def add(tok):
		nonlocal space, start
		if start is None:
			start = line
		if space and cur and re.match(r"[\w$]", tok[0]) and re.match(r"[\w$]", cur[-1][-1]):
			cur.append(" ")
		space = False
		cur.append(tok)

	def flush():
		nonlocal cur, start, space
		s = "".join(cur)
		s = re.sub(r",([)\]])", r"\1", s)
		if s:
			out.append((start, s))
		cur, start, space = [], None, False

	php = False
	while i < n:
		if not php:
			j = text.find("<?php", i)
			rest = text[i:] if j < 0 else text[i:j]
			if rest.strip():
				raise Unreadable("text outside of PHP (line %d)" % (line + rest[:len(rest) - len(rest.lstrip())].count("\n")))
			line += rest.count("\n")
			if j < 0:
				break
			i, php = j + 5, True
			continue
		c = text[i]
		if text.startswith("?>", i):
			flush()
			i, php = i + 2, False
			continue
		if c == "\n":
			line += 1
			space = True
			i += 1
		elif c.isspace():
			space = True
			i += 1
		elif c == "#" or text.startswith("//", i):
			j = text.find("\n", i)
			k = text.find("?>", i)
			if k >= 0 and (j < 0 or k < j):
				i = k
			else:
				i = n if j < 0 else j
			space = True
		elif text.startswith("/*", i):
			j = text.find("*/", i + 2)
			if j < 0:
				raise Unreadable("a comment that does not end (line %d)" % line)
			line += text.count("\n", i, j)
			i, space = j + 2, True
		elif text.startswith("<<<", i):
			raise Unreadable("a heredoc string (line %d)" % line)
		elif c in "'\"":
			j = i + 1
			while j < n and text[j] != c:
				j += 2 if text[j] == "\\" else 1
			if j >= n:
				raise Unreadable("a string that does not end (line %d)" % line)
			tok = text[i:j + 1]
			add(tok)
			line += tok.count("\n")
			i = j + 1
		elif c == ";" and depth == 0:
			flush()
			i += 1
		else:
			if c in "([{":
				depth += 1
			elif c in ")]}":
				depth -= 1
			m = re.match(r"[\w$]+", text[i:])
			tok = m.group(0) if m else c
			add(tok)
			i += len(tok)
	if depth != 0 or (cur and "".join(cur).strip()):
		raise Unreadable("a statement without its end at the end of the file")
	return out


SETTING_RE = re.compile(r"^\$config\[(['\"])([A-Za-z0-9_]+)\1\]=(.+)$")
APPEND_RE = re.compile(r"^\$config\[(['\"])plugins\1\]\[\]=(['\"])([^'\"\\]*)\2$")
INIT_RE = re.compile(r"^\$config=(array\(\)|\[\])$")
# $config['ldap_public']['name'] = ...: a part of the setting ldap_public.
PART_RE = re.compile(r"^\$config\[(['\"])([A-Za-z0-9_]+)\1\]\[")


def plugin_list(value):
	# The names in "array('a', 'b')" or "['a', 'b']", or None for anything else.
	m = re.match(r"^(?:array\((.*)\)|\[(.*)\])$", value)
	if not m:
		return None
	inner = m.group(1) if m.group(1) is not None else m.group(2)
	if inner == "":
		return []
	names = []
	for part in inner.split(","):
		pm = re.match(r"^(['\"])([^'\"\\]*)\1$", part)
		if not pm:
			return None
		names.append(pm.group(2))
	return names


def read_config(path):
	# {"settings": {key: value}, "plugins": [names] or None, "other": [lines],
	# "error": text or None}; None when there is no file.
	try:
		fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
	except FileNotFoundError:
		return None
	except OSError as e:
		return {"settings": {}, "plugins": None, "other": [], "error": "cannot be read (%s)" % e.strerror}
	with os.fdopen(fd, "rb") as f:
		data = f.read(1024 * 1024 + 1)
	r = {"settings": {}, "plugins": None, "other": [], "error": None}
	if len(data) > 1024 * 1024:
		r["error"] = "is larger than 1 MB"
		return r
	try:
		stmts = statements(data.decode("utf-8", "replace"))
	except Unreadable as e:
		r["error"] = "could not be read completely: %s" % e
		return r
	appended = []
	for line, s in stmts:
		m = SETTING_RE.match(s)
		if m:
			r["settings"][m.group(2)] = m.group(3)
			if m.group(2) == "plugins":
				appended = []
			continue
		m = APPEND_RE.match(s)
		if m:
			appended.append(m.group(3))
			continue
		if INIT_RE.match(s):
			continue
		m = PART_RE.match(s)
		if m and m.group(2) != "plugins":
			r["settings"][m.group(2)] = r["settings"].get(m.group(2), "") + "|" + s
			continue
		r["other"].append((line, s))
	if "plugins" in r["settings"]:
		r["plugins"] = plugin_list(r["settings"]["plugins"])
		if r["plugins"] is not None:
			r["plugins"] = r["plugins"] + appended
	elif appended:
		r["plugins"] = appended
	return r


def read_names(path):
	try:
		with open(path, encoding="utf-8", errors="replace") as f:
			return sorted({l.rstrip("\n") for l in f if l.strip()})
	except FileNotFoundError:
		return []


def name(s):
	return s if NAME_RE.match(s) else shown(repr(s))


def compare(old, old_dirs, new=None, new_dirs=None):
	# The local changes of the old Roundcube that the new one does not have:
	# against what setup installs and writes (new is None), or against the
	# Roundcube after setup.
	items = []
	if new is None:
		missing_dirs = [d for d in old_dirs if d not in SETUP_PLUGIN_DIRS]
		items += ["plugin directory plugins/%s: setup does not install it" % name(d) for d in missing_dirs]
	else:
		items += ["plugin directory plugins/%s: missing now (only in the old Roundcube)" % name(d)
			for d in old_dirs if d not in set(new_dirs)]
	if old is None:
		return items
	cfg = "config/config.inc.php"
	if old["error"]:
		return items + ["%s %s" % (cfg, old["error"])]
	if new is not None and new["error"]:
		return items + ["the new %s %s" % (cfg, new["error"])]
	if new is None:
		ref_settings = {k: v for k, v in SETUP_SETTINGS.items()}
		ref_plugins = plugin_list(SETUP_SETTINGS["plugins"])
		ref_other = []
	else:
		ref_settings = new["settings"]
		ref_plugins = new["plugins"]
		ref_other = new["other"]
	setup_plugins = plugin_list(SETUP_SETTINGS["plugins"])
	now = "setup's list" if new is None else "the list now"
	op = old["plugins"]
	if op is None and "plugins" in old["settings"]:
		items.append("plugin list: changed by hand in a form that this check does not read")
	elif op is not None and ref_plugins is not None:
		items += ["plugin list: %s (%s does not have it)" % (name(p), now) for p in op if p not in ref_plugins]
		items += ["plugin list: %s is on again (the old list left it out)" % name(p)
			for p in ref_plugins if p not in op and p in setup_plugins]
	for k, v in sorted(old["settings"].items()):
		if k == "plugins":
			continue
		if k not in SETUP_SETTINGS:
			# Set by hand: only its name (the value may be a password).
			if new is None:
				items.append("setting %s: set by hand (setup does not write it)" % k)
			elif k not in ref_settings:
				items.append("setting %s: set by hand, missing now" % k)
			elif ref_settings[k] != v:
				items.append("setting %s: set by hand, has another value now" % k)
			continue
		# One of setup's settings, changed by hand (setup's values are no secrets).
		if SETUP_SETTINGS[k] is None or v == SETUP_SETTINGS[k]:
			continue
		ref = SETUP_SETTINGS[k] if new is None else ref_settings.get(k)
		if ref == v:
			continue
		if new is None:
			items.append("setting %s: %s (setup writes %s)" % (k, shown(v, 80), shown(ref, 80)))
		else:
			items.append("setting %s: %s before, %s now" % (k, shown(v, 80), shown(ref, 80) if ref is not None else "not set"))
	gone = [l for l, t in old["other"] if t not in {t2 for _, t2 in ref_other}]
	if gone:
		items.append("%d statement(s) that are not settings, %s (line %s of the old file)" % (
			len(gone), "setup does not write them" if new is None else "missing now",
			", ".join(str(l) for l in gone[:5]) + (", ..." if len(gone) > 5 else "")))
	return items


def web_unreadable(rc_dir, dirs, limit=20000):
	# The local plugin directories of the Roundcube in rc_dir that the web
	# server (www-data, which runs Roundcube) cannot read completely: a file
	# without read permission, a directory without read and search
	# permission for it (B186: a copy with the modes of old-roundcube/, root's
	# only, is not loaded). Links are not followed.
	import pwd, stat
	try:
		pw = pwd.getpwnam("www-data")
		uid, groups = pw.pw_uid, set(os.getgrouplist("www-data", pw.pw_gid))
	except (KeyError, OSError):
		uid, groups = -1, set()

	def ok(st, need):
		bits = st.st_mode >> 6 if st.st_uid == uid else st.st_mode >> 3 if st.st_gid in groups else st.st_mode
		return bits & need == need

	items = []
	for d in dirs:
		if d in SETUP_PLUGIN_DIRS or not NAME_RE.match(d):
			continue
		top = os.path.join(rc_dir, "plugins", d)
		if not os.path.isdir(top) or os.path.islink(top):
			continue
		bad, first, n = 0, None, 0
		for root, subdirs, files in os.walk(top):
			for entry in [None] + subdirs + files:
				p = root if entry is None else os.path.join(root, entry)
				n += 1
				try:
					st = os.lstat(p)
				except OSError:
					continue
				if stat.S_ISLNK(st.st_mode):
					continue
				need = 5 if stat.S_ISDIR(st.st_mode) else 4
				if (entry is None or not stat.S_ISDIR(st.st_mode)) and not ok(st, need):
					bad += 1
					first = first or os.path.relpath(p, os.path.join(rc_dir, "plugins"))
			if n > limit:
				break
		if bad:
			items.append("plugin directory plugins/%s: the web server (www-data) cannot read %d of its files and directories (%s%s), so Roundcube does not load it" % (
				name(d), bad, shown(first, 80), ", ..." if bad > 1 else ""))
	return items


def write_json(path, tool, ack, items):
	# Root's only, written next to it and renamed into place; the directory is
	# root's own (0700).
	d = os.path.dirname(path)
	tmp = os.path.join(d, ".%s.%d" % (os.path.basename(path), os.getpid()))
	doc = {"version": 1, "tool": tool, "ack": ack, "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
		"items": items[:MAX_ITEMS] + (["(%d more)" % (len(items) - MAX_ITEMS)] if len(items) > MAX_ITEMS else [])}
	fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
	with os.fdopen(fd, "w", encoding="utf-8") as f:
		json.dump(doc, f, indent=1, ensure_ascii=True)
		f.write("\n")
	os.rename(tmp, path)


def main(argv):
	# extra DIRS: the plugin directories that setup does not install (to keep a copy)
	# check OLD_CONFIG OLD_DIRS
	# verify OLD_CONFIG OLD_DIRS NEW_CONFIG NEW_DIRS [--json FILE TOOL ACK]
	# (*_DIRS: files with the names of the plugin directories, one per line)
	if len(argv) == 2 and argv[0] == "extra":
		for d in read_names(argv[1]):
			if d not in SETUP_PLUGIN_DIRS and NAME_RE.match(d) and d not in (".", ".."):
				print(d)
		return 0
	if len(argv) == 3 and argv[0] == "check":
		items = compare(read_config(argv[1]), read_names(argv[2]))
	elif len(argv) in (5, 9) and argv[0] == "verify":
		new = read_config(argv[3]) or {"settings": {}, "plugins": [], "other": [], "error": "is missing"}
		# Each names file is read once: the tools pass NEW_DIRS as a pipe
		# (process substitution), which a second read finds empty (B186).
		old_dirs = read_names(argv[2])
		new_dirs = read_names(argv[4])
		items = compare(read_config(argv[1]), old_dirs, new, new_dirs)
		items += web_unreadable(os.path.dirname(os.path.dirname(os.path.abspath(argv[3]))),
			[d for d in new_dirs if d in old_dirs])
		if len(argv) == 9 and argv[5] == "--json":
			if items:
				write_json(argv[6], argv[7], argv[8], items)
			else:
				try:
					os.unlink(argv[6])
				except FileNotFoundError:
					pass
	else:
		print("usage: extra DIRS | check OLD_CONFIG OLD_DIRS | verify OLD_CONFIG OLD_DIRS NEW_CONFIG NEW_DIRS [--json FILE TOOL ACK]", file=sys.stderr)
		return 2
	for x in items:
		print(shown(x, 300))
	return 0


sys.exit(main(sys.argv[1:]))
EOF
)

# Filters rsync's output: progress updates (ending in \r) go to the terminal
# only, and every 5 minutes one of them goes to the log; all other lines go to
# stdout (terminal and log) and to the stats file argv[1]. argv[2] is the log.
PROGRESS_PY=$(cat <<'EOF'
import sys, time, unicodedata
stats = open(sys.argv[1], "w", encoding="utf-8", errors="replace")
log = open(sys.argv[2], "a", encoding="utf-8", errors="replace")
try:
	tty = open("/dev/tty", "w", encoding="utf-8", errors="replace")
except OSError:
	tty = None
out = sys.stdout
last = time.time()
shown = False

def full(s):
	global shown
	if tty and shown:
		tty.write("\r\033[K")
		tty.flush()
		shown = False
	out.write(s + "\n")
	out.flush()
	stats.write(s + "\n")
	stats.flush()

def progress(s):
	global last, shown
	s = s.strip()
	if not s:
		return
	if tty:
		tty.write("\r" + s + "\033[K")
		tty.flush()
		shown = True
	if time.time() - last >= 300:
		last = time.time()
		stamp = time.strftime("%H:%M")
		if tty:
			log.write("  [%s] %s\n" % (stamp, s))
			log.flush()
		else:
			out.write("  [%s] %s\n" % (stamp, s))
			out.flush()

# rsync's output includes the old box's error messages (its remote side, ssh):
# control and format characters become "?", as printable does in the tool (B154).
def clean(s):
	return "".join("?" if unicodedata.category(c)[0] == "C" and c != "\t" else c for c in s)

buf = b""
inp = sys.stdin.buffer
while True:
	chunk = inp.read1(65536)
	if not chunk:
		break
	buf += chunk
	while True:
		found = [x for x in (buf.find(b"\r"), buf.find(b"\n")) if x >= 0]
		if not found:
			break
		i = min(found)
		seg, sep, buf = clean(buf[:i].decode("utf-8", "replace")), buf[i:i + 1], buf[i + 1:]
		if sep == b"\r":
			progress(seg)
		elif seg.strip():
			full(seg)
if buf.strip():
	full(clean(buf.decode("utf-8", "replace")))
if tty and shown:
	tty.write("\n")
EOF
)

# Copies a regular file of the old /etc unpacked in $STATE_DIR/old-etc (from
# what the old box sent) to a new file here (B166):
#   python3 -c "$TAKE_OLD_FILE_PY" BASE RELATIVE_PATH NEW_FILE
# Nothing on the way is followed (a link there could point to any file of this
# machine), anything but a regular file with one name is refused, and the mode
# is at most the old file's and at most 0644. NEW_FILE must not exist.
TAKE_OLD_FILE_PY=$(cat <<'EOF'
import os, stat, sys

base, rel, new = sys.argv[1:4]

def refuse(why):
	print("WARNING: %s of the old box is not taken over: %s." % (new, why), file=sys.stderr)
	sys.exit(1)

parts = rel.split("/")
fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
try:
	for p in parts[:-1]:
		nfd = os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
		os.close(fd)
		fd = nfd
	st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
	if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
		refuse("not a regular file with one name")
	src = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=fd)
except OSError as e:
	refuse("not reached without following a link (%s)" % e.strerror)
finally:
	os.close(fd)
fst = os.fstat(src)
if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
	refuse("changed while it was read")
mode = stat.S_IMODE(fst.st_mode) & 0o644
out = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
os.fchmod(out, mode)
with os.fdopen(src, "rb") as i, os.fdopen(out, "wb") as o:
	while True:
		b = i.read(65536)
		if not b:
			break
		o.write(b)
EOF
)

# The PTR record of an IPv4 address, asked directly at public resolvers
# (systemd-resolved answers for local addresses with the local hostname).
PTR_PY=$(cat <<'EOF'
import random, socket, struct, sys

def name(b, i):
	out = []
	while True:
		n = b[i]
		if n & 0xC0 == 0xC0:
			out.append(name(b, ((n & 0x3F) << 8) | b[i + 1])[0])
			return ".".join(x for x in out if x), i + 2
		i += 1
		if n == 0:
			return ".".join(out), i
		out.append(b[i:i + n].decode("ascii", "replace"))
		i += n

ip = sys.argv[1]
q = ".".join(reversed(ip.split("."))) + ".in-addr.arpa"
qid = random.randrange(65536)
pkt = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
pkt += b"".join(bytes([len(x)]) + x.encode() for x in q.split(".")) + b"\0" + struct.pack(">HH", 12, 1)
for server in ("9.9.9.9", "1.1.1.1"):
	s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
	s.settimeout(4)
	try:
		s.sendto(pkt, (server, 53))
		b = s.recv(4096)
	except OSError:
		continue
	if struct.unpack(">H", b[:2])[0] != qid:
		continue
	an = struct.unpack(">H", b[6:8])[0]
	i = name(b, 12)[1] + 4
	for _ in range(an):
		i = name(b, i)[1]
		t, _c, _ttl, l = struct.unpack(">HHIH", b[i:i + 10])
		i += 10
		if t == 12:
			print(name(b, i)[0])
			sys.exit(0)
		i += l
	sys.exit(0)
EOF
)

# ---------------------------------------------------------------------------
# This machine.

# Are the dpkg and apt locks free? (A test lock, released at once. The same
# function as in upgrade-in-place-to-2604.sh; read_old_facts also runs it on
# the old box. Not a here-document: bash before 5.1 needs a temporary file for
# it, and with a full /tmp the locks would seem to be held.)
apt_locks_free() {
	python3 -I -c '
import fcntl, os, sys
for f in ("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock", "/var/lib/apt/lists/lock", "/var/cache/apt/archives/lock"):
	try:
		fd = os.open(f, os.O_WRONLY)
	except OSError:
		continue
	try:
		fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
		fcntl.lockf(fd, fcntl.LOCK_UN)
	except OSError:
		sys.exit(1)
	finally:
		os.close(fd)
' 2> /dev/null
}

# Package updates on this machine, such as Ubuntu's first unattended-upgrade
# on a new server, hold the apt locks, and setup would wait for them while
# mail is offline. So wait here, before the old box is stopped (B248). Not
# without python3 (install_packages may be about to install it).
wait_local_updates() { # Sets LOCAL_WAITED.
	local i
	LOCAL_WAITED=
	command -v python3 > /dev/null || return 0
	for i in $(seq 360); do
		if apt_locks_free && ! pgrep -f 'bin/unattended-upgrade( |$)' > /dev/null; then return 0; fi
		LOCAL_WAITED=1
		if [ "$i" = 1 ]; then
			say "Package updates are running on this machine (apt-daily / unattended-upgrades). Waiting until they"
			say "have finished (at most 60 min; nothing was stopped yet, so Ctrl-C is safe here)..."
		elif [ $((i % 30)) = 1 ]; then
			say "Still waiting, for $((i / 6)) min now..."
		fi
		sleep 10
	done
	die "Package updates still run on this machine after 60 min. Nothing was stopped yet.
Run the command again when they have finished."
}

install_packages() {
	say "Installing $*..."
	wait_local_updates
	apt-get -q -q update < /dev/null || die "apt-get update failed."
	DEBIAN_FRONTEND=noninteractive apt-get -q -q -o DPkg::Lock::Timeout=600 install -y "$@" < /dev/null || die "Could not install $*."
}

# For run_in_multiplexer. A failure only means: no tmux. Quickly or not at
# all: short lock timeouts.
install_tmux() {
	(
		apt-get -q -q -o DPkg::Lock::Timeout=30 update < /dev/null > /dev/null 2>&1 || exit 1
		DEBIAN_FRONTEND=noninteractive apt-get -q -q -y -o DPkg::Lock::Timeout=30 install tmux < /dev/null > /dev/null 2>&1
	)
}

preflight_local() {
	[ "$(id -u)" = 0 ] || die "This must be run as root on the new machine. Did you leave out sudo?"
	local id ver
	# shellcheck source=/dev/null
	id=$(. /etc/os-release && echo "${ID:-}")
	# shellcheck source=/dev/null
	ver=$(. /etc/os-release && echo "${VERSION_ID:-}")
	if [ "$id" != ubuntu ] || [ "$ver" != 26.04 ]; then
		blocker "The new machine must run Ubuntu 26.04 (this one runs $id $ver). Run this on the new machine."
	fi
	if [ -f /etc/mailinabox.conf ] && [ "$(state_get CONF_WRITTEN)" != 1 ]; then
		blocker "Mail-in-a-Box is already set up on this machine (/etc/mailinabox.conf exists).
Migrate to a fresh Ubuntu 26.04 install."
	fi

	local missing=() p pkgs=()
	for p in rsync git sqlite3 curl python3 ssh; do
		command -v "$p" > /dev/null || missing+=("$p")
	done
	[ ${#missing[@]} -gt 0 ] || return 0
	if [ -n "$CHECK_ONLY" ]; then
		say "Missing here (the migration installs them): ${missing[*]}"
		if ! command -v ssh > /dev/null || ! command -v python3 > /dev/null; then
			die "--check needs ssh and python3 on this machine: apt-get install openssh-client python3"
		fi
		return 0
	fi
	for p in "${missing[@]}"; do
		if [ "$p" = ssh ]; then pkgs+=(openssh-client); else pkgs+=("$p"); fi
	done
	install_packages "${pkgs[@]}"
}

# Setup links /usr/local/bin/mailinabox and the nightly cron job to the setup
# directory and runs it as root, so it must belong to root.
check_checkout_owner() {
	local d=$1 o
	o=$(stat -c %U "$d")
	[ "$o" != root ] || return 0
	warn "The setup scripts in $d belong to the user $o. Setup points
/usr/local/bin/mailinabox and the nightly cron job to this directory and runs them
as root, so $o could change what runs as root, and deleting $d later breaks the box.
Better: sudo git clone $DEFAULT_SOURCE $CLONE_DIR
and run sudo $CLONE_DIR/tools/migrate-to-2604.sh ..."
	if [ -z "$CHECK_ONLY" ]; then confirm "Continue with $d anyway?"; fi
}

# A release tag older than run_in_multiplexer does not start tmux by itself:
# say so before its copy runs (its own check only asks without --yes). Keep
# in sync with tools/upgrade-in-place-to-2604.sh.
warn_no_auto_tmux() { # FILE TAG
	grep -q '^run_in_multiplexer()' "$1" 2> /dev/null && return 0
	[ -z "$NO_TMUX$CHECK_ONLY" ] || return 0
	in_multiplexer && return 0
	(: < /dev/tty) 2> /dev/null || return 0
	warn "The downloaded $2 does not start tmux by itself yet (TAG=main does). If your SSH
connection drops outside tmux or screen, the run stops halfway. Better: stop now
(Ctrl-C), run tmux new -s $TMUX_SESSION and start the command again in there."
	sleep 5
}

# Find this fork's setup scripts: the checkout this script runs from, or a
# clone in /root/mailinabox (like setup/bootstrap.sh) when it runs through curl.
checkout_dir() { # the checkout this script runs from, if any
	local d
	[ -n "$SELF_FILE" ] || return 1
	d=$(dirname "$(dirname "$SELF_FILE")")
	[ -f "$d/setup/start.sh" ] || return 1
	echo "$d"
}

# Keep these four in sync with tools/upgrade-in-place-to-2604.sh.
# GitHub treats the owner and repository names case-insensitively, and a
# trailing .git or / names the same repository.
same_repo() { # URL URL
	local a=${1%/} b=${2%/}
	a=${a%.git}
	b=${b%.git}
	[ "${a,,}" = "${b,,}" ]
}

# A checkout cloned from another repository (rc1 to rc3 came from the fork's
# previous home) would fetch the release from there: stop with the command
# that points it to SOURCE, as setup/bootstrap.sh does.
check_origin() { # DIR SOURCE
	local o
	o=$(git -C "$1" config --get remote.origin.url 2> /dev/null || true)
	same_repo "$o" "$2" && return 0
	die "$1 is a checkout of ${o:-an unknown repository}, not of $2.
Point it there once and run the command again:
  sudo git -C $1 remote set-url origin $2
(To keep using ${o:-it} instead, set SOURCE=${o:-...}.)"
}

# Fetch REF (a release tag, or a branch such as main) from origin and check
# it out. A tag is fetched as a tag, so that git describe names the version.
checkout_ref() { # DIR REF [--force]
	local d=$1 ref=$2 force=${3:-}
	if git -C "$d" fetch -q --depth 1 --force --prune origin tag "$ref" < /dev/null 2> /dev/null; then
		git -C "$d" checkout -q ${force:+"$force"} "$ref"
	else
		git -C "$d" fetch -q --depth 1 --force origin "$ref" < /dev/null \
			&& git -C "$d" checkout -q ${force:+"$force"} FETCH_HEAD
	fi
}

# A new shallow clone of REF from SOURCE in DIR: a tag or a branch, or a
# full commit id (40 hex digits), which "git clone -b" does not take (B188);
# GitHub and Gitea serve a commit of the repository by its full id. A short
# commit id cannot be fetched: say so.
clone_ref() { # SOURCE REF DIR
	local src=$1 ref=$2 d=$3
	if [[ $ref =~ ^[0-9a-f]{40}$ ]]; then
		git -c init.defaultBranch=main init -q "$d" && git -C "$d" remote add origin "$src" \
			&& git -C "$d" fetch -q --depth 1 origin "$ref" < /dev/null \
			&& git -C "$d" -c advice.detachedHead=false checkout -q FETCH_HEAD && return 0
		rm -rf "$d"
		return 1
	fi
	git clone -q -b "$ref" --depth 1 "$src" "$d" < /dev/null && return 0
	if [[ $ref =~ ^[0-9a-f]{7,39}$ ]]; then
		warn "TAG=$ref looks like a short commit id; give a tag, a branch or the full commit id (40 hex digits)."
	fi
	return 1
}

# After a failed fetch or clone of the release tag: is the tag not published
# in SOURCE (yes: the branch main may be used instead), or is it there (no:
# the fetch failed for another reason)? Stops when SOURCE cannot be asked
# (network, GitHub, a wrong SOURCE): before, any failure counted as "not
# published", and setup ran from main (B169). git ls-remote --exit-code
# exits 2 when the repository answered without the tag.
tag_unpublished() { # SOURCE TAG
	local rc=0 out
	out=$(GIT_TERMINAL_PROMPT=0 git ls-remote --exit-code --tags "$1" "refs/tags/$2" < /dev/null 2>&1 > /dev/null) || rc=$?
	case "$rc" in
		2) return 0 ;;
		0) return 1 ;;
	esac
	die "Could not fetch the release tag $2 from $1, and could not ask whether it is published
(git ls-remote, exit code $rc)${out:+:
$(sed 's/^/  /' <<< "$out")}
Not using the branch main instead. Check the network (and SOURCE), then run the command again."
}

resolve_miab_dir() {
	local d
	if d=$(checkout_dir); then
		MIAB_DIR=$d
		check_checkout_owner "$d"
		return 0
	fi
	[ -z "${MIGRATE_REEXEC:-}" ] || die "Could not find the setup scripts next to $SELF."

	local source=${SOURCE:-$DEFAULT_SOURCE} tag=${TAG:-$DEFAULT_TAG}
	local how="curl -s $DEFAULT_RAW/tools/migrate-to-2604.sh | sudo TAG=main bash -s -- --from root@old.example.com"
	d=$CLONE_DIR
	if [ ! -d "$d" ]; then
		command -v git > /dev/null || install_packages git
		say "Downloading Mail-in-a-Box $tag from $source..."
		if ! clone_ref "$source" "$tag" "$d"; then
			# The branch main only when the tag is not published (B169).
			if [ -n "${TAG:-}" ] || ! tag_unpublished "$source" "$tag"; then
				die "Could not download $tag from $source. Set TAG and SOURCE like this:
  $how"
			fi
			warn "The release tag $tag is not published yet. Using the branch main instead."
			git clone -q -b main --depth 1 "$source" "$d" < /dev/null \
				|| die "Could not download $source. Set TAG and SOURCE like this:
  $how"
		fi
	elif [ "$tag" != "$(git -C "$d" describe --always --tags 2> /dev/null)" ]; then
		# From an earlier run (e.g. a rehearsal with an older release): bring it
		# to the tag from SOURCE instead of running the old copy.
		[ -d "$d/.git" ] || die "$d is not a git checkout, so it cannot be updated to $tag."
		check_origin "$d" "$source"
		say "Updating $d to $tag..."
		if ! checkout_ref "$d" "$tag"; then
			if [ -z "${TAG:-}" ] && tag_unpublished "$source" "$tag" && checkout_ref "$d" main; then
				warn "The release tag $tag is not published yet. Using the branch main instead."
			else
				die "Could not update $d to $tag from $source. Did you modify something in $d?"
			fi
		fi
	fi
	[ -x "$d/tools/migrate-to-2604.sh" ] || die "$d has no tools/migrate-to-2604.sh. Is it this fork?"
	warn_no_auto_tmux "$d/tools/migrate-to-2604.sh" "$tag"
	MIGRATE_REEXEC=1 exec "$d/tools/migrate-to-2604.sh" "$@"
}

nearest_dir() {
	local d=$1
	while [ ! -d "$d" ]; do d=$(dirname "$d"); done
	echo "$d"
}

# The target directory must be empty or hold an earlier copy made by this
# tool from the same old box (marker file), before rsync --delete runs.
check_target() {
	local sr=$1 owner=$2
	if [ -e "$sr" ] && [ ! -d "$sr" ]; then
		blocker "$sr exists and is not a directory."
		return 0
	fi
	[ -d "$sr" ] || return 0
	if [ -f "$sr/$MARKER" ]; then
		if [ "$(head -n 1 "$sr/$MARKER")" != "$owner" ]; then
			blocker "$sr holds a copy made from another machine ($(head -n 1 "$sr/$MARKER")).
This old box is $owner. Move the directory away first."
		fi
	elif [ "$(state_get TARGET_OWNER)" = "$owner" ]; then
		: # ours, the marker was removed at the end of an earlier run
	elif [ -n "$(find "$sr" -mindepth 1 -maxdepth 1 ! -name lost+found -print -quit)" ]; then
		blocker "$sr is not empty and was not created by this tool.
Move it away (or use an empty disk) and run the command again."
	fi
}

# The ownership placeholders need 32-bit user IDs (not in some containers).
# chown -h: another account that can write in the directory could have put a
# link in place of the test file (B166).
check_big_ids() {
	local t
	t=$(mktemp "$1/.migrate-idtest.XXXXXX")
	if ! chown -h "$((ID_OFFSET + 1)):$((ID_OFFSET + 1))" "$t" 2> /dev/null; then
		rm -f "$t"
		blocker "The file system of $1 does not accept large user IDs (a container?).
Use a virtual machine or a real server as the new box."
		return 0
	fi
	rm -f "$t"
}

# Write the marker into SR (B166). SR belongs to the storage user (after a
# copy, to whatever account has the old box's user ID here), who could put a
# link to another file in place of the marker for root to write through.
# tools/write_conf.py follows no link in a directory that another account may
# write and replaces the file by a rename.
write_marker() { # SR OWNER
	printf '%s\n' "$2" | python3 -I "$MIAB_DIR/tools/write_conf.py" "$1/$MARKER" 600 \
		|| die "Could not write the marker $1/$MARKER (see above)."
}

claim_target() {
	local sr=$1 owner=$2
	check_target "$sr" "$owner"
	mkdir -p "$sr"
	write_marker "$sr" "$owner"
	state_set TARGET_OWNER "$owner"
	check_big_ids "$sr"
}

detect_ip() { # 4|6
	local ip form=$IPV4_FORM
	if [ "$1" = 6 ]; then form=$IPV6_FORM; fi
	ip=$(curl -"$1" --fail --silent --max-time 15 icanhazip.com 2> /dev/null || true)
	# The web service's answer only counts as an address (B154).
	if ! [[ $ip =~ $form ]]; then
		if [ "$1" = 4 ]; then
			ip=$(ip -4 route get 1.1.1.1 2> /dev/null | sed -n 's/.* src \([^ ]*\).*/\1/p' | head -n 1)
		else
			ip=$(ip -6 route get 2001:4860:4860::8888 2> /dev/null | sed -n 's/.* src \([^ ]*\).*/\1/p' | head -n 1)
		fi
	fi
	echo "$ip"
}

# Decide hostname and IPs for the new box once and keep them in the state.
choose_new_settings() {
	local v
	v=$(state_get NEW_PRIMARY_HOSTNAME)
	NEW_PRIMARY_HOSTNAME=${OPT_HOSTNAME:-${v:-${OLD[CONF_PRIMARY_HOSTNAME]:-}}}
	[ -n "$NEW_PRIMARY_HOSTNAME" ] || die "The hostname is unknown. Give it with --hostname."

	v=$(state_get NEW_PUBLIC_IP)
	NEW_PUBLIC_IP=${OPT_PUBLIC_IP:-$v}
	[ -n "$NEW_PUBLIC_IP" ] || NEW_PUBLIC_IP=$(detect_ip 4)
	[ -n "$NEW_PUBLIC_IP" ] || die "Could not detect the public IPv4 address. Give it with --public-ip."

	if [ -n "$OPT_PUBLIC_IPV6" ]; then
		NEW_PUBLIC_IPV6=$OPT_PUBLIC_IPV6
	elif [ "$(state_get NEW_PUBLIC_IPV6_SET)" = 1 ]; then
		NEW_PUBLIC_IPV6=$(state_get NEW_PUBLIC_IPV6)
	else
		NEW_PUBLIC_IPV6=$(detect_ip 6)
	fi
	NEW_PRIVATE_IP=${OPT_PRIVATE_IP:-$(state_get NEW_PRIVATE_IP)}
	NEW_PRIVATE_IPV6=${OPT_PRIVATE_IPV6:-$(state_get NEW_PRIVATE_IPV6)}

	# These go into /etc/mailinabox.conf, which setup sources as root; the
	# hostname may come from the old box or from a restored TLS certificate,
	# the public addresses from a web service (B154).
	[[ $NEW_PRIMARY_HOSTNAME =~ $HOSTNAME_FORM ]] \
		|| die "The hostname $(printf '%q' "$NEW_PRIMARY_HOSTNAME") is not a plain host name (letters, digits, dots and hyphens). Give it with --hostname."
	[[ $NEW_PUBLIC_IP =~ $IPV4_FORM ]] || die "$(printf '%q' "$NEW_PUBLIC_IP") is not an IPv4 address. Give it with --public-ip."
	[ -z "$NEW_PRIVATE_IP" ] || [[ $NEW_PRIVATE_IP =~ $IPV4_FORM ]] \
		|| die "$(printf '%q' "$NEW_PRIVATE_IP") is not an IPv4 address (--private-ip)."
	[ -z "$NEW_PUBLIC_IPV6" ] || [[ $NEW_PUBLIC_IPV6 =~ $IPV6_FORM ]] \
		|| die "$(printf '%q' "$NEW_PUBLIC_IPV6") is not an IPv6 address (--public-ipv6)."
	[ -z "$NEW_PRIVATE_IPV6" ] || [[ $NEW_PRIVATE_IPV6 =~ $IPV6_FORM ]] \
		|| die "$(printf '%q' "$NEW_PRIVATE_IPV6") is not an IPv6 address (--private-ipv6)."

	state_set NEW_PRIMARY_HOSTNAME "$NEW_PRIMARY_HOSTNAME"
	state_set NEW_PUBLIC_IP "$NEW_PUBLIC_IP"
	state_set NEW_PUBLIC_IPV6 "$NEW_PUBLIC_IPV6"
	state_set NEW_PUBLIC_IPV6_SET 1
	state_set NEW_PRIVATE_IP "$NEW_PRIVATE_IP"
	state_set NEW_PRIVATE_IPV6 "$NEW_PRIVATE_IPV6"
}

# The first address of NAME in DNS, or nothing. NAME ends with a dot, which
# keeps the resolver's search domains out: with a wildcard record there, "not
# listed" would come back as an address (B76).
dns_a() { getent -s dns hosts "$1" 2> /dev/null | awk '{print $1; exit}' || true; }

# Can the PHP of the Nextcloud upgrade steps be installed on Ubuntu 26.04 today?
# It comes from packages.sury.org, whose builds may need newer libraries than
# Ubuntu has: in December 2026 that stopped setup halfway, with mail offline and
# the release upgrade done (B239). So ask APT before anything is stopped: a
# simulated installation into an empty system, with the package lists of
# Ubuntu 26.04 and of that repository and with setup's pins. Its own directory,
# nothing on this machine changes, no package is downloaded. NC is the
# version of Nextcloud now; from 32 on, setup does not need the old PHP. Keep
# the packages in sync with setup/nextcloud.sh and the function the same in
# both tools (tests/fork/legacy-php.py checks both).
LEGACY_PHP_LIBS="libpcre2-*"
LEGACY_PHP_MODULES="cli sqlite3 gd imap curl dev xml mbstring zip apcu intl imagick gmp bcmath"
legacy_php_check() { # NC
	local nc=${1%%.*} d arch mirror=http://archive.ubuntu.com/ubuntu suite m pkgs=() opts out
	[[ $nc =~ ^[0-9]+$ ]] && [ "$nc" -ge 26 ] && [ "$nc" -lt 32 ] || return 0
	d=$(mktemp -d /var/tmp/miab-php-check.XXXXXX)
	arch=$(dpkg --print-architecture)
	case "$arch" in amd64 | i386) ;; *) mirror=http://ports.ubuntu.com/ubuntu-ports ;; esac
	mkdir -p "$d/etc/preferences.d" "$d/etc/sources.list.d" "$d/etc/trusted.gpg.d" "$d/state/lists/partial" "$d/cache/archives/partial"
	: > "$d/status"
	for suite in resolute resolute-updates resolute-security; do
		echo "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] $mirror $suite main universe"
	done > "$d/etc/sources.list"
	# Trusted without its key: nothing is installed from these lists.
	echo "deb [trusted=yes] https://packages.sury.org/php/ resolute main" >> "$d/etc/sources.list"
	printf 'Package: %s\nPin: origin packages.sury.org\nPin-Priority: %s\n\n' \
		"$LEGACY_PHP_LIBS php-common php$PHP_LEGACY_VER php$PHP_LEGACY_VER-* php$PHP_VER-imap" 500 "*" -1 > "$d/etc/preferences.d/pins"
	opts=(-o "Dir::Etc=$d/etc" -o "Dir::State=$d/state" -o "Dir::State::status=$d/status" -o "Dir::Cache=$d/cache"
		-o APT::Sandbox::User=root -o Acquire::Languages=none -o APT::Architecture="$arch" -o APT::Architectures::="$arch"
		-o Acquire::Retries=2 -o APT::Update::Error-Mode=any)
	for m in $LEGACY_PHP_MODULES; do pkgs+=("php$PHP_LEGACY_VER-$m"); done
	if ! out=$(LC_ALL=C apt-get "${opts[@]}" -q update 2>&1); then
		warn "Could not check whether PHP $PHP_LEGACY_VER (for the Nextcloud upgrade) can be installed on Ubuntu 26.04:
$(grep -E '^(E|W|Err)' <<< "$out" | head -n 3)"
	elif ! out=$(LC_ALL=C apt-get "${opts[@]}" -s --no-install-recommends install "${pkgs[@]}" 2>&1); then
		# apt 3 (Ubuntu 26.04) gives the reason after "E: Unable to satisfy
		# dependencies", apt 2 in the line of the package.
		out=$(grep -m 1 -A 8 '^E: Unable to satisfy' <<< "$out" \
			|| grep -m 4 -E 'Depends: .* but [0-9][^ ]* is to be installed' <<< "$out" \
			|| grep -m 4 '^E:' <<< "$out" || true)
		rm -rf "$d" # blocker may end the tool
		blocker "PHP $PHP_LEGACY_VER, which the upgrade of Nextcloud $1 needs, cannot be installed on Ubuntu 26.04
at the moment (the packages of packages.sury.org do not fit to Ubuntu's), so setup would stop halfway:
$out
Look for a newer release of this fork, or try again in a few days."
	else
		say "PHP $PHP_LEGACY_VER for Nextcloud: can be installed on Ubuntu 26.04"
	fi
	rm -rf "$d"
}

# What setup/network-checks.sh checks (setup runs with SKIP_NETWORK_CHECKS=1
# here), plus the reverse DNS. Fills NET_BLOCKERS.
network_checks() {
	NET_BLOCKERS=()
	if timeout 10 bash -c 'exec 3<> /dev/tcp/aspmx.l.google.com/25' 2> /dev/null; then
		say "Outbound port 25:  open"
	else
		say "Outbound port 25:  BLOCKED (no connection to aspmx.l.google.com:25)"
		NET_BLOCKERS+=("Outbound connections to port 25 fail here. Many providers block port 25 for new servers
(e.g. Hetzner Cloud, AWS, Google Cloud, DigitalOcean); ask them to unblock it.")
	fi

	# Spamhaus' test entries are asked first (127.0.0.2 and dbltest.com are
	# always listed): no answer for a name means "not listed" only when the
	# test entry has one. Without it the lookup failed (no resolver, a timeout,
	# SERVFAIL), which gives no answer just the same (B165). Spamhaus answers
	# a query through a public resolver, also for the test entries, with
	# 127.255.255.254, one over the limit with 127.255.255.255.
	local a t rev ptr refused
	if [[ $NEW_PUBLIC_IP =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
		rev=$(echo "$NEW_PUBLIC_IP" | awk -F. '{print $4"."$3"."$2"."$1}')
		refused="no answer (Spamhaus refuses public resolvers); check $NEW_PUBLIC_IP on https://check.spamhaus.org/"
		t=$(dns_a 2.0.0.127.zen.spamhaus.org.)
		case "$t" in
			127.0.0.*)
				a=$(dns_a "$rev.zen.spamhaus.org.")
				case "$a" in
					"") say "Spamhaus ZEN:      $NEW_PUBLIC_IP is not listed" ;;
					127.255.255.*) say "Spamhaus ZEN:      $refused" ;;
					127.0.0.*)
						say "Spamhaus ZEN:      $NEW_PUBLIC_IP is LISTED ($a)"
						NET_BLOCKERS+=("The IP address $NEW_PUBLIC_IP is listed in the Spamhaus Block List (https://check.spamhaus.org/).
Mail from this machine would be rejected. Get another IP address or have it delisted.")
						;;
					*) say "Spamhaus ZEN:      unexpected answer $a" ;;
				esac
				;;
			127.255.255.*) say "Spamhaus ZEN:      $refused" ;;
			"") say "Spamhaus ZEN:      could not check (no answer, not even for Spamhaus' test entry 127.0.0.2: no resolver, a timeout or an error); check $NEW_PUBLIC_IP on https://check.spamhaus.org/" ;;
			*) say "Spamhaus ZEN:      could not check (answer $t for Spamhaus' test entry 127.0.0.2); check $NEW_PUBLIC_IP on https://check.spamhaus.org/" ;;
		esac
	fi
	refused="no answer (Spamhaus refuses public resolvers); check $NEW_PRIMARY_HOSTNAME on https://check.spamhaus.org/"
	t=$(dns_a dbltest.com.dbl.spamhaus.org.)
	case "$t" in
		127.0.1.*)
			a=$(dns_a "$NEW_PRIMARY_HOSTNAME.dbl.spamhaus.org.")
			case "$a" in
				"") say "Spamhaus DBL:      $NEW_PRIMARY_HOSTNAME is not listed" ;;
				127.255.255.*) say "Spamhaus DBL:      $refused" ;;
				127.0.1.*) warn "The hostname $NEW_PRIMARY_HOSTNAME is listed in the Spamhaus Domain Block List ($a), see https://check.spamhaus.org/." ;;
				*) say "Spamhaus DBL:      unexpected answer $a" ;;
			esac
			;;
		127.255.255.*) say "Spamhaus DBL:      $refused" ;;
		"") say "Spamhaus DBL:      could not check (no answer, not even for Spamhaus' test entry dbltest.com: no resolver, a timeout or an error); check $NEW_PRIMARY_HOSTNAME on https://check.spamhaus.org/" ;;
		*) say "Spamhaus DBL:      could not check (answer $t for Spamhaus' test entry dbltest.com); check $NEW_PRIMARY_HOSTNAME on https://check.spamhaus.org/" ;;
	esac
	ptr=
	if [[ $NEW_PUBLIC_IP =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
		ptr=$(python3 -I -c "$PTR_PY" "$NEW_PUBLIC_IP" 2> /dev/null || true)
	fi
	if [ "$ptr" = "$NEW_PRIMARY_HOSTNAME" ]; then
		say "Reverse DNS (PTR): $NEW_PUBLIC_IP -> $ptr"
	else
		say "Reverse DNS (PTR): $NEW_PUBLIC_IP -> ${ptr:-none}"
		warn "Set the reverse DNS (PTR) of $NEW_PUBLIC_IP${NEW_PUBLIC_IPV6:+ and $NEW_PUBLIC_IPV6} to $NEW_PRIMARY_HOSTNAME at the
hosting provider now, before the switch-over. Without it, many servers reject mail from this box."
	fi
}

# ---------------------------------------------------------------------------
# Preflight for the SSH source.

old_owner_key() {
	echo "${OLD[MACHINE_ID]:-}:${OLD[CONF_PRIMARY_HOSTNAME]:-}:${OLD[CONF_STORAGE_ROOT]:-}"
}

read_old_facts() {
	local facts
	facts=$(remote_bash "$(declare -f apt_locks_free)
$FACTS_SCRIPT") || die "Could not read the facts of the old box."
	OLD=()
	load_kv OLD <<< "$facts"
	check_old_values OLD
}

read_old_queue() {
	local out
	OLD[QUEUE_TOTAL]=${OLD[POSTQUEUE]:-0}
	OLD[QUEUE_LOCAL]=
	out=$(remote_bash "$QUEUE_SCRIPT" "SR=${OLD[CONF_STORAGE_ROOT]:-}" 2> /dev/null) || return 0
	load_kv OLD <<< "$out"
	check_old_values OLD
}

preflight_old() {
	section "Checking the old box ($OLD_HOST)"
	read_old_facts
	[ "${OLD[HAS_CONF]:-0}" = 1 ] || die "$OLD_HOST has no /etc/mailinabox.conf. Is it a Mail-in-a-Box?"

	local known key
	key=$(old_owner_key)
	known=$(state_get OLD_KEY)
	if [ -n "$known" ] && [ "$known" != "$key" ]; then
		die "This migration was started from another machine
(machine-id:hostname:storage $known, this one is $key).
Use the same --from, or move $STATE_DIR away to start a new migration."
	fi
	state_set OLD_KEY "$key"
	state_set SOURCE_MODE ssh
	state_set FROM "$FROM"
	state_set SSH_KEY "$SSH_KEY"
	state_set SSH_PORT "$SSH_PORT"

	say "Ubuntu:            ${OLD[OS_VERSION]}"
	say "Mail-in-a-Box:     ${OLD[MIAB_VERSION]:-unknown} (${OLD[MIAB_DIR]})"
	say "Nextcloud:         ${OLD[NC_VERSION]:-not installed}"
	say "PHP:               ${OLD[PHP_VERSIONS]:-none}"
	say "Hostname:          ${OLD[CONF_PRIMARY_HOSTNAME]:-}"
	say "Public IP:         ${OLD[CONF_PUBLIC_IP]:-} ${OLD[CONF_PUBLIC_IPV6]:-}"
	say "Storage:           ${OLD[CONF_STORAGE_ROOT]:-} (user ${OLD[CONF_STORAGE_USER]:-})"
	say "Backups:           ${OLD[BACKUP_TARGET]:-local}"

	case "${OLD[OS_ID]}/${OLD[OS_VERSION]}" in
		ubuntu/22.04) ;;
		ubuntu/24.04)
			say "Note: Ubuntu 24.04 is not supported by upstream Mail-in-a-Box; this looks"
			say "like a box that was release-upgraded in place. That is fine for the move:"
			say "only the data is taken over, none of the old programs."
			;;
		ubuntu/26.04) blocker "The old box already runs Ubuntu 26.04. Nothing to migrate." ;;
		ubuntu/18.04 | ubuntu/20.04)
			blocker "The old box runs Ubuntu ${OLD[OS_VERSION]}. First move it to Ubuntu 22.04 with
upstream Mail-in-a-Box v78 (https://mailinabox.email/maintenance.html#upgrade), then run this."
			;;
		*) blocker "The old box runs ${OLD[OS_ID]} ${OLD[OS_VERSION]}, expected Ubuntu 22.04 or 24.04." ;;
	esac

	local mv=${OLD[MIAB_VERSION]:-}
	if [[ $mv =~ ^v([0-9]+) ]]; then
		if [ "${BASH_REMATCH[1]}" -lt 60 ]; then
			blocker "Mail-in-a-Box $mv is too old. Update the old box to v78 first:
  curl -s https://mailinabox.email/setup.sh | sudo bash"
		fi
	else
		warn "Could not read the Mail-in-a-Box version in ${OLD[MIAB_DIR]}. Continuing; the Nextcloud check below still applies."
	fi

	local nc=${OLD[NC_VERSION]:-}
	if [ -n "$nc" ] && [ "${nc%%.*}" -lt 26 ] 2> /dev/null; then
		if [ "${OLD[OS_VERSION]}" = 22.04 ]; then
			blocker "The old box runs Nextcloud $nc. This fork's upgrade chain starts at Nextcloud 26.
Update the old box to upstream Mail-in-a-Box v78 first (Nextcloud 27):
  curl -s https://mailinabox.email/setup.sh | sudo bash
then run this command again."
		else
			blocker "The old box runs Nextcloud $nc. This fork's upgrade chain starts at Nextcloud 26,
and upstream setup does not run on Ubuntu ${OLD[OS_VERSION]}. Upgrade Nextcloud on the old box
to 26 by hand (occ upgrade, one major version at a time) or migrate from a 22.04 box with v78."
		fi
	fi
	if [ -z "$SYNC_ONLY" ] && ! phase_is_done setup; then legacy_php_check "$nc"; fi
	if [ "${OLD[NC_MAINTENANCE]:-0}" = 1 ]; then
		warn "Nextcloud on the old box is in maintenance mode. Setup turns it off after the upgrade, but check why it is on."
	fi
	if [ -n "${OLD[NC_EXTRA_APPS]:-}" ]; then
		warn "Nextcloud apps installed by hand on the old box are NOT migrated (they live in
/usr/local/lib/owncloud/apps, outside the data): ${OLD[NC_EXTRA_APPS]}
Their data stays in the database. Reinstall them afterwards if they support Nextcloud 34
(setup keeps the app store off, see 'appstoreenabled' in config.php)."
	fi
	if [ "${OLD[NC_APPSTORE]:-0}" = 1 ] && [ -n "$nc" ]; then
		say "Note: the Nextcloud app store is enabled on the old box. Setup turns it off ('appstoreenabled' => false)."
	fi

	[ -n "${OLD[RSYNC_VERSION]:-}" ] || blocker "rsync is not installed on the old box. Install it there (apt-get install rsync) and run this again."

	local skew=$(($(date +%s) - ${OLD[EPOCH]:-0}))
	skew=${skew#-}
	if [ "$skew" -gt 120 ]; then
		warn "The clocks of the two machines differ by $skew seconds. Check NTP on both."
	fi
	if [ "$(timedatectl show -p NTPSynchronized --value 2> /dev/null || true)" != yes ]; then
		warn "This machine's clock is not NTP-synchronized (timedatectl). TLS, TOTP and DNSSEC need the right time."
	fi
	if [ "${OLD[BACKUP_RUNNING]:-0}" = 1 ]; then
		say "Backup:            a Mail-in-a-Box backup runs on the old box right now. The copy goes on;"
		say "                   the switch-over waits until it has finished before it stops the old box."
	fi

	read_old_queue
	if [ "${OLD[QUEUE_TOTAL]:-0}" -gt 0 ] 2> /dev/null; then
		say "Postfix queue:     ${OLD[QUEUE_TOTAL]} messages${OLD[QUEUE_LOCAL]:+ (${OLD[QUEUE_LOCAL]} for mailboxes of the box, ${OLD[QUEUE_REMOTE]:-?} outgoing)}"
		say "                   The queue is not migrated. Check it on the old box before the switch-over"
		say "                   ('postqueue -p'; 'postqueue -f' retries now)."
	else
		say "Postfix queue:     empty"
	fi
	report_old_roundcube
}

# Local changes to Roundcube on the old box that the migration does not carry
# over: Roundcube is not in $STORAGE_ROOT, setup installs its own here and
# writes its own config.inc.php. They do not block: reported here, kept in
# save_reference (save_old_roundcube) and compared again in phase verify
# (verify_roundcube). Keep in sync with tools/upgrade-in-place-to-2604.sh.
report_old_roundcube() {
	section "Local changes to Roundcube on the old box"
	local t items x
	if [ "$(remote "test -d $RC_DIR && echo yes" 2> /dev/null || true)" != yes ]; then
		say "Roundcube is not installed in $RC_DIR on the old box."
		return 0
	fi
	t=$(mktemp -d)
	remote "find $RC_DIR/plugins -mindepth 1 -maxdepth 1 -type d -printf '%f\\n'" > "$t/plugins.txt" 2> /dev/null || true
	remote "head -c 1048577 $RC_DIR/config/config.inc.php" > "$t/config.inc.php" 2> /dev/null || rm -f "$t/config.inc.php"
	items=$(python3 -I -c "$ROUNDCUBE_PY" check "$t/config.inc.php" "$t/plugins.txt") || items="(the comparison failed)"
	rm -rf "$t"
	if [ -z "$items" ]; then
		say "None found (only what setup installs and writes)."
		return 0
	fi
	warn "Local changes to Roundcube on the old box that the migration does not carry over (they do not stop it):"
	while IFS= read -r x; do say "  $x"; done <<< "$items"
	# Not $STORAGE_ROOT: preflight runs before migrate_ssh sets it (B185).
	say "Roundcube is not part of ${OLD[CONF_STORAGE_ROOT]:-the data directory}: setup installs its own here and writes its own"
	say "config/config.inc.php. This tool keeps a copy of the old config.inc.php and of these plugin"
	say "directories in $OLD_RC. The old plugins are not copied back on their own: a plugin"
	say "for the old Roundcube can break the new one. Phase verify lists what is still missing, and"
	say "System Status warns about it until '$SELF --ack-local' (see README-fork.md)."
}

# The old box's config.inc.php, the names of all its plugin directories and a
# copy of those that setup does not install, in OLD_RC.
save_old_roundcube() {
	[ "$(remote "test -d $RC_DIR && echo yes" 2> /dev/null || true)" = yes ] || return 0
	local extra=() d rc=0
	rm -rf "$OLD_RC.new"
	(umask 077 && mkdir "$OLD_RC.new")
	remote "find $RC_DIR/plugins -mindepth 1 -maxdepth 1 -type d -printf '%f\\n'" 2> /dev/null \
		| LC_ALL=C sort > "$OLD_RC.new/plugins.txt" || true
	# The names are checked (letters, digits, "_", "." and "-", not first), so
	# they can go into the command line on the old box.
	while IFS= read -r d; do
		if [ -n "$d" ]; then extra+=("plugins/$d"); fi
	done < <(python3 -I -c "$ROUNDCUBE_PY" extra "$OLD_RC.new/plugins.txt")
	# shellcheck disable=SC2029
	old_side ssh "${SSH_ARGS[@]}" "$SSH_TARGET" "${REMOTE_SUDO}tar -C $RC_DIR -cf - config/config.inc.php ${extra[*]} 2> /dev/null" \
		< /dev/null | tar -C "$OLD_RC.new" --no-same-owner -xf - || rc=$?
	if [ "$rc" != 0 ]; then warn "Could not copy all of config.inc.php ${extra[*]} from the old box's Roundcube (exit code $rc)."; fi
	if [ -f "$OLD_RC.new/config/config.inc.php" ]; then mv "$OLD_RC.new/config/config.inc.php" "$OLD_RC.new/config.inc.php"; fi
	rm -rf "$OLD_RC.new/config"
	# The directory is root's only (0700). The old config.inc.php holds
	# Roundcube's key and maybe passwords; the plugin copies keep their modes,
	# so that "cp -a" brings back a plugin that the web server can read
	# (B186: with "chmod -R go=", Roundcube could not load it).
	chmod go= "$OLD_RC.new" "$OLD_RC.new/plugins.txt"
	if [ -f "$OLD_RC.new/config.inc.php" ]; then chmod go= "$OLD_RC.new/config.inc.php"; fi
	rm -rf "$OLD_RC"
	mv -T "$OLD_RC.new" "$OLD_RC"
	say "Kept the old box's Roundcube config.inc.php${extra[*]:+ and ${extra[*]}} in $OLD_RC."
}

# The names of the plugin directories of the Roundcube here, one per line.
roundcube_plugin_dirs() { # DIR
	[ -d "$1/plugins" ] || return 0
	find "$1/plugins" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' 2> /dev/null | LC_ALL=C sort
}

# Phase verify: what of the old Roundcube's local changes the new one does
# not have. The open items go to LOCAL_CHANGES (root's only), which System
# Status shows until --ack-local removes it; none: the file is removed.
# Sets RC_ITEMS for etc_report.
RC_ITEMS=
verify_roundcube() {
	RC_ITEMS=
	[ -f "$OLD_RC/plugins.txt" ] || return 0
	local x
	RC_ITEMS=$(python3 -I -c "$ROUNDCUBE_PY" verify "$OLD_RC/config.inc.php" "$OLD_RC/plugins.txt" \
		"$RC_DIR/config/config.inc.php" <(roundcube_plugin_dirs "$RC_DIR") \
		--json "$LOCAL_CHANGES" migrate-to-2604.sh "$SELF --ack-local") \
		|| { warn "Could not compare the new Roundcube with the old one ($OLD_RC)."; RC_ITEMS=; return 0; }
	if [ -z "$RC_ITEMS" ]; then
		say "Roundcube: the local changes of the old box's are all here (or there were none)."
		return 0
	fi
	warn "Local changes of the old box's Roundcube that the new one does not have:"
	while IFS= read -r x; do say "  $x"; done <<< "$RC_ITEMS"
	say "The old config.inc.php and plugin directories are in $OLD_RC. Bring back what the"
	say "new Roundcube supports, for example:"
	say "  cp -a $OLD_RC/plugins/NAME $RC_DIR/plugins/"
	say "  and add 'NAME' to \$config['plugins'] in $RC_DIR/config/config.inc.php"
	say "(cp -a keeps the plugin's modes; the web server, www-data, must be able to read it,"
	say "which phase verify checks.) Setup writes config.inc.php again on every run (also on"
	say "later updates)."
	say "System Status warns about these until '$SELF --ack-local' (or removing $LOCAL_CHANGES)."
}

# --ack-local: the open local changes are dealt with (or wanted no longer).
do_ack_local() {
	if [ ! -e "$LOCAL_CHANGES" ] && [ ! -L "$LOCAL_CHANGES" ]; then
		say "No open local changes ($LOCAL_CHANGES does not exist)."
		return 0
	fi
	rm -f "$LOCAL_CHANGES"
	say "Removed $LOCAL_CHANGES: System Status no longer warns about the local changes."
	say "(A new final check, --redo-from verify, lists what is still missing again.)"
}

# --check: list $STORAGE_ROOT on the old box with rsync, with the same target,
# SSH connection and remote command as the copy, which --check does not run
# otherwise (B167: an IPv6 address passed --check, then rsync failed on it).
check_rsync_old() {
	local rc=0
	command -v rsync > /dev/null || return 0     # installed by the migration
	[ -n "${OLD[RSYNC_VERSION]:-}" ] || return 0 # a blocker already
	old_side rsync --list-only -e "$RSYNC_RSH" "--rsync-path=$RSYNC_PATH" "$RSYNC_TARGET:$STORAGE_ROOT/" > /dev/null || rc=$?
	if [ "$rc" = 0 ]; then
		say "rsync:             works ($RSYNC_TARGET:$STORAGE_ROOT/)"
	else
		blocker "rsync could not list $STORAGE_ROOT on the old box (exit code $rc, see above); the copy uses the same command."
	fi
}

check_space() {
	local sr=$1
	if [ -z "$(state_get SIZE_TOTAL)" ]; then
		say "Measuring the size of $sr on the old box (this can take a few minutes)..."
		local out
		out=$(remote_bash "$SIZE_SCRIPT" "SR=$sr") || die "Could not measure $sr on the old box."
		local -A S=()
		load_kv S <<< "$out"
		check_old_values S
		state_set SIZE_TOTAL "${S[SIZE_TOTAL]:-0}"
		state_set SIZE_OWNCLOUD_BACKUP "${S[SIZE_OWNCLOUD_BACKUP]:-0}"
		state_set SIZE_BACKUP_CACHE "${S[SIZE_BACKUP_CACHE]:-0}"
		state_set SIZE_BACKUP_ENCRYPTED "${S[SIZE_BACKUP_ENCRYPTED]:-0}"
		state_set FILES_TOTAL "${S[FILES_TOTAL]:-0}"
		state_set FILES_OWNCLOUD "${S[FILES_OWNCLOUD]:-0}"
	fi
	local total copy margin need avail
	total=$(state_get SIZE_TOTAL)
	copy=$((total - $(state_get SIZE_BACKUP_CACHE)))
	if [ -z "$WITH_OWNCLOUD_BACKUP" ]; then copy=$((copy - $(state_get SIZE_OWNCLOUD_BACKUP))); fi
	if [ -n "$SKIP_LOCAL_BACKUPS" ]; then copy=$((copy - $(state_get SIZE_BACKUP_ENCRYPTED))); fi
	state_set SIZE_COPY "$copy"
	# Margin: 10% for growth, two copies of the Nextcloud database and of the
	# Nextcloud code that setup puts into owncloud-backup/ (rehearsal and real
	# run), and 3 GB for the software.
	margin=$((copy / 10 + 2 * (${OLD[NC_DB_BYTES]:-0} + 700 * 1024 * 1024) + 3 * 1024 * 1024 * 1024))
	need=$((copy + margin))
	avail=$(df -B1 --output=avail "$(nearest_dir "$sr")" | tail -n 1 | tr -d ' ')

	say "Data to copy:      $(human "$copy") (of $(human "$total") in $sr, $(state_get FILES_TOTAL) files and directories)"
	if [ "$(state_get SIZE_OWNCLOUD_BACKUP)" != 0 ] && [ -z "$WITH_OWNCLOUD_BACKUP" ]; then
		say "                   not copied: owncloud-backup/ $(human "$(state_get SIZE_OWNCLOUD_BACKUP)") (--with-owncloud-backup)"
	fi
	if [ "$(state_get SIZE_BACKUP_ENCRYPTED)" != 0 ] && [ -z "$SKIP_LOCAL_BACKUPS" ]; then
		say "                   includes local backups $(human "$(state_get SIZE_BACKUP_ENCRYPTED)") (--skip-local-backups)"
	fi
	say "Free on this box:  $(human "$avail") (needed with margin: $(human "$need"))"

	if phase_is_done sync_live || phase_is_done restore; then
		# Most of the data is here already, only warn when it gets tight.
		if [ "$avail" -lt $((margin / 2)) ]; then
			warn "Only $(human "$avail") free on this machine."
		fi
	elif [ "$avail" -lt "$need" ]; then
		blocker "Not enough disk space here: $(human "$avail") free, $(human "$need") needed."
	fi
}

# The old /etc, its Postfix settings and root's crontab, for reference. Taken
# on the first run and again in sync-final (old box stopped, latest state).
snapshot_old_etc() {
	say "Saving a copy of the old box's /etc, 'postconf -n' and root's crontab in $STATE_DIR..."
	local rc=0 um
	um=$(umask)
	umask 077
	# shellcheck disable=SC2029
	old_side ssh "${SSH_ARGS[@]}" "$SSH_TARGET" "${REMOTE_SUDO}tar -C / --numeric-owner -czf - etc 2> /dev/null" \
		< /dev/null > "$STATE_DIR/old-etc.tar.gz.new" || rc=$?
	# tar exits with 1 when a file changed while it was read.
	[ "$rc" -le 1 ] || die "Could not copy /etc from the old box (exit code $rc)."
	mv "$STATE_DIR/old-etc.tar.gz.new" "$STATE_DIR/old-etc.tar.gz"
	rm -rf "$STATE_DIR/old-etc"
	mkdir -p "$STATE_DIR/old-etc"
	tar -C "$STATE_DIR/old-etc" --numeric-owner -xzf "$STATE_DIR/old-etc.tar.gz" \
		|| die "Could not unpack $STATE_DIR/old-etc.tar.gz."
	remote "postconf -n" > "$STATE_DIR/old-postconf.txt" 2> /dev/null || true
	remote "crontab -l -u root" > "$STATE_DIR/old-root-crontab.txt" 2> /dev/null || true
	umask "$um"
	state_set ETC_SAVED_AT "$(date -u +%FT%TZ)"
}

save_old_users() {
	local um
	um=$(umask)
	umask 077
	if ! remote "getent passwd" > "$STATE_DIR/old-passwd.new" || ! remote "getent group" > "$STATE_DIR/old-group.new" \
		|| [ ! -s "$STATE_DIR/old-passwd.new" ] || [ ! -s "$STATE_DIR/old-group.new" ]; then
		die "Could not read the users and groups of the old box."
	fi
	mv "$STATE_DIR/old-passwd.new" "$STATE_DIR/old-passwd"
	mv "$STATE_DIR/old-group.new" "$STATE_DIR/old-group"
	umask "$um"
}

# Copies of things outside $STORAGE_ROOT, for reference and for later phases.
save_reference() {
	if [ "$(state_get REFERENCE_SAVED)" = 1 ]; then return 0; fi
	snapshot_old_etc
	save_old_users
	local um
	um=$(umask)
	umask 077
	remote "dpkg-query -W -f '\${binary:Package} \${Version}\n'" > "$STATE_DIR/old-packages.txt" 2> /dev/null || true
	if [ "${OLD[HAS_BACKUP_SSH_KEY]:-0}" = 1 ]; then
		remote "cat /root/.ssh/id_rsa_miab" > "$STATE_DIR/old-id_rsa_miab" || die "Could not read /root/.ssh/id_rsa_miab on the old box."
		remote "cat /root/.ssh/id_rsa_miab.pub" > "$STATE_DIR/old-id_rsa_miab.pub" || true
	fi
	umask "$um"
	save_old_roundcube
	state_set REFERENCE_SAVED 1
}

# A rough estimate of the downtime: everything from stop-old to verify.
estimate_downtime() {
	local files oc nc steps=0 cnt refresh reh
	files=$(state_get FILES_TOTAL)
	files=${files:-0}
	oc=$(state_get FILES_OWNCLOUD)
	oc=${oc:-0}
	nc=${OLD[NC_VERSION]:-$(state_get NC_VERSION)}
	if [[ $nc =~ ^([0-9]+) ]] && [ "${BASH_REMATCH[1]}" -lt 34 ]; then steps=$((34 - BASH_REMATCH[1])); fi
	cnt=$(state_get LIVE_SYNC_COUNT)
	refresh=$(state_get LAST_LIVE_SYNC_SECONDS)
	reh=$(state_get REHEARSAL_SETUP_SECONDS)

	local flo fhi fwhy wlo whi slo shi swhy vlo vhi
	if [ "${cnt:-0}" -ge 2 ] && [ -n "$refresh" ]; then
		flo=$refresh fhi=$((refresh * 3 / 2)) fwhy="as long as the last refresh"
	else
		flo=$((files / 20000 + 60)) fhi=$((files / 2000 + 300)) fwhy="guessed; run --sync-only once more to measure it"
	fi
	wlo=$((2 * files / 50000)) whi=$((2 * files / 10000))
	if [ -n "$reh" ]; then
		slo=$((reh / 2)) shi=$reh swhy="the rehearsal took $(fmt_dur "$reh"); faster now that the packages are installed"
	else
		slo=$((900 + steps * 120 + steps * oc / 50000)) shi=$((1800 + steps * 600 + steps * oc / 10000))
		swhy="15-30 min packages + $steps Nextcloud upgrade steps over $oc files; --rehearse measures it"
	fi
	vlo=$((files / 100000)) vhi=$((files / 20000))
	say "Expected downtime, roughly (from stopping the old box to the end of the checks):"
	say "  final copy        $(fmt_dur "$flo") - $(fmt_dur "$fhi")  ($fwhy)"
	say "  file owners       $(fmt_dur "$wlo") - $(fmt_dur "$whi")  (two passes over $files files)"
	say "  setup             $(fmt_dur "$slo") - $(fmt_dur "$shi")  ($swhy)"
	say "  checks            $(fmt_dur "$vlo") - $(fmt_dur "$vhi")"
	say "  total             $(fmt_dur $((flo + wlo + slo + vlo))) - $(fmt_dur $((fhi + whi + shi + vhi)))"
	say "Then the DNS change takes effect over 1-3 days (see README-fork.md, 'Switch DNS')."
}

show_plan_ssh() {
	section "Plan"
	say "Old box:   $SSH_TARGET  ${OLD[CONF_PUBLIC_IP]:-} ${OLD[CONF_PUBLIC_IPV6]:-}"
	say "New box:   this machine  $NEW_PUBLIC_IP ${NEW_PUBLIC_IPV6:-}"
	say "Hostname:  $NEW_PRIMARY_HOSTNAME"
	say "Data:      $RSYNC_TARGET:$STORAGE_ROOT -> $STORAGE_ROOT"
	if [ "$NEW_PRIMARY_HOSTNAME" != "${OLD[CONF_PRIMARY_HOSTNAME]:-}" ]; then
		warn "The hostname changes from ${OLD[CONF_PRIMARY_HOSTNAME]:-} to $NEW_PRIMARY_HOSTNAME.
Then MX/NS records, the TLS certificate and all clients must be changed as well."
	fi
	say
	say "1. Copy the data while the old box keeps running (can take hours)."
	say "   Optional: --rehearse runs setup once on that copy, the old box keeps running."
	say "2. Stop mail, web, cron and the update timers on the old box - the downtime"
	say "   starts (you are asked first)."
	say "3. Copy the changes, run setup here (Nextcloud ${OLD[NC_VERSION]:-} -> 34), fix the file owners."
	say "4. Check the result and show how to test the new box and what to change in DNS."
	say "The old box keeps all its data. '$SELF --rollback' starts its services again."
	say
	estimate_downtime
}

# ---------------------------------------------------------------------------
# Making sure nothing writes to $STORAGE_ROOT while it is copied.

# Wait until no process on the old box (old) or here (local) uses $STORAGE_ROOT.
# "rollback" (local only): wait at most a minute, then end this machine's
# backup jobs and only warn about the rest, so that the old box is not left down.
wait_quiet() {
	local where=$1 mode=${2:-} label out start now shown=0 timeout=$QUIET_TIMEOUT pids
	if [ "$where" = old ]; then label="on the old box"; else label="on this machine"; fi
	if [ "$mode" = rollback ] && [ "$timeout" -gt 60 ]; then timeout=60; fi
	start=$(date +%s)
	while :; do
		if [ "$where" = old ]; then
			out=$(remote_bash "$QUIET_SCRIPT" "SR=$STORAGE_ROOT") || die "Could not check the processes on the old box."
		else
			out=$(local_bash "$QUIET_SCRIPT" "SR=$STORAGE_ROOT") || die "Could not check the processes on this machine."
		fi
		out=$(grep '^BUSY ' <<< "$out" | sed 's/^BUSY /  /' | printable || true)
		if [ -z "$out" ]; then
			if [ "$shown" = 1 ]; then say "Nothing $label uses $STORAGE_ROOT any more."; fi
			return 0
		fi
		now=$(date +%s)
		if [ "$mode" = rollback ] && [ $((now - start)) -ge "$timeout" ]; then
			# The old box takes over the backup target again: a backup still running
			# here must not write to it at the same time. Duplicity cleans up an
			# interrupted backup on its next run.
			# Found like wait_backup_done does: pkill -f would also end any process
			# whose command line only names them (an editor, a tmux server).
			pids=$(local_bash "$BACKUP_PIDS_SCRIPT" | paste -sd ' ' || true)
			if [ -n "$pids" ]; then
				warn "Ending the backup that is still running on this machine (PID $pids)."
				# shellcheck disable=SC2086 # a list of PIDs
				kill -TERM $pids 2> /dev/null || true
				sleep 10
				pids=$(local_bash "$BACKUP_PIDS_SCRIPT" | paste -sd ' ' || true)
				# shellcheck disable=SC2086 # a list of PIDs
				if [ -n "$pids" ]; then kill -KILL $pids 2> /dev/null || true; fi
				sleep 2
			fi
			out=$(local_bash "$QUIET_SCRIPT" "SR=$STORAGE_ROOT" | grep '^BUSY ' | sed 's/^BUSY /  /' | printable || true)
			if [ -n "$out" ]; then
				warn "These processes on this machine still use $STORAGE_ROOT (PID, why, command):
$out
The rollback copies nothing here, so it continues. End them before the next attempt."
			fi
			return 0
		fi
		if [ $((now - start)) -ge "$timeout" ]; then
			die "These processes $label still use $STORAGE_ROOT after $(fmt_dur "$timeout") (PID, why, command):
$out
Copying now could take over half-written databases. Let them finish (or end them),
then run the command again."
		fi
		if [ "$shown" = 0 ] || [ $(((now - start) % 120)) -lt 10 ]; then
			say "Waiting until nothing $label uses $STORAGE_ROOT any more (at most $(fmt_dur "$timeout")):"
			say "$out"
			shown=1
		fi
		sleep 10
	done
}

# Only numbers count as PIDs of the old box (B154).
backup_pids() { remote_bash "$BACKUP_PIDS_SCRIPT" | { grep -E '^[0-9]+$' || true; }; }

# A Mail-in-a-Box backup that is running (the nightly one starts at 01:04,
# /etc/cron.d/mailinabox-nightly): wait until it has finished, at most
# BACKUP_WAIT seconds. Only before anything is stopped, so Ctrl-C is safe.
# Sets BACKUP_WAITED. Keep in sync with tools/upgrade-in-place-to-2604.sh
# (there on that box, without LABEL).
wait_backup_done() { # [LABEL]
	local label=${1:-} pids start fails=0
	BACKUP_WAITED=
	pids=$(backup_pids | paste -sd ' ')
	[ -n "$pids" ] || return 0
	BACKUP_WAITED=1
	start=$(date +%s)
	say "A Mail-in-a-Box backup is running$label (PID $pids). Waiting until it has finished"
	say "(at most $(fmt_dur "$BACKUP_WAIT"); nothing was stopped yet, so Ctrl-C is safe here)..."
	while :; do
		# errexit does not apply in a command substitution: a failed check
		# (e.g. ssh) must not count as "finished".
		if ! pids=$(backup_pids); then
			fails=$((fails + 1))
			echo
			[ "$fails" -lt 3 ] || die "Could not check $fails times in a row whether the backup$label still runs.
Nothing was stopped yet. Run the command again."
			warn "Could not check whether the backup$label still runs; trying again."
			sleep 30
			continue
		fi
		fails=0
		[ -n "$pids" ] || break
		if [ $(($(date +%s) - start)) -ge "$BACKUP_WAIT" ]; then
			echo
			die "The backup$label still runs after $(fmt_dur "$BACKUP_WAIT") (PID $(paste -sd ' ' <<< "$pids")).
Nothing was stopped yet. Run the command again when it has finished."
		fi
		printf '.'
		sleep 30
	done
	echo
	say "The backup$label has finished (waited $(fmt_dur $(($(date +%s) - start))))."
}

local_units() {
	local u
	for u in "${LOCAL_UNITS[@]}"; do
		if systemctl cat "$u" > /dev/null 2>&1; then echo "$u"; fi
	done
}

# Disable those of the given units that are enabled, and remember them for
# local_unquiesce. A masked unit reports "masked-runtime", not "enabled": a
# unit still masked in /run (by an older run of this script, without a reboot
# since) is unmasked for the check and the disable, then masked again.
local_disable() {
	local u st en=() remask=()
	for u in "$@"; do
		st=$(systemctl is-enabled "$u" 2> /dev/null || true)
		if [ "$st" = masked-runtime ]; then
			systemctl unmask --runtime --quiet "$u" 2> /dev/null || true
			remask+=("$u")
			st=$(systemctl is-enabled "$u" 2> /dev/null || true)
		fi
		if [ "$st" = enabled ]; then en+=("$u"); fi
	done
	if [ ${#en[@]} -gt 0 ]; then
		systemctl disable --quiet "${en[@]}" || warn "Could not disable ${en[*]} here."
	fi
	for u in "${remask[@]}"; do
		systemctl mask --runtime --quiet "$u" 2> /dev/null || warn "Could not mask $u here."
	done
	[ ${#en[@]} -gt 0 ] || return 0
	state_set LOCAL_DISABLED "$(echo "$(state_get LOCAL_DISABLED) ${en[*]}" | tr ' ' '\n' | awk 'NF && !seen[$0]++' | tr '\n' ' ')"
}

# Once setup has run here, nothing here may run while rsync replaces
# $STORAGE_ROOT: stop the Mail-in-a-Box units and mask them in /run.
# "disable" also disables them, so that a reboot does not start them; setup
# (local_unquiesce) enables them again. "rollback" (with "disable") does not
# stop at processes that still use $STORAGE_ROOT (see wait_quiet).
local_quiesce() {
	local units=() u
	mapfile -t units < <(local_units)
	[ ${#units[@]} -gt 0 ] || return 0
	say "Stopping the Mail-in-a-Box services on this machine (they are started again by setup)..."
	if [ "${1:-}" = disable ]; then local_disable "${units[@]}"; fi
	for u in "${units[@]}"; do
		systemctl mask --runtime --quiet "$u" 2> /dev/null || warn "Could not mask $u here."
	done
	systemctl stop "${units[@]}" 2> /dev/null || warn "Not all services stopped here: ${units[*]}"
	state_set LOCAL_MASKED 1
	wait_quiet local "${2:-}"
}

local_unquiesce() {
	local units=() list
	if [ "$(state_get LOCAL_MASKED)" = 1 ]; then
		mapfile -t units < <(local_units)
		if [ ${#units[@]} -gt 0 ]; then systemctl unmask --runtime --quiet "${units[@]}" 2> /dev/null || true; fi
		state_set LOCAL_MASKED ""
	fi
	list=$(state_get LOCAL_DISABLED)
	if [ -n "$list" ]; then
		# shellcheck disable=SC2086 # a list of unit names
		systemctl enable --quiet $list || warn "Could not enable $list again."
		state_set LOCAL_DISABLED ""
	fi
}

local_needs_quiesce() { [ "$(state_get CONF_WRITTEN)" = 1 ] || [ -f /etc/mailinabox.conf ]; }

# The state of the units stopped on the old box: OLD_ACTIVE_NOW (running
# again) and OLD_STAMPS_NOW (unit=last start time).
old_status() {
	local out kind u v units
	OLD_ACTIVE_NOW='' OLD_STAMPS_NOW=''
	units=$(state_get OLD_SERVICES)
	out=$(remote_bash "$OLD_STATUS_SCRIPT" "UNITS=$units") \
		|| die "Could not read the state of the services on the old box."
	while read -r kind u v; do
		# Only the units asked about, and a number for the start time (B154).
		case "$kind" in
			ACTIVE | STAMP)
				case " $units " in
					*" $u "*) ;;
					*) die "The old box reported the state of a unit it was not asked about: $(printf '%q' "$u")" ;;
				esac
				if [ "$kind" = STAMP ] && ! [[ $v =~ ^[0-9]*$ ]]; then
					die "The old box reported a start time of an unexpected form for $u: $(printf '%q' "$v")"
				fi
				;;
		esac
		case "$kind" in
			ACTIVE) OLD_ACTIVE_NOW="$OLD_ACTIVE_NOW $u" ;;
			STAMP) OLD_STAMPS_NOW="$OLD_STAMPS_NOW $u=$v" ;;
		esac
	done <<< "$out"
	OLD_ACTIVE_NOW=${OLD_ACTIVE_NOW# }
	OLD_STAMPS_NOW=${OLD_STAMPS_NOW# }
}

# The units that run again or were started again since they were stopped.
old_changed_units() {
	local -A before=()
	local p list=
	for p in $(state_get OLD_STAMPS); do before[${p%%=*}]=${p#*=}; done
	for p in $OLD_STAMPS_NOW; do
		# A start sets a new, non-zero time; 0 or nothing means systemd unloaded the unit.
		case "${p#*=}" in "" | 0) continue ;; esac
		if [ "${before[${p%%=*}]-}" != "${p#*=}" ]; then list="$list ${p%%=*}"; fi
	done
	for p in $OLD_ACTIVE_NOW; do
		case " $list " in *" $p "*) ;; *) list="$list $p" ;; esac
	done
	echo "${list# }"
}

# Mask and stop units on the old box and remember when they were last started.
stop_old_units() {
	local unit_list=$1 out
	out=$(remote_bash "$OLD_STOP_SCRIPT" "UNITS=$unit_list") || die "Could not stop the services on the old box."
	if grep -q '^STOPFAILED' <<< "$out"; then
		die "Could not stop all of these on the old box: $unit_list"
	fi
	if grep -q '^NOMASK ' <<< "$out"; then
		warn "Could not mask on the old box (unit file in /etc/systemd/system?): $(sed -n 's/^NOMASK //p' <<< "$out" | printable | tr '\n' ' ')
They are stopped, but something could start them again; the final copy checks for that."
	fi
	old_status
	state_set OLD_STAMPS "$OLD_STAMPS_NOW"
}

# ---------------------------------------------------------------------------
# Phases for the SSH source.

report_overwritten() {
	local d=$1 n m
	n=$(find "$d" -type f 2> /dev/null | wc -l)
	m=$(find "$d/mail/mailboxes" -type f \( -path '*/new/*' -o -path '*/cur/*' \) 2> /dev/null | wc -l)
	state_set OVERWRITTEN_DIRS "$(state_get OVERWRITTEN_DIRS) $d"
	say "$n files that this copy replaced or deleted here are kept in $d."
	if [ "$m" -gt 0 ]; then
		say "$m of them are mail messages (e.g. mail that reached this box after a DNS switch)."
		say "To put one folder of them back into a mailbox later, e.g.:"
		say "  doveadm import -u USER@DOMAIN maildir:$d/mail/mailboxes/DOMAIN/USER '' all"
		say "(see 'man doveadm-import'; messages that are on both boxes then exist twice)."
	fi
}

run_rsync() { # live|final
	local mode=$1
	local args=(-aHAXS --numeric-ids --delete "--partial-dir=$PARTIAL_DIR" --human-readable "--info=progress2,stats2"
		-e "$RSYNC_RSH" "--rsync-path=$RSYNC_PATH"
		"--exclude=/$MARKER" --exclude=/lost+found --exclude=/backup/cache/ "--exclude=/$OVERWRITTEN/")
	if [ -z "$WITH_OWNCLOUD_BACKUP" ]; then args+=(--exclude=/owncloud-backup/); fi
	if [ -n "$SKIP_LOCAL_BACKUPS" ]; then args+=(--exclude=/backup/encrypted/); fi
	if [ -n "$COMPRESS" ]; then args+=(-z); fi
	if [ "$mode" = live ] && [ -n "$BWLIMIT" ]; then args+=(--bwlimit="$BWLIMIT"); fi
	# The file list of the final copy is built first, so the percentage is right from the start.
	if [ "$mode" = final ]; then args+=(--no-inc-recursive); fi

	say "To copy: about $(human "$(state_get SIZE_COPY)") in $(state_get FILES_TOTAL) files and directories (measured"
	say "at the start). rsync shows how much it has copied; its percentage is only reliable"
	say "once it no longer shows 'ir-chk' (it is still reading the file list)."

	local clean_partial='' try=0 rc started bdir wait
	local st=() extra=()
	if [ "$(state_get RSYNC_INTERRUPTED)" = 1 ]; then clean_partial=1; fi
	state_set RSYNC_INTERRUPTED 1
	started=$(date +%s)
	while :; do
		try=$((try + 1))
		extra=() bdir=
		if [ "$(state_get NEW_RAN_LIVE)" = 1 ]; then
			# This machine ran as the mail server: keep what the copy replaces or deletes.
			bdir=$STORAGE_ROOT/$OVERWRITTEN/$(date -u +%Y%m%dT%H%M%SZ)-$mode-$try
			extra=(--backup "--backup-dir=$bdir")
		fi
		set +e
		rsync "${args[@]}" "${extra[@]}" "$RSYNC_TARGET:$STORAGE_ROOT/" "$STORAGE_ROOT/" 2>&1 \
			| python3 -I -c "$PROGRESS_PY" "$STATE_DIR/rsync-$mode.txt" "$LOG_FILE"
		st=("${PIPESTATUS[@]}")
		set -e
		FAILED_CMD=
		rc=${st[0]}
		if [ -n "$bdir" ] && [ -d "$bdir" ]; then report_overwritten "$bdir"; fi
		case "$rc" in
			10 | 12 | 30 | 35 | 255)
				if [ "$try" -le 3 ]; then
					wait=$((30 * (1 << (try - 1))))
					warn "rsync lost the connection (exit code $rc). Trying again in $wait seconds ($try of 3)..."
					sleep "$wait"
					continue
				fi
				;;
		esac
		break
	done
	# Also after a failed copy: it may already have replaced the paused custom.yaml.
	repause_backups

	local n
	n=$(sed -n 's/^Number of files: \([0-9,]*\) .*/\1/p' "$STATE_DIR/rsync-$mode.txt" 2> /dev/null | tr -d , | tail -n 1)
	if [ -n "$n" ]; then state_set FILES_TOTAL "$n"; fi
	if [ "$mode" = live ]; then
		state_set LAST_LIVE_SYNC_SECONDS "$(($(date +%s) - started))"
	else
		state_set LAST_FINAL_SYNC_SECONDS "$(($(date +%s) - started))"
	fi

	case "$rc" in
		0) ;;
		24) say "(Some files vanished during the copy. That is normal while the old box is running.)" ;;
		23)
			if [ "$mode" = final ]; then
				die "rsync could not copy everything (exit code 23, see above). Fix the cause and run the command again."
			fi
			warn "rsync could not copy everything (exit code 23). The final copy will try again."
			;;
		*) die "rsync failed with exit code $rc. Run the command again to resume the copy." ;;
	esac
	state_set RSYNC_INTERRUPTED ""
	# The data here is a copy of the old box again.
	state_set NEW_RAN_LIVE ""
	if [ -n "$clean_partial" ]; then
		# Only rsync's own (root's) directories, removed from within the directory
		# that holds them: other accounts can write in $STORAGE_ROOT and could put
		# a link in the path between find and rm (B164).
		find "$STORAGE_ROOT" -xdev -type d -name "$PARTIAL_DIR" -user root -prune -execdir rm -rf -- {} + 2> /dev/null || true
	fi
}

phase_sync_live() {
	section "Copying $STORAGE_ROOT while the old box is running"
	# Disabled as well: a reboot before the switch-over must not start them on the copy.
	if local_needs_quiesce; then local_quiesce disable; fi
	say "This is the long part. It can be interrupted and resumed: just run the command again."
	run_rsync live
	phase_mark_done sync_live
	state_set LAST_LIVE_SYNC "$(date -u +%FT%TZ)"
	state_set LIVE_SYNC_COUNT "$(($(state_get LIVE_SYNC_COUNT || true) + 1))"
}

# Mail in the old Postfix queue is not in $STORAGE_ROOT. Try to deliver it
# now, and stop unless the user accepts what is left.
handle_old_queue() {
	read_old_queue
	[ "${OLD[QUEUE_TOTAL]:-0}" -gt 0 ] 2> /dev/null || return 0
	say "${OLD[QUEUE_TOTAL]} messages are in the old box's Postfix queue. Trying to deliver them now (postqueue -f)..."
	remote "postqueue -f" > /dev/null 2>&1 || true
	local _
	for _ in 1 2 3 4 5 6; do
		sleep 10
		read_old_queue
		[ "${OLD[QUEUE_LOCAL]:-1}" != 0 ] || break
	done
	[ "${OLD[QUEUE_TOTAL]:-0}" -gt 0 ] 2> /dev/null || return 0
	remote "postqueue -p" 2> /dev/null | printable > "$STATE_DIR/old-postqueue.txt" || true
	state_set OLD_QUEUE_SAVED "${OLD[QUEUE_TOTAL]}"
	say "Still in the queue: ${OLD[QUEUE_TOTAL]} messages, ${OLD[QUEUE_LOCAL]:-?} of them for mailboxes of the box."
	say "The listing is in $STATE_DIR/old-postqueue.txt. The queue is not migrated; it stays on the old box."
	if [ "${OLD[QUEUE_LOCAL]:-1}" != 0 ]; then
		warn "Mail for the box's own mailboxes is still waiting in the old queue (e.g. spampd or
Dovecot were slow). It would only exist on the old box. To deliver it to the new box after
the switch-over, on the old box:
  postconf -e 'virtual_transport = smtp:[$NEW_PUBLIC_IP]:25'
  postsuper -r ALL; postfix start; postqueue -f
and when 'postqueue -p' shows no more of it: postfix stop, and set virtual_transport back
(its old value is in $STATE_DIR/old-postconf.txt)."
		confirm always "Stop the old box anyway?"
	fi
}

refuse_during_old_updates() {
	read_old_facts
	if [ "${OLD[APT_BUSY]:-0}" = 1 ]; then
		die "Package updates are running on the old box: apt-daily / unattended-upgrades, or a run
by hand (apt, dpkg, a management tool) that holds the lock of apt or dpkg.
Wait until they are finished and run the command again. Nothing was stopped yet."
	fi
}

# Returns when neither package updates on this machine nor a backup on the old
# box run, and stops when package updates run on the old box. During a wait
# the others can start: look at all of them again until nothing had to wait.
wait_until_idle() {
	refuse_during_old_updates
	while :; do
		wait_local_updates
		wait_backup_done " on the old box"
		[ -n "$LOCAL_WAITED$BACKUP_WAITED" ] || return 0
		refuse_during_old_updates
	done
}

phase_stop_old() {
	section "Stopping the old box"
	if [ ${#NET_BLOCKERS[@]} -gt 0 ] && [ -z "$SKIP_NETWORK_CHECKS" ]; then
		die "$(printf '%s\n' "${NET_BLOCKERS[@]}")
The old box was not stopped. Fix this first (or use --skip-network-checks)."
	fi
	if [ -n "$ASSUME_YES" ] && [ -z "$SWITCH_OVER" ]; then
		die "--yes does not stop the old box on its own. Add --switch-over, or run without --yes."
	fi
	wait_until_idle
	handle_old_queue
	session_check

	say "These units will be stopped on $OLD_HOST: ${OLD[ACTIVE_UNITS]:-}"
	say "They are masked in /run until the next reboot of the old box ('systemctl mask --runtime'),"
	say "so that nothing starts them again (sockets, package updates, backups). The data and the"
	say "configuration of the old box are not changed. nsd keeps answering DNS. Mail sent to the"
	say "box meanwhile waits at the senders, who retry for days."
	if [ -s "$STATE_DIR/old-postqueue.txt" ]; then say "The old Postfix queue is listed in $STATE_DIR/old-postqueue.txt."; fi
	confirm "Stop the services on the old box now? The downtime starts."
	# Once more: the question may have been open for hours.
	wait_until_idle

	# Keep units recorded by an interrupted earlier attempt, for --rollback.
	local list
	list=$(echo "$(state_get OLD_SERVICES) ${OLD[ACTIVE_UNITS]:-}" | tr ' ' '\n' | awk 'NF && !seen[$0]++' | tr '\n' ' ')
	list=${list% }
	[ -n "$list" ] || die "None of the expected services runs on the old box (${OLD[ACTIVE_UNITS]:-nothing found})."
	state_set OLD_SERVICES "$list"
	state_set STOPPED_AT "$(date -u +%FT%TZ)"
	phase_mark_done stop_old
	stop_old_units "$list"
	wait_quiet old
}

phase_sync_final() {
	section "Copying the last changes (old box stopped)"
	old_status
	local changed
	changed=$(old_changed_units)
	if [ -n "$changed" ]; then
		warn "Started again on the old box since it was stopped: $changed. Stopping them again."
		stop_old_units "$(state_get OLD_SERVICES)"
	fi
	wait_quiet old
	if local_needs_quiesce; then local_quiesce disable; fi

	# The users and groups and /etc once more, now that nothing changes on the old box.
	save_old_users
	snapshot_old_etc

	local attempt
	for attempt in 1 2 3; do
		say "Recording counts and key fingerprints of the old box for the final check..."
		remote_bash "$FINGERPRINT_SCRIPT" "SR=$STORAGE_ROOT" > "$STATE_DIR/old-fingerprint.txt" \
			|| die "Could not read the fingerprints of the old box."
		run_rsync final
		# Anything that ran on the old box during the copy may have changed data after rsync read it.
		old_status
		changed=$(old_changed_units)
		if [ -z "$changed" ]; then
			state_set OLD_CHANGED_AFTER_FINAL ""
			phase_mark_done sync_final
			return 0
		fi
		warn "During the final copy these started on the old box: $changed.
What they changed may be missing here. Stopping them again and copying once more ($attempt of 3)."
		stop_old_units "$(state_get OLD_SERVICES)"
		wait_quiet old
	done
	die "Services on the old box keep starting again ($changed). Find out what starts them
('journalctl -u UNIT' on the old box), then run the command again."
}

write_mailinabox_conf() {
	# setup/start.sh treats this as a re-run: it runs setup/migrate.py on the copied
	# data first and keeps STORAGE_USER/STORAGE_ROOT/MTA_STS_MODE. It rewrites the
	# file with the IPs given in the environment (see run_setup). The other
	# settings of a file from an earlier run (FTS=off or NEXTCLOUD_SHARE_SCOPE=all,
	# set after a rehearsal) are kept: setup reads them as its defaults.
	# setup/start.sh sources the file as root, and management/utils.py takes
	# each value as it stands (no quotes to remove): only values that need no
	# quoting are written (B154).
	local keep="" v
	for v in "$STORAGE_USER" "$STORAGE_ROOT" "$NEW_PRIMARY_HOSTNAME" "$NEW_PUBLIC_IP" "$NEW_PUBLIC_IPV6" \
		"$NEW_PRIVATE_IP" "$NEW_PRIVATE_IPV6" "$MTA_STS_MODE"; do
		[[ $v =~ ^[A-Za-z0-9._:/-]*$ ]] \
			|| die "Not writing $(printf '%q' "$v") into /etc/mailinabox.conf: setup sources that file, so its values may only have letters, digits and . _ : / -"
	done
	if [ -f /etc/mailinabox.conf ]; then
		keep=$(grep -E '^[A-Z_][A-Z0-9_]*=' /etc/mailinabox.conf \
			| grep -vE '^(STORAGE_USER|STORAGE_ROOT|PRIMARY_HOSTNAME|PUBLIC_IP|PUBLIC_IPV6|PRIVATE_IP|PRIVATE_IPV6|MTA_STS_MODE)=' || true)
	fi
	{
		cat <<EOF
STORAGE_USER=$STORAGE_USER
STORAGE_ROOT=$STORAGE_ROOT
PRIMARY_HOSTNAME=$NEW_PRIMARY_HOSTNAME
PUBLIC_IP=$NEW_PUBLIC_IP
PUBLIC_IPV6=$NEW_PUBLIC_IPV6
PRIVATE_IP=$NEW_PRIVATE_IP
PRIVATE_IPV6=$NEW_PRIVATE_IPV6
MTA_STS_MODE=$MTA_STS_MODE
EOF
		if [ -n "$keep" ]; then printf '%s\n' "$keep"; fi
	} > /etc/mailinabox.conf.new
	chmod 644 /etc/mailinabox.conf.new
	mv /etc/mailinabox.conf.new /etc/mailinabox.conf
	state_set CONF_WRITTEN 1
}

# $STORAGE_ROOT/backup, checked once and then used through one open
# descriptor (B117). $STORAGE_ROOT is the home of the user-data account, which
# can rename backup/ and put a directory of its own in its place, with
# symlinks where this tool writes custom.yaml. It counts only as a directory
# of root's own, not writable by group or others, and the same one (device
# and inode) as at its path. Sets BACKUP_DIR to a path through the descriptor
# (/proc/PID/fd/N), or BACKUP_DIR_WHY and returns 1; backup_dir_close closes
# it. Keep in sync with tools/upgrade-in-place-to-2604.sh.
backup_dir_open() {
	local b=$STORAGE_ROOT/backup fd at st
	[ -z "$BACKUP_DIR" ] || return 0
	BACKUP_DIR_WHY=
	if [ -L "$b" ] || [ ! -d "$b" ]; then
		BACKUP_DIR_WHY="$b is missing or not a directory"
		return 1
	fi
	if ! { exec {fd}< "$b"; } 2> /dev/null; then
		BACKUP_DIR_WHY="cannot open $b"
		return 1
	fi
	# The open directory (stat -L of the descriptor) and the entry at the path (no -L).
	st=$(stat -L -c '%d:%i %u %a' "/proc/$BASHPID/fd/$fd" 2> /dev/null || true)
	at=$(stat -c '%d:%i %F' -- "$b" 2> /dev/null || true)
	if [ "$at" != "${st%% *} directory" ] || [ "$(cut -d' ' -f2 <<< "$st")" != 0 ] \
		|| [ $((8#$(cut -d' ' -f3 <<< "$st") & 8#022)) != 0 ]; then
		exec {fd}<&-
		BACKUP_DIR_WHY="$b is not a directory of root's own (owned by root, not writable by group or others)"
		return 1
	fi
	BACKUP_DIR=/proc/$BASHPID/fd/$fd
	BACKUP_DIR_FD=$fd
}

backup_dir_close() {
	if [ -n "$BACKUP_DIR_FD" ]; then exec {BACKUP_DIR_FD}<&-; fi
	BACKUP_DIR='' BACKUP_DIR_FD=''
}

# Only one box may ever back up to a backup target. Until the migration is
# finished, the copied backup/custom.yaml is replaced by "target: off" here.
# The files are changed only in the checked backup directory (B117).
pause_backups() {
	local b
	[ -e "$STORAGE_ROOT/backup" ] || [ -L "$STORAGE_ROOT/backup" ] || return 0
	if ! backup_dir_open; then
		warn "$BACKUP_DIR_WHY: backups are not paused on this machine. Turn them off yourself
(System > Backup Status) until the migration is finished."
		return 0
	fi
	b=$BACKUP_DIR
	if [ -e "$b/custom.yaml.migrate-saved" ] || [ -e "$b/custom.yaml.migrate-none" ]; then
		backup_dir_close
		return 0
	fi
	if [ -f "$b/custom.yaml" ]; then
		mv "$b/custom.yaml" "$b/custom.yaml.migrate-saved"
	else
		: > "$b/custom.yaml.migrate-none"
	fi
	(umask 077 && printf '%s\n' "# Backups paused by migrate-to-2604.sh until the migration is finished." \
		"# The real settings are in custom.yaml.migrate-saved." 'target: "off"' > "$b/custom.yaml")
	chmod 600 "$b/custom.yaml"
	backup_dir_close
	state_set BACKUPS_PAUSED 1
	say "Backups are paused on this machine until the migration is finished (backup/custom.yaml)."
}

# A copy (rsync --delete) replaces the paused backup/custom.yaml with the old
# box's real one and removes custom.yaml.migrate-saved/-none: pause again, with
# the settings just copied as the saved ones.
repause_backups() {
	local b
	[ "$(state_get BACKUPS_PAUSED)" = 1 ] && [ -d "$STORAGE_ROOT/backup" ] || return 0
	if ! backup_dir_open; then
		warn "$BACKUP_DIR_WHY: backups are not paused again after the copy. Turn them off yourself
(System > Backup Status) until the migration is finished."
		return 0
	fi
	b=$BACKUP_DIR
	# Still the paused file (an interrupted copy may have removed only its
	# marker; the next copy brings the real one).
	if grep -qs '^# Backups paused by migrate-to-2604\.sh' "$b/custom.yaml"; then
		backup_dir_close
		return 0
	fi
	rm -f "$b/custom.yaml.migrate-saved" "$b/custom.yaml.migrate-none"
	backup_dir_close
	pause_backups
}

resume_backups() {
	local b
	if ! backup_dir_open; then
		warn "$BACKUP_DIR_WHY: backups stay paused. Check it, then move backup/custom.yaml.migrate-saved
back to backup/custom.yaml yourself (or remove custom.yaml and custom.yaml.migrate-none)."
		return 0
	fi
	b=$BACKUP_DIR
	if [ -e "$b/custom.yaml.migrate-saved" ]; then
		mv "$b/custom.yaml.migrate-saved" "$b/custom.yaml"
		say "Backups resumed with the old box's settings (backup/custom.yaml${OLD[BACKUP_TARGET]:+, target ${OLD[BACKUP_TARGET]}})."
	elif [ -e "$b/custom.yaml.migrate-none" ]; then
		rm -f "$b/custom.yaml" "$b/custom.yaml.migrate-none"
		say "Backups resumed (local backups, the default)."
	fi
	backup_dir_close
	state_set BACKUPS_PAUSED ""
}

# The work of phase_prepare, also used by the rehearsal.
prepare_machine() {
	write_mailinabox_conf
	say "Wrote /etc/mailinabox.conf for $NEW_PRIMARY_HOSTNAME ($NEW_PUBLIC_IP ${NEW_PUBLIC_IPV6:-})."

	local tz=${OLD[TIMEZONE]:-}
	if [ "$(state_get SOURCE_MODE)" = ssh ] && [ -z "$KEEP_TIMEZONE" ] && [ -n "$tz" ] \
		&& [ -e "/usr/share/zoneinfo/$tz" ] \
		&& [ "$tz" != "$(timedatectl show -p Timezone --value 2> /dev/null || true)" ]; then
		say "Setting the time zone to $tz, as on the old box."
		timedatectl set-timezone "$tz" || warn "Could not set the time zone."
	fi

	# The SSH key for rsync backup targets (setup/system.sh only creates one if
	# it is missing), so that the backup server keeps accepting this box.
	if [ -s "$STATE_DIR/old-id_rsa_miab" ] && [ ! -f /root/.ssh/id_rsa_miab ]; then
		say "Taking over the backup SSH key /root/.ssh/id_rsa_miab."
		install -d -m 700 /root/.ssh
		install -m 600 "$STATE_DIR/old-id_rsa_miab" /root/.ssh/id_rsa_miab
		if [ -s "$STATE_DIR/old-id_rsa_miab.pub" ]; then
			install -m 644 "$STATE_DIR/old-id_rsa_miab.pub" /root/.ssh/id_rsa_miab.pub
		fi
	fi

	# The greylisting exceptions are a fork feature that lives in /etc
	# (setup/mail-postfix.sh reads the file). Not in a backup: only over SSH.
	# Only a regular file, reached without following a link (B166).
	local gb=/etc/postfix/greylist_bypass_senders
	if { [ -e "$STATE_DIR/old-etc$gb" ] || [ -L "$STATE_DIR/old-etc$gb" ]; } && [ ! -e "$gb" ] && [ ! -L "$gb" ]; then
		say "Taking over the greylisting exceptions $gb from the old box."
		mkdir -p "$(dirname "$gb")"
		python3 -I -c "$TAKE_OLD_FILE_PY" "$STATE_DIR/old-etc" "${gb#/}" "$gb" || true
	fi

	if [ "$(state_get SOURCE_MODE)" = ssh ]; then
		pause_backups
		# rsync copied numeric IDs. The system users (opendkim, spampd, postgrey,
		# user-data, ...) get other IDs here and do not exist yet. Park every owner
		# that is not already the same here at ID + offset; setup re-owns its own
		# directories by name, and phase_ownership maps the rest by name.
		say "Parking file owners that are unknown here (placeholder IDs)..."
		python3 -I -c "$UIDMAP_PY" shift "$STORAGE_ROOT" "$ID_OFFSET" \
			"$STATE_DIR/old-passwd" "$STATE_DIR/old-group" "$OVERWRITTEN" \
			|| die "Could not change the owners in $STORAGE_ROOT."
	fi
}

phase_prepare() {
	section "Preparing this machine"
	prepare_machine
	phase_mark_done prepare
}

# Run this fork's setup/start.sh. Sets SETUP_SECONDS.
run_setup() {
	local nc=${OLD[NC_VERSION]:-$(state_get NC_VERSION)}
	if [ -n "$nc" ] && [ "${nc%%.*}" -lt 34 ] 2> /dev/null; then
		say "Nextcloud is upgraded step by step from $nc to 34 (one major version per step,"
		say "SQLite database). Depending on the size of the database this takes from"
		say "minutes to more than an hour. A copy of the database goes to owncloud-backup/."
	fi
	local envs=(NONINTERACTIVE=1 SKIP_NETWORK_CHECKS=1 MIAB_SETUP_TOOL=migrate-to-2604.sh
		"PRIMARY_HOSTNAME=$NEW_PRIMARY_HOSTNAME"
		"PUBLIC_IP=$NEW_PUBLIC_IP" "PUBLIC_IPV6=$NEW_PUBLIC_IPV6"
		"STORAGE_USER=$STORAGE_USER" "STORAGE_ROOT=$STORAGE_ROOT")
	if [ -n "$NEW_PRIVATE_IP" ]; then envs+=("PRIVATE_IP=$NEW_PRIVATE_IP"); fi
	if [ -n "$NEW_PRIVATE_IPV6" ]; then envs+=("PRIVATE_IPV6=$NEW_PRIVATE_IPV6"); fi

	# $STORAGE_ROOT holds the copy of the old box (or of its backup), and its
	# mailinabox.version says which migrations the copy still needs. A record of
	# an earlier setup run on this machine (the rehearsal, a run before a
	# rollback) is of the data that the copy replaced: setup would stop at the
	# lower number of the copy (B211). Root's own file in a directory of root's.
	rm -f /var/lib/mailinabox/storage-migration

	local rc=0 started
	started=$(date +%s)
	(cd "$MIAB_DIR" && env "${envs[@]}" setup/start.sh) < /dev/null || rc=$?
	FAILED_CMD=
	SETUP_SECONDS=$(($(date +%s) - started))
	say "Setup ran for $(fmt_dur "$SETUP_SECONDS")."
	return "$rc"
}

phase_setup() {
	section "Running Mail-in-a-Box setup ($(cd "$MIAB_DIR" && git describe --always --tags 2> /dev/null || echo "$MIAB_DIR"))"
	local_unquiesce
	if [ "$(state_get SOURCE_MODE)" = ssh ]; then
		# From here on this machine may receive mail: later copies keep what they replace.
		state_set NEW_RAN_LIVE 1
		state_set SETUP_STARTED_AT "$(date -u +%FT%TZ)"
	fi
	local rc=0
	run_setup || rc=$?
	if [ "$rc" != 0 ]; then
		die "Setup failed (exit code $rc). See the output above and $LOG_FILE.
Fix the cause and run this command again; it continues with setup."
	fi
	state_set SETUP_SECONDS "$SETUP_SECONDS"
	# Setup stops cron while it runs and starts it again at the end (B82); a
	# cron stopped here before the copy stays stopped until now.
	systemctl start cron.service 2> /dev/null || true
	phase_mark_done setup
}

restart_local_services() {
	local s
	for s in postfix dovecot opendkim opendmarc spampd postgrey nginx "php$PHP_VER-fpm" mailinabox munin-node cron; do
		if systemctl cat "$s.service" > /dev/null 2>&1; then
			systemctl restart "$s" || warn "$s did not start, see 'journalctl -u $s'."
		fi
	done
}

map_owners() {
	python3 -I -c "$UIDMAP_PY" map "$STORAGE_ROOT" "$ID_OFFSET" \
		"$STATE_DIR/old-passwd" "$STATE_DIR/old-group" "$OVERWRITTEN" \
		|| die "Could not change the owners in $STORAGE_ROOT. Run the command again after fixing the cause."
}

# --from-backup: there is no list of the old users. Fix what belongs to the
# storage user and report every owner that setup does not use.
fix_restored_owners() {
	local su sg f e
	su=$(id -u "$STORAGE_USER")
	sg=$(id -g "$STORAGE_USER")
	chown "$STORAGE_USER:$STORAGE_USER" "$STORAGE_ROOT"
	# $STORAGE_ROOT belongs to the storage user, who could put links there: below
	# it no link is followed (chown -h), and in a tree each entry is changed from
	# within the directory that holds it (find -execdir), so that a link put
	# into the path meanwhile is not followed either (B166).
	if [ -f "$STORAGE_ROOT/mailinabox.version" ]; then chown -h "$STORAGE_USER:$STORAGE_USER" "$STORAGE_ROOT/mailinabox.version"; fi
	if [ -d "$STORAGE_ROOT/www" ]; then find "$STORAGE_ROOT/www" -execdir chown -h "$STORAGE_USER:$STORAGE_USER" -- {} +; fi
	# The storage user's dotfiles (its home directory is $STORAGE_ROOT).
	for e in "$STORAGE_ROOT"/.[!.]* "$STORAGE_ROOT"/..?*; do
		[ -e "$e" ] || [ -L "$e" ] || continue
		case "${e##*/}" in "$MARKER" | "$OVERWRITTEN") continue ;; esac
		find "$e" -execdir chown -h "$STORAGE_USER:$STORAGE_USER" -- {} + 2> /dev/null || true
	done

	f=$STATE_DIR/foreign-owners.txt
	find "$STORAGE_ROOT" -xdev \( -nouser -o -nogroup \
		-o \( -uid +999 ! -uid 65534 ! -uid "$su" \) -o \( -gid +999 ! -gid 65534 ! -gid "$sg" \) \) \
		-printf '%U:%G (%u:%g) %p\n' 2> /dev/null > "$f" || true
	if [ -s "$f" ]; then
		warn "$(wc -l < "$f") files in $STORAGE_ROOT have owners that setup does not use. duplicity restored
them with the old numbers, which may belong to other accounts here (e.g. 1000). Owners and counts:"
		cut -d' ' -f1,2 "$f" | sort | uniq -c | sort -rn | head -n 15
		say "All of them are listed in $f. Change them with chown where needed."
	fi
}

phase_ownership() {
	section "Fixing file owners"
	if [ "$(state_get SOURCE_MODE)" = ssh ]; then
		map_owners
	else
		fix_restored_owners
	fi
	say "Restarting the services..."
	restart_local_services
	phase_mark_done ownership
}

phase_extras() {
	section "Copying Z-Push device state and munin graphs"
	if [ -n "$NO_EXTRAS" ]; then
		say "Skipped (--no-extras)."
		phase_mark_done extras
		return 0
	fi
	local args=(-aHAX --numeric-ids -e "$RSYNC_RSH" --rsync-path="$RSYNC_PATH")
	if [ "${OLD[HAS_ZPUSH]:-0}" = 1 ]; then
		# Same Z-Push 2.7 state format; without it every phone does a full resync.
		mkdir -p /var/lib/z-push
		old_side rsync "${args[@]}" "$RSYNC_TARGET:/var/lib/z-push/" /var/lib/z-push/ || warn "Could not copy the Z-Push state."
		chown -R www-data:www-data /var/lib/z-push
		chmod 750 /var/lib/z-push
		say "Z-Push state copied."
	fi
	if [ "${OLD[HAS_MUNIN]:-0}" = 1 ] && id munin > /dev/null 2>&1; then
		mkdir -p /var/lib/munin
		old_side rsync "${args[@]}" "$RSYNC_TARGET:/var/lib/munin/" /var/lib/munin/ || warn "Could not copy the munin data."
		chown -R munin:munin /var/lib/munin
		say "munin graphs copied."
	fi
	systemctl restart "php$PHP_VER-fpm" || true
	phase_mark_done extras
}

# --rehearse: setup on the live copy while the old box keeps running. It
# installs the packages ahead of time and measures how long setup takes.
do_rehearsal() {
	section "Rehearsal: running setup on the copy (the old box keeps running)"
	say "Setup runs here on the data copied so far. Cron and the backups stay off here, and"
	say "the Mail-in-a-Box services here are stopped and disabled afterwards. Nothing on the old box"
	say "changes. The switch-over later copies the data again and runs setup once more."
	confirm "Run the rehearsal now?"
	# Its time is the estimate of the downtime.
	wait_local_updates
	prepare_machine
	local_unquiesce
	# Keep cron off: no backups, no Nextcloud reminder mails from the copy. Bring the
	# installed packages up to date first, so that no package update restarts it.
	say "Updating the installed packages..."
	apt-get -q -q update < /dev/null || true
	DEBIAN_FRONTEND=noninteractive apt-get -q -q -y upgrade < /dev/null || warn "apt-get upgrade failed; setup tries again."
	# Disabled too, so that a reboot does not start it (local_unquiesce enables it again).
	local_disable cron.service
	systemctl mask --runtime --quiet cron.service 2> /dev/null || true
	systemctl stop cron.service 2> /dev/null || true
	state_set LOCAL_MASKED 1
	local rc=0
	run_setup || rc=$?
	if [ "$rc" != 0 ]; then
		local_quiesce disable
		die "Setup failed during the rehearsal (exit code $rc). Nothing on the old box was changed.
Fix the cause (see the output above), then run --rehearse again, or continue as usual."
	fi
	section "Rehearsal: file owners"
	map_owners
	# Disabled as well: the rehearsal upgraded the packages, and a reboot
	# (new kernel) must not start cron and the services on the copy.
	local_quiesce disable
	state_set REHEARSAL_SETUP_SECONDS "$SETUP_SECONDS"
	state_set REHEARSED_AT "$(date -u +%FT%TZ)"
	section "Rehearsal done"
	say "Setup took $(fmt_dur "$SETUP_SECONDS"). The packages are installed now; the services here are"
	say "stopped again. Before the switch-over the next run copies the data again (old box running)."
	say
	estimate_downtime
	say
	say "Next: $SELF --sync-only to refresh the copy, then $SELF for the switch-over."
}

# ---------------------------------------------------------------------------
# Restore from a backup.

backup_passphrase() {
	# Like management/backup.py: only the first line of secret_key.txt is used
	# (gpg reads only one line; CRLF line endings from a copy via Windows are removed).
	local pass
	pass=$(head -n 1 "$BACKUP_KEY" | tr -d '\r\n[:space:]')
	[ ${#pass} -ge 43 ] || return 1
	printf '%s' "$pass"
}

phase_restore() {
	section "Restoring $STORAGE_ROOT from the backup"
	[ -r "$BACKUP_KEY" ] || die "Cannot read the backup key $BACKUP_KEY (--backup-key)."
	local url=$FROM_BACKUP
	if [[ $url != *://* ]]; then
		[ -d "$url" ] || die "$url is not a directory."
		url="file://$(cd "$url" && pwd)"
	fi
	if ! command -v duplicity > /dev/null; then install_packages duplicity; fi
	# duplicity restores owners by name. Create the storage user now (as setup
	# would), so that its files get its ID here and not the old number.
	if ! id -u "$STORAGE_USER" > /dev/null 2>&1; then
		say "Creating the user $STORAGE_USER (as setup does)."
		useradd -m "$STORAGE_USER"
	fi
	local pass
	pass=$(backup_passphrase) || die "The first line of $BACKUP_KEY is too short for a Mail-in-a-Box backup key (secret_key.txt)."
	mkdir -p "$STATE_DIR/duplicity-cache"
	# duplicity's temporary files go here, on the disk, and not in /tmp: that is
	# a tmpfs of half the RAM on 26.04, and duplicity does not start with less
	# than about 460 MiB free in it (B238, as B228). New for each run: a killed
	# duplicity leaves its files behind.
	rm -rf "$STATE_DIR/duplicity-tmp"
	mkdir -m 700 "$STATE_DIR/duplicity-tmp"
	# duplicity 3 only restores into an empty directory, --force or not, and
	# $STORAGE_ROOT has this tool's marker in it, what an interrupted restore
	# left, or lost+found of a disk of its own (B241). So it goes into a new
	# directory there, and its entries are then moved up (renames, no copy).
	# RESTORED_INTO is that directory once the restore is complete, and "moved"
	# once everything is in place, so that a run after an interruption goes on
	# from there.
	local part=$STORAGE_ROOT/$RESTORE_DIR e entries into
	into=$(state_get RESTORED_INTO)
	if [ "$into" != moved ] && { [ "$into" != "$part" ] || [ ! -d "$part" ]; }; then
		say "Restoring from $url. This takes a while for big boxes and starts over when interrupted."
		rm -rf "$part"
		mkdir -m 700 "$part"
		PASSPHRASE=$pass TMPDIR=$STATE_DIR/duplicity-tmp duplicity restore --progress \
			--archive-dir "$STATE_DIR/duplicity-cache" "$url" "$part" \
			|| die "duplicity could not restore the backup. Remote targets (S3, B2, rsync) may need
their credentials in the environment; see README-fork.md for the manual way."
		state_set RESTORED_INTO "$part"
	fi
	rm -rf "$STATE_DIR/duplicity-tmp"
	# $STORAGE_ROOT stays root's until everything is in place, then it gets the
	# owner and mode it had on the old box.
	if [ "$into" != moved ]; then
		mapfile -d '' -t entries < <(find "$part" -mindepth 1 -maxdepth 1 ! -name lost+found -print0)
		for e in "${entries[@]}"; do
			mv -T "$e" "$STORAGE_ROOT/${e##*/}" || die "Could not move $e to $STORAGE_ROOT."
		done
		chown --reference="$part" "$STORAGE_ROOT"
		chmod --reference="$part" "$STORAGE_ROOT"
		state_set RESTORED_INTO moved
	fi
	rm -rf "$part"

	# Backups leave out $STORAGE_ROOT/backup. Put the key back so that this box
	# can read the old backups and continue them. $STORAGE_ROOT belongs to the
	# storage user: the key goes only into a checked directory of root's own,
	# through its descriptor (B166, as B117).
	if [ ! -e "$STORAGE_ROOT/backup" ] && [ ! -L "$STORAGE_ROOT/backup" ]; then
		mkdir -m 700 "$STORAGE_ROOT/backup" 2> /dev/null || true
	fi
	if backup_dir_open; then
		if [ ! -f "$BACKUP_DIR/secret_key.txt" ]; then
			install -m 600 "$BACKUP_KEY" "$BACKUP_DIR/secret_key.txt"
		fi
		backup_dir_close
	else
		warn "$BACKUP_DIR_WHY: the backup key was not put back. Check it, then copy $BACKUP_KEY
to $STORAGE_ROOT/backup/secret_key.txt (mode 0600, in a directory of root's own) yourself."
	fi
	write_marker "$STORAGE_ROOT" "$(state_get TARGET_OWNER)"
	phase_mark_done restore
	state_set RESTORED_INTO ""
}

preflight_backup() {
	section "Checking the backup"
	BACKUP_KEY=${BACKUP_KEY:-$(state_get BACKUP_KEY)}
	[ -n "$BACKUP_KEY" ] || die "--from-backup needs --backup-key (the old box's backup/secret_key.txt)."
	[ -r "$BACKUP_KEY" ] || blocker "Cannot read the backup key $BACKUP_KEY."
	if [ -r "$BACKUP_KEY" ] && ! backup_passphrase > /dev/null; then
		blocker "The first line of $BACKUP_KEY is too short for a Mail-in-a-Box backup key (secret_key.txt)."
	fi
	state_set SOURCE_MODE backup
	state_set FROM_BACKUP "$FROM_BACKUP"
	state_set BACKUP_KEY "$BACKUP_KEY"
	STORAGE_ROOT=${OPT_STORAGE_ROOT:-$(state_get STORAGE_ROOT)}
	STORAGE_ROOT=${STORAGE_ROOT:-/home/user-data}
	STORAGE_USER=$(state_get STORAGE_USER)
	STORAGE_USER=${STORAGE_USER:-user-data}
	MTA_STS_MODE=enforce
	# It goes into /etc/mailinabox.conf, which setup sources (B154).
	storage_root_ok "$STORAGE_ROOT" \
		|| die "--storage-root must be an absolute path of letters, digits and . _ - / (without . or .. in it)."
	state_set STORAGE_ROOT "$STORAGE_ROOT"
	state_set STORAGE_USER "$STORAGE_USER"
	if [ -n "$CHECK_ONLY" ]; then
		check_target "$STORAGE_ROOT" "backup:$FROM_BACKUP"
	else
		claim_target "$STORAGE_ROOT" "backup:$FROM_BACKUP"
	fi
	if [[ $FROM_BACKUP != *://* ]]; then
		[ -d "$FROM_BACKUP" ] || blocker "$FROM_BACKUP is not a directory."
		local size avail
		size=$(du -s -B1 "$FROM_BACKUP" 2> /dev/null | cut -f1 || echo 0)
		avail=$(df -B1 --output=avail "$(nearest_dir "$STORAGE_ROOT")" | tail -n 1 | tr -d ' ')
		say "Backup size:       $(human "$size") (compressed; the restored data is bigger)"
		say "Free on this box:  $(human "$avail")"
	fi
}

after_restore_checks() {
	local cfg=$STORAGE_ROOT/owncloud/config.php nc
	if [ -f "$cfg" ]; then
		nc=$(sed -n "s/^[[:space:]]*'version'[[:space:]]*=>[[:space:]]*'\([0-9.]*\)'.*/\1/p" "$cfg" | head -n 1)
		state_set NC_VERSION "$nc"
		if [ -n "$nc" ] && [ "${nc%%.*}" -lt 26 ] 2> /dev/null; then
			die "The backup has Nextcloud $nc. This fork's upgrade chain starts at Nextcloud 26.
Restore it on Ubuntu 22.04 with upstream Mail-in-a-Box v78 first, or migrate from that box."
		fi
		phase_is_done setup || legacy_php_check "$nc"
	fi
	if [ -z "$OPT_HOSTNAME" ] && [ -z "$(state_get NEW_PRIMARY_HOSTNAME)" ] && [ -f "$STORAGE_ROOT/ssl/ssl_certificate.pem" ]; then
		OPT_HOSTNAME=$(openssl x509 -in "$STORAGE_ROOT/ssl/ssl_certificate.pem" -noout -subject -nameopt multiline 2> /dev/null \
			| sed -n 's/^ *commonName *= *//p' | head -n 1)
		if [ -n "$OPT_HOSTNAME" ]; then say "Hostname from the restored TLS certificate: $OPT_HOSTNAME"; fi
	fi
}

# ---------------------------------------------------------------------------
# Verification and the report.

compare_fingerprints() {
	local k o n status
	printf '  %-16s %-18s %-18s %s\n' "" "old box" "new box" ""
	for k in USERS ALIASES MAILBOXES MESSAGES SIEVE_SCRIPTS DKIM_KEY DNSSEC_KEYS TLS_KEY BACKUP_KEY LE_ACCOUNTS BAYES_SPAM BAYES_HAM NC_ACCOUNTS NC_CARDS NC_EVENTS; do
		o=${OLDFP[$k]:-}
		n=${NEWFP[$k]:-}
		if [ "$o" = "$n" ]; then
			status=OK
		elif [[ $k =~ ^(MESSAGES|BAYES_SPAM|BAYES_HAM)$ && $o =~ ^[0-9]+$ && $n =~ ^[0-9]+$ ]] && [ "$n" -ge "$o" ]; then
			status="OK (new mail since)"
		elif [[ $k =~ ^(MAILBOXES)$ && $o =~ ^[0-9]+$ && $n =~ ^[0-9]+$ ]] && [ "$n" -ge "$o" ]; then
			# Mail-in-a-Box keeps the mail directory of a deleted user, so
			# accounts added (or added and removed) since the switch-over
			# only ever raise this number.
			status="OK (new mailboxes since)"
		else
			status=DIFFERENT
			VERIFY_PROBLEMS+=("$k differs: old box ${o:--}, new box ${n:--}")
		fi
		printf '  %-16s %-18s %-18s %s\n' "$k" "${o:--}" "${n:--}" "$status"
	done
}

# The items (split at commas) of the smtpd_*_restrictions in BEFORE (output of
# "postconf -n") that are gone now, as "parameter: item". Setup rewrites these
# parameters and drops what an administrator added (e.g. a check_sender_access
# before greylisting). A DNS list that only got return codes (upstream v68:
# zen.spamhaus.org -> zen.spamhaus.org=127.0.0.[2..11]) is not gone. Keep in
# sync with tools/upgrade-in-place-to-2604.sh.
postfix_restrictions_gone() { # BEFORE
	local ref=$1 p old now item
	[ -s "$ref" ] || return 0
	for p in smtpd_client_restrictions smtpd_helo_restrictions smtpd_sender_restrictions smtpd_relay_restrictions \
		smtpd_recipient_restrictions smtpd_data_restrictions smtpd_end_of_data_restrictions; do
		old=$(sed -n "s/^${p}[[:space:]]*=[[:space:]]*//p" "$ref")
		[ -n "$old" ] || continue
		now=$(postconf -h "$p" 2> /dev/null | restriction_items | sed 's/=.*//')
		while IFS= read -r item; do
			grep -qxF -- "${item%%=*}" <<< "$now" || echo "$p: $item"
		done < <(restriction_items <<< "$old")
	done
}

restriction_items() {
	tr ',' '\n' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//; s/[[:space:]][[:space:]]*/ /g; /^$/d'
}

etc_report() {
	local out=$STATE_DIR/etc-report.txt old=$STATE_DIR/old-etc gone line
	[ -d "$old/etc" ] || return 0
	# From the old box: postconf -n, file names, crontab (B154: printable).
	gone=$(postfix_restrictions_gone "$STATE_DIR/old-postconf.txt" | printable)
	{
		echo "Customizations of the old box that are NOT migrated (they live in /etc,"
		echo "not in $STORAGE_ROOT). The old /etc (as of $(state_get ETC_SAVED_AT)) is in"
		echo "$STATE_DIR/old-etc.tar.gz and unpacked in $old."
		echo
		echo "== Postfix restrictions of the old box that are gone here (redo them in main.cf)"
		if [ -n "$gone" ]; then sed 's/^/  /' <<< "$gone"; fi
		echo
		echo "== Postfix settings of the old box (postconf -n) that differ here"
		if [ -s "$STATE_DIR/old-postconf.txt" ]; then
			diff <(sort "$STATE_DIR/old-postconf.txt") <(postconf -n 2> /dev/null | sort) | sed -n 's/^< /  /p' || true
		fi
		echo
		echo "== Files named in the old Postfix settings that are missing or different here"
		if [ -s "$STATE_DIR/old-postconf.txt" ]; then
			grep -oE '/etc/[A-Za-z0-9_./-]+' "$STATE_DIR/old-postconf.txt" | sort -u | while read -r f; do
				if [ ! -f "$old$f" ]; then continue; fi
				if [ ! -e "$f" ]; then
					echo "  missing here:  $f"
				elif ! cmp -s "$old$f" "$f"; then
					echo "  different:     $f"
				fi
			done
		fi
		echo
		echo "== Files of the old box that do not exist here"
		local d
		for d in postfix postgrey spamassassin dovecot nginx fail2ban opendkim opendmarc.conf nsd munin \
			cron.d cron.hourly cron.daily cron.weekly cron.monthly systemd/system ssh/sshd_config.d \
			logrotate.d sudoers.d apt/sources.list.d ufw/applications.d; do
			[ -e "$old/etc/$d" ] || continue
			(cd "$old" && find "etc/$d" -type f) | while read -r f; do
				[ -e "/$f" ] || echo "  /$f"
			done
		done
		echo
		echo "== Firewall rules of the old box (/etc/ufw/user.rules, compare with 'ufw status')"
		grep -E '^### tuple' "$old/etc/ufw/user.rules" 2> /dev/null | sed 's/^### tuple ### /  /' || true
		echo
		echo "== Crontab of root on the old box"
		grep -vE '^[[:space:]]*(#|$)' "$STATE_DIR/old-root-crontab.txt" 2> /dev/null | sed 's/^/  /' || true
		echo
		echo "== Local changes of the old box's Roundcube that the new one does not have (the old files are in $OLD_RC)"
		if [ -n "$RC_ITEMS" ]; then sed 's/^/  /' <<< "$RC_ITEMS"; fi
	} | printable > "$out"
	say "Customizations of the old /etc that were not migrated: $out"
	sed -n '1,80p' "$out"
	# Restrictions decide which mail is accepted: a lost one is a failed check
	# (redo it, or accept with --finish), not only a line in the report.
	if [ -n "$gone" ]; then
		while IFS= read -r line; do
			warn "Postfix restriction of the old box is gone: $line"
			VERIFY_PROBLEMS+=("Postfix restriction of the old box is gone: $line (see $out)")
		done <<< "$gone"
	fi
}

dns_next_steps() {
	local py=/usr/local/lib/mailinabox/env/bin/python zones=()
	if [ -f /etc/nsd/nsd.conf.d/zones.conf ]; then
		mapfile -t zones < <(sed -n 's/^[[:space:]]*name:[[:space:]]*//p' /etc/nsd/nsd.conf.d/zones.conf)
	fi
	if [ ${#zones[@]} -eq 0 ] || [ ! -x "$py" ]; then return 0; fi
	"$py" -I - "$NEW_PRIMARY_HOSTNAME" "${zones[@]}" <<'PY' || true
import sys
import dns.resolver
r = dns.resolver.Resolver(configure=False)
r.nameservers = ["9.9.9.9", "1.1.1.1"]
r.lifetime = 6
host = sys.argv[1].lower().rstrip(".")
for z in sys.argv[2:]:
	try:
		ns = sorted(str(x.target).lower().rstrip(".") for x in r.resolve(z, "NS"))
	except Exception as e:
		print("     %-30s NS unknown (%s)" % (z, type(e).__name__))
		continue
	own = any(n == "ns1." + host or n == "ns2." + host for n in ns)
	print("     %-30s %s  (NS: %s)" % (z, "served by this box" if own else "external DNS", " ".join(ns)))
PY
}

# The custom secondary nameservers (System > Custom DNS, "_secondary_nameserver").
secondary_nameservers() {
	local f=$STORAGE_ROOT/dns/custom.yaml py=/usr/local/lib/mailinabox/env/bin/python
	[ -f "$f" ] || return 0
	if [ -x "$py" ]; then
		"$py" -I - "$f" <<'PY' 2> /dev/null && return 0
import sys, yaml
with open(sys.argv[1], encoding="utf-8") as f:
	c = yaml.safe_load(f) or {}
v = c.get("_secondary_nameserver")
if isinstance(v, dict):
	v = v.get("A")
if isinstance(v, list):
	v = " ".join(str(x) for x in v)
if v:
	print(v)
PY
	fi
	sed -n 's/^_secondary_nameserver:[[:space:]]*//p' "$f" | tr -d "'\""
}

next_steps() {
	section "Next steps"
	local old_ip=${OLD[CONF_PUBLIC_IP]:-} old_ip6=${OLD[CONF_PUBLIC_IPV6]:-} host=$NEW_PRIMARY_HOSTNAME sec
	say "1. Test this box BEFORE you change DNS. On your own computer, add the line"
	say "     $NEW_PUBLIC_IP $host"
	say "   to /etc/hosts (Windows: C:\\Windows\\System32\\drivers\\etc\\hosts), open"
	say "   https://$host/admin and https://$host/mail, log in, send a test mail through"
	say "   this box (SMTP submission) and receive one, check Nextcloud (files, contacts,"
	say "   calendars). Remove the line again afterwards. Webmail users must log in again"
	say "   (setup gives Roundcube a new key); spam filter (Bayes) and greylisting data were"
	say "   taken over as they are."
	say
	say "2. DNS. Zones and who serves them:"
	dns_next_steps
	if [ -n "$old_ip" ] && [ "$old_ip" = "$NEW_PUBLIC_IP" ] && [ "$old_ip6" = "$NEW_PUBLIC_IPV6" ]; then
		say "   * The IP addresses did not change. Nothing to change in DNS."
	else
		say "   * Zones served by this box (NS ns1/ns2.$host): change the glue records"
		say "     ns1.$host and ns2.$host at the registrar to $NEW_PUBLIC_IP ${NEW_PUBLIC_IPV6:-}."
		say "     The DS records stay the same, the DNSSEC keys were taken over."
		say "     Resolvers keep the NS/glue records for the TTL the TLD sets (e.g. 2 days for .com,"
		say "     1 day for .de) and the records of these zones for up to 1 day (Mail-in-a-Box uses"
		say "     TTL 86400). Until then the old box's nsd keeps answering, with the OLD IPs: expect"
		say "     1 to 3 days in which some senders and clients still try the stopped old box."
		say "     Senders queue the mail and retry (usually for 4-5 days; some send a delay warning"
		say "     after a few hours). To shorten this, let the old nsd hand out the new IPs:"
		say "       $SELF --push-zones-to-old"
		say "   * Zones with external DNS: change the A/AAAA records of $host (and the ones"
		say "     listed in the admin panel under System > External DNS) to the new IPs. That"
		say "     takes effect within their TTL."
		sec=$({ secondary_nameservers || true; } | printable)
		if [ -n "$sec" ]; then
			say "   * Custom secondary nameservers are set: $sec"
			say "     Change the primary (master) IP at that DNS provider to $NEW_PUBLIC_IP ${NEW_PUBLIC_IPV6:-}."
			say "     Until then it keeps fetching the zones from the old IP (and serves the old ones"
			say "     for up to 14 days, the SOA expire time, if the old box is switched off)."
		fi
		say "   * Set the reverse DNS (PTR) of $NEW_PUBLIC_IP ${NEW_PUBLIC_IPV6:+and $NEW_PUBLIC_IPV6 }to $host"
		say "     with the hosting provider, if not done yet."
		say "   * MX records point to $host and need no change while the hostname stays the"
		say "     same. SPF records with explicit ip4:/ip6: entries must be changed."
	fi
	say
	say "3. Afterwards:"
	say "   * Check /var/log/mail.log here once DNS points to this box."
	if [ "$(state_get SOURCE_MODE)" = ssh ]; then
		if [ -n "$(state_get OLD_QUEUE_SAVED)" ]; then
			say "   * The old Postfix queue (not migrated) is listed in $STATE_DIR/old-postqueue.txt."
		fi
		if [ "$(state_get BACKUPS_PAUSED)" = 1 ]; then
			say "   * Backups are PAUSED here until the checks pass (or '$SELF --finish')."
		else
			say "   * Backups: target '${OLD[BACKUP_TARGET]:-local}' and secret_key.txt were taken over;"
			say "     check System > Backup Status after the next night. Only one box may ever back up"
			say "     to a backup target: never start the old box's services again (a reboot does)."
		fi
		say "   * The old box stays stopped; its units are masked until it reboots. Do not reboot it."
		say "     '$SELF --check-old' shows whether anything runs there again. Switch it off"
		say "     when DNS has switched over (glue TTL plus a day). Until then '$SELF --rollback'"
		say "     starts its services again."
		say "   * Review $STATE_DIR/etc-report.txt for customizations to redo by hand."
		say "   * $STATE_DIR holds a copy of the old /etc (with password hashes and keys);"
		say "     delete it when you no longer need it."
		if [ -n "$(state_get OVERWRITTEN_DIRS)" ]; then
			say "   * Files kept from earlier attempts: $STORAGE_ROOT/$OVERWRITTEN (delete when no longer needed)."
		fi
	else
		say "   * Backups: secret_key.txt was put back, but a backup does not contain the backup"
		say "     settings (backup/custom.yaml). Set the target again under System > Backup Status."
	fi
}

# The services of Mail-in-a-Box: running, and enabled so that they start
# after a reboot. A disabled one is enabled: the in-place upgrade of rc3 left
# Dovecot disabled (B67). Keep in sync with tools/upgrade-in-place-to-2604.sh.
verify_services() {
	local s st en
	for s in postfix dovecot opendkim spampd postgrey nsd nginx "php$PHP_VER-fpm" mailinabox fail2ban cron; do
		st=$(systemctl is-active "$s" 2> /dev/null || true)
		en=$(systemctl is-enabled "$s" 2> /dev/null || true)
		if [ "$en" = disabled ] && systemctl enable --quiet "$s" 2> /dev/null; then
			warn "$s was disabled, so it would not have started after a reboot. Enabled it."
			en=enabled
		fi
		printf '  %-16s %-10s %s\n' "$s" "$st" "${en:-unknown}"
		if [ "$st" != active ]; then VERIFY_PROBLEMS+=("service $s is $st"); fi
		case "$en" in
			enabled | static | indirect | generated | alias) ;;
			*) VERIFY_PROBLEMS+=("service $s is not enabled (${en:-unknown}), it would not start after a reboot") ;;
		esac
	done
}

phase_verify() {
	section "Checking the new box"
	VERIFY_PROBLEMS=()
	local out
	out=$(local_bash "$FINGERPRINT_SCRIPT" "SR=$STORAGE_ROOT") || true
	NEWFP=()
	load_kv NEWFP <<< "$out"
	if [ -f "$STATE_DIR/old-fingerprint.txt" ]; then
		OLDFP=()
		load_kv OLDFP < "$STATE_DIR/old-fingerprint.txt"
		check_old_values OLDFP
		compare_fingerprints
	else
		local k
		for k in "${!NEWFP[@]}"; do printf '  %-16s %s\n' "$k" "${NEWFP[$k]}"; done | sort
	fi

	say
	verify_services

	say
	if [ -f /usr/local/lib/owncloud/occ ]; then
		say "Nextcloud:"
		# -e: exit code 1 in maintenance mode, 2 if 'occ upgrade' is needed (and
		# without -v occ status would then print nothing).
		local nc_rc=0 nc_out
		nc_out=$(sudo -u www-data "php$PHP_VER" /usr/local/lib/owncloud/occ status -e -v 2> /dev/null) || nc_rc=$?
		if [ -n "$nc_out" ]; then sed 's/^/  /' <<< "$nc_out"; fi
		# Exit code 1 is also any other occ failure: check the output.
		if [ "$nc_rc" = 1 ] && ! grep -q 'maintenance: true' <<< "$nc_out"; then nc_rc=failed; fi
		case "$nc_rc" in
			0) ;;
			1) VERIFY_PROBLEMS+=("Nextcloud is in maintenance mode (find out why, then 'occ maintenance:mode --off')") ;;
			2) VERIFY_PROBLEMS+=("Nextcloud needs 'occ upgrade'") ;;
			failed) VERIFY_PROBLEMS+=("'occ status' failed (exit code 1)") ;;
			*) VERIFY_PROBLEMS+=("'occ status' failed (exit code $nc_rc)") ;;
		esac
	fi

	if [ -d "$STATE_DIR/old-etc/etc/nsd/zones" ]; then
		local f z n=0 same=0
		for f in "$STATE_DIR"/old-etc/etc/nsd/zones/*.ds; do
			[ -f "$f" ] || continue
			# Only zones the old nsd actually served: a stale .ds file stays
			# behind when e.g. the box's hostname moved into its parent zone.
			z=$(basename "$f" .txt.ds)
			# The name is compared literally (a dot in a regular expression matches any character).
			if [ -f "$STATE_DIR/old-etc/etc/nsd/nsd.conf.d/zones.conf" ] \
				&& ! sed -n 's/^[[:space:]]*name:[[:space:]]*//p' "$STATE_DIR/old-etc/etc/nsd/nsd.conf.d/zones.conf" \
				| tr -d '"' | sed 's/[[:space:]]*$//' | grep -xF -- "$z" > /dev/null; then
				continue
			fi
			n=$((n + 1))
			# Compare as sets: the order of the records in the file is not stable.
			if [ -f "/etc/nsd/zones/$(basename "$f")" ] \
				&& [ "$(sort "$f")" = "$(sort "/etc/nsd/zones/$(basename "$f")")" ]; then
				same=$((same + 1))
			fi
		done
		if [ "$n" -gt 0 ]; then say "DNSSEC DS records unchanged: $same of $n zones."; fi
		if [ "$same" != "$n" ]; then VERIFY_PROBLEMS+=("DS records changed for $((n - same)) of $n zones (would break DNSSEC)"); fi
	fi

	if [ "$(state_get SOURCE_MODE)" = ssh ]; then
		say
		verify_roundcube
	fi
	say
	say "Running the status checks (DNS checks fail until DNS points to this box)..."
	(cd "$MIAB_DIR" && management/status_checks.py) > "$STATE_DIR/status-checks.txt" 2>&1 || true
	say "  $(grep -c '^✓' "$STATE_DIR/status-checks.txt" || true) ok, $(grep -c '^?' "$STATE_DIR/status-checks.txt" || true) warnings, $(grep -c '^✖' "$STATE_DIR/status-checks.txt" || true) errors - full report: $STATE_DIR/status-checks.txt"
	grep '^✖' "$STATE_DIR/status-checks.txt" | head -n 25 | sed 's/^/  /' || true

	if [ "$(state_get SOURCE_MODE)" = ssh ]; then
		say
		etc_report
		old_status
		local changed
		changed=$(old_changed_units)
		if [ -n "$changed" ]; then
			# Kept in the state, so that a second check does not forget it.
			state_set OLD_CHANGED_AFTER_FINAL "$(state_get OLD_CHANGED_AFTER_FINAL) $changed"
			stop_old_units "$(state_get OLD_SERVICES)"
		fi
		changed=$(state_get OLD_CHANGED_AFTER_FINAL)
		if [ -n "$changed" ]; then
			VERIFY_PROBLEMS+=("Started again on the old box after the final copy:$changed. Changes made there since are not here; '$SELF --redo-from sync-final' copies again")
		fi
	fi

	state_set VERIFY_RAN 1
	if [ ${#VERIFY_PROBLEMS[@]} -eq 0 ]; then
		finish_migration
	fi
}

finish_migration() {
	rm -f "$STORAGE_ROOT/$MARKER"
	if [ "$(state_get BACKUPS_PAUSED)" = 1 ]; then resume_backups; fi
	phase_mark_done verify
	state_set FINISHED_AT "$(date -u +%FT%TZ)"
}

# The last block of a run: the result of the checks.
print_result() {
	section "Result"
	if [ ${#VERIFY_PROBLEMS[@]} -eq 0 ]; then
		say "All checks passed. The migration is finished; follow the next steps above"
		say "(test the box first, then change DNS)."
		return 0
	fi
	local p
	say "These checks FAILED:"
	for p in "${VERIFY_PROBLEMS[@]}"; do say "  - $p"; done
	say
	say "Look at them before you change DNS. Backups stay paused here. The old box stays stopped."
	say "  check again:          $SELF"
	say "  accept the result:    $SELF --finish"
	say "  back to the old box:  $SELF --rollback"
	VERIFY_FAILED=1
	exit 2
}

# ---------------------------------------------------------------------------
# Commands.

phase_label() { echo "${1//_/-}"; }

do_status() {
	[ -f "$STATE_FILE" ] || {
		say "No migration state in $STATE_DIR."
		return 0
	}
	if [ -n "$VERBOSE" ]; then
		sed -e '/^SSH_KEY=/d' "$STATE_FILE" | sort
		return 0
	fi
	local -a list
	local p next='' v
	if [ "$(state_get SOURCE_MODE)" = backup ]; then
		list=("${PHASES_BACKUP[@]}")
		say "Source:          backup $(state_get FROM_BACKUP)"
	else
		list=("${PHASES_SSH[@]}")
		say "Source:          $(state_get FROM) (over SSH)"
	fi
	# The size and the number of files are known only of a copy over SSH.
	v=$(state_get SIZE_COPY)
	say "Data:            $(state_get STORAGE_ROOT)${v:+ ($(human "$v"), $(state_get FILES_TOTAL) files)}"
	say "New box:         $(state_get NEW_PRIMARY_HOSTNAME)  $(state_get NEW_PUBLIC_IP) $(state_get NEW_PUBLIC_IPV6)"
	v=$(state_get LAST_LIVE_SYNC)
	if [ -n "$v" ]; then
		say "Last live copy:  $v (took $(fmt_dur "$(state_get LAST_LIVE_SYNC_SECONDS)"), $(state_get LIVE_SYNC_COUNT) copies so far)"
	fi
	v=$(state_get REHEARSED_AT)
	if [ -n "$v" ]; then say "Rehearsal:       $v (setup took $(fmt_dur "$(state_get REHEARSAL_SETUP_SECONDS)"))"; fi
	say "Phases:"
	for p in "${list[@]}"; do
		if phase_is_done "$p"; then
			say "  done     $(phase_label "$p")"
		else
			say "  pending  $(phase_label "$p")"
			[ -n "$next" ] || next=$p
		fi
	done
	if old_box_is_down; then
		say "Old box:         services STOPPED since $(state_get STOPPED_AT) (downtime)"
	elif [ -n "$(state_get ROLLED_BACK_AT)" ] && ! phase_is_done stop_old; then
		say "Old box:         running again since the rollback at $(state_get ROLLED_BACK_AT)"
	fi
	if [ "$(state_get BACKUPS_PAUSED)" = 1 ]; then say "Backups here:    paused until the migration is finished"; fi
	if [ "$(state_get ZONES_PUSHED)" = 1 ]; then say "DNS zones:       pushed to the old box's nsd"; fi
	v=$(state_get OVERWRITTEN_DIRS)
	if [ -n "$v" ]; then say "Kept files:      $v"; fi
	if [ -n "$(state_get FINISHED_AT)" ] && phase_is_done verify; then
		say "Finished:        $(state_get FINISHED_AT)"
		return 0
	fi
	if [ "$(state_get VERIFY_RAN)" = 1 ] && [ "$next" = verify ]; then
		say "Next:            the final check failed; run '$SELF' to check again or '$SELF --finish'"
	else
		say "Next:            $(phase_label "${next:-sync_live}")  ('$SELF' continues)"
	fi
	if old_box_is_down; then say "Rollback:        $SELF --rollback"; fi
}

do_check_old() {
	[ "$(state_get SOURCE_MODE)" = ssh ] || die "Only for a migration with --from."
	ssh_from_state
	if [ -z "$(state_get OLD_SERVICES)" ]; then
		say "This tool has not stopped anything on the old box (or it was rolled back)."
		return 0
	fi
	old_status
	local changed
	changed=$(old_changed_units)
	say "Stopped on $OLD_HOST since $(state_get STOPPED_AT): $(state_get OLD_SERVICES)"
	if [ -z "$changed" ]; then
		say "Nothing of it was started again."
		return 0
	fi
	warn "Started again since then: $changed${OLD_ACTIVE_NOW:+ (running now: $OLD_ACTIVE_NOW)}."
	if ! phase_is_done sync_final; then
		say "The final copy has not run yet; it stops them again."
	else
		say "Mail or data changed there since the final copy is not on this box. Stop them on"
		say "the old box (systemctl stop ...) and find out what started them."
	fi
	IN_DIE=1 USER_STOPPED=1
	exit 1
}

do_rollback() {
	[ "$(state_get SOURCE_MODE)" = ssh ] || die "Rollback is only possible for a migration with --from."
	ssh_from_state
	STORAGE_ROOT=$(state_get STORAGE_ROOT)
	local list
	list=$(state_get OLD_SERVICES)
	[ -n "$list" ] || die "No services of the old box were stopped by this tool (or an earlier --rollback started them again)."
	local rev=() s
	for s in $list; do rev=("$s" "${rev[@]}"); done

	section "Rollback to the old box"
	say "This machine: stop and disable the Mail-in-a-Box services (until the next attempt),"
	say "              and pause the backups."
	say "Old box ($OLD_HOST): unmask and start again: ${rev[*]}"
	if [ "$(state_get ZONES_PUSHED)" = 1 ]; then say "              and put its own DNS zone files back ($OLD_NSD_SAVE)."; fi
	if [ "$(state_get NEW_RAN_LIVE)" = 1 ] || [ -n "$(state_get FINISHED_AT)" ]; then
		warn "This machine has run as the mail server since $(state_get SETUP_STARTED_AT).
If DNS already points here, change it back first (glue records / A records), and know that
mail received here since then is NOT on the old box and is not copied back. The next attempt
keeps whatever its copy replaces here in $STORAGE_ROOT/$OVERWRITTEN/."
		confirm always "Roll back to the old box anyway?"
	else
		confirm "Roll back to the old box?"
	fi

	# This machine first, so that the two boxes are never live at the same time.
	# Backups paused first, so that they stay paused here even if a later step fails.
	pause_backups
	if [ -f /etc/mailinabox.conf ]; then local_quiesce disable rollback; fi
	if [ "$(state_get ZONES_PUSHED)" = 1 ]; then
		# Restore and reload separately: once the restore removed $OLD_NSD_SAVE,
		# only the reload is left to do by hand.
		# shellcheck disable=SC2016 # expanded on the old box
		if remote_bash 'if [ -d "$SAVE" ]; then cp -a "$SAVE/." /etc/nsd/zones/ && rm -rf "$SAVE"; fi' \
			"SAVE=$OLD_NSD_SAVE"; then
			state_set ZONES_PUSHED ""
			remote "systemctl reload nsd || nsd-control reload" > /dev/null 2>&1 \
				|| warn "Put the old box's own zone files back, but could not reload nsd there ('systemctl reload nsd' there)."
		else
			warn "Could not put the old box's own zone files back. On the old box, run:
  cp -a $OLD_NSD_SAVE/. /etc/nsd/zones/ && rm -rf $OLD_NSD_SAVE   # if $OLD_NSD_SAVE still exists
  systemctl reload nsd || nsd-control reload"
		fi
	fi
	# The queue hint of the stop (handle_old_queue) may have pointed virtual_transport
	# to this machine and started Postfix outside systemd on the old box: undo both,
	# so that systemd starts Postfix with the old setting.
	local vt out ip ip6
	vt=$(sed -n 's/^virtual_transport = //p' "$STATE_DIR/old-postconf.txt" 2> /dev/null | head -n 1)
	# A sync_final run after the queue hint was applied snapshots the redirected
	# value: never "restore" a transport to this machine, use the Mail-in-a-Box default.
	ip=$(state_get NEW_PUBLIC_IP)
	ip6=$(state_get NEW_PUBLIC_IPV6)
	if { [ -n "$ip" ] && [[ $vt == *"[$ip]"* ]]; } || { [ -n "$ip6" ] && [[ $vt == *"[$ip6]"* ]]; }; then
		warn "The saved virtual_transport of the old box ($(printable <<< "$vt")) points to this machine; using lmtp:[127.0.0.1]:10025."
		vt="lmtp:[127.0.0.1]:10025"
	fi
	out=$(remote_bash "$OLD_POSTFIX_RESET_SCRIPT" "VT=$vt") || warn "Could not check Postfix on the old box."
	if grep -q '^VTFIXED ' <<< "$out"; then
		warn "virtual_transport on the old box was '$(sed -n 's/^VTFIXED //p' <<< "$out" | printable)', set back to '$(printable <<< "$vt")'."
	fi
	if grep -q '^PFSTOPPED' <<< "$out"; then
		warn "Postfix ran on the old box outside systemd (postfix start); stopped it, systemd starts it now."
	fi
	remote_bash "$OLD_START_SCRIPT" "UNITS=$list" "START=${rev[*]}" \
		|| die "Could not start the services on the old box. On the old box, run:
  postfix status && postfix stop  # if it was started by hand
  postconf virtual_transport      # set it back if it points to this machine${vt:+ (old value: $(printable <<< "$vt"))}
  systemctl unmask --runtime $list
  systemctl start ${rev[*]}"
	# Mail that waited for this machine is delivered on the old box now.
	if grep -q '^VTFIXED \|^PFSTOPPED' <<< "$out"; then remote "postqueue -f" > /dev/null 2>&1 || true; fi
	# The data here is now behind the old box: start over from the live copy next time.
	state_set PHASE_stop_old ""
	phases_reset_from sync_final
	state_set OLD_SERVICES ""
	state_set OLD_STAMPS ""
	state_set VERIFY_RAN ""
	state_set FINISHED_AT ""
	state_set ROLLED_BACK_AT "$(date -u +%FT%TZ)"
	say
	say "The old box runs again. This machine's Mail-in-a-Box services are stopped and disabled,"
	say "and its backups are paused. To make a new attempt, run the migration command again: it"
	say "copies the data again and continues. Once this machine has been live for a while, do"
	say "not roll back any more: the mail it received would be missing on the old box."
}

do_finish() {
	[ "$(state_get VERIFY_RAN)" = 1 ] || die "Run the migration up to the final check first."
	if phase_is_done verify; then
		say "The migration is already finished ($(state_get FINISHED_AT))."
		return 0
	fi
	STORAGE_ROOT=$(state_get STORAGE_ROOT)
	confirm "Accept the result of the last check and finish the migration (backups here resume)?"
	finish_migration
	say "The migration is marked as finished. Backups run here again from the next night on."
}

do_push_zones() {
	[ "$(state_get SOURCE_MODE)" = ssh ] || die "Only for a migration with --from."
	phase_is_done setup || die "Run this after the migration (setup has not run here yet)."
	ssh_from_state
	local here=() f old_names push=() skip=()
	for f in /etc/nsd/zones/*.signed; do
		if [ -f "$f" ]; then here+=("$(basename "$f")"); fi
	done
	[ ${#here[@]} -gt 0 ] || die "This machine has no signed DNS zones in /etc/nsd/zones."
	old_names=$(remote_bash "sed -n 's/^[[:space:]]*zonefile:[[:space:]]*//p' /etc/nsd/nsd.conf.d/zones.conf | tr -d '\"' | sed 's#.*/##'") \
		|| die "Could not read the zones of the old box."
	for f in "${here[@]}"; do
		if grep -qxF "$f" <<< "$old_names"; then push+=("$f"); else skip+=("$f"); fi
	done
	[ ${#push[@]} -gt 0 ] || die "The old box serves none of this machine's zones."

	section "Serving this box's DNS zones from the old box"
	say "Resolvers that still have the old glue records ask the old box's nsd. With this,"
	say "it answers with the new IPs. The old box's zone files are replaced:"
	say "  ${push[*]}"
	if [ ${#skip[@]} -gt 0 ]; then say "Not served by the old box, left out: ${skip[*]}"; fi
	say "This is the one change to files on the old box. Its own zone files are kept in"
	say "$OLD_NSD_SAVE there; --rollback puts them back. Its nsd keeps these zones until"
	say "it is switched off (the signatures are valid for about 30 days)."
	confirm "Copy the zones to the old box now?"
	# shellcheck disable=SC2016 # expanded on the old box
	remote_bash 'if [ ! -d "$SAVE" ]; then mkdir -p "$SAVE" && cp -a /etc/nsd/zones/. "$SAVE/"; fi' "SAVE=$OLD_NSD_SAVE" \
		|| die "Could not save the old box's zone files."
	# shellcheck disable=SC2029 # REMOTE_SUDO is meant to expand here
	tar -C /etc/nsd/zones -cf - "${push[@]}" \
		| old_side ssh "${SSH_ARGS[@]}" "$SSH_TARGET" "${REMOTE_SUDO}tar -C /etc/nsd/zones --no-same-owner -xf -" \
		|| die "Could not copy the zones to the old box."
	remote "systemctl reload nsd || nsd-control reload" || warn "Could not reload nsd on the old box ('systemctl reload nsd' there)."
	state_set ZONES_PUSHED 1
	say "Done. Check it with: dig +short @${OLD[CONF_PUBLIC_IP]:-$OLD_HOST} $(state_get NEW_PRIMARY_HOSTNAME) A"
}

check_summary() {
	section "Result of the check"
	local b all=()
	all=("${CHECK_BLOCKERS[@]}")
	if [ -z "$SKIP_NETWORK_CHECKS" ]; then
		for b in "${NET_BLOCKERS[@]}"; do all+=("$b (blocks the switch-over; --skip-network-checks)"); done
	fi
	session_check
	if [ -n "$SKIP_NETWORK_CHECKS" ] && [ ${#NET_BLOCKERS[@]} -gt 0 ]; then
		say "Ignored because of --skip-network-checks (the switch-over does not stop on them):"
		for b in "${NET_BLOCKERS[@]}"; do say "  - $b"; done
	fi
	if [ ${#all[@]} -eq 0 ]; then
		say "No blockers found. Nothing was changed on either machine."
		# A check started from a download leaves no copy of the tool here.
		if [ ! -e "$SELF" ]; then
			say "Start the migration with the command of this check, without --check."
			exit 0
		fi
		say "Start the migration with:"
		# The options of this check without --check (B113), quoted for the shell.
		local cmd
		cmd=$(printf ' %q' "$SELF" "${START_ARGS[@]+"${START_ARGS[@]}"}")
		say " $cmd"
		exit 0
	fi
	say "These must be fixed first:"
	for b in "${all[@]}"; do say "  - $b"; done
	say "Nothing was changed on either machine."
	exit 1
}

main() {
	FROM='' FROM_BACKUP='' BACKUP_KEY='' SSH_KEY='' SSH_PORT='' OPT_HOSTNAME='' OPT_PUBLIC_IP=''
	OPT_PUBLIC_IPV6='' OPT_PRIVATE_IP='' OPT_PRIVATE_IPV6='' OPT_STORAGE_ROOT='' KEEP_TIMEZONE=''
	SYNC_ONLY='' BWLIMIT='' COMPRESS='' WITH_OWNCLOUD_BACKUP='' SKIP_LOCAL_BACKUPS='' NO_EXTRAS=''
	ASSUME_YES='' REDO_FROM='' COMMAND=migrate REHEARSE='' SWITCH_OVER='' SKIP_NETWORK_CHECKS='' VERBOSE=''
	NO_TMUX=''
	local orig_args=("$@")

	while [ $# -gt 0 ]; do
		case "$1" in
			--from | --from-backup | --backup-key | --ssh-key | --ssh-port | --hostname | --public-ip | --public-ipv6 \
				| --private-ip | --private-ipv6 | --storage-root | --bwlimit | --redo-from)
				if [ $# -lt 2 ] || [ -z "$2" ]; then die "$1 needs a value. See --help."; fi
				case "$1" in
					--from) FROM=$2 ;;
					--from-backup) FROM_BACKUP=$2 ;;
					--backup-key) BACKUP_KEY=$2 ;;
					--ssh-key) SSH_KEY=$2 ;;
					--ssh-port) SSH_PORT=$2 ;;
					--hostname) OPT_HOSTNAME=$2 ;;
					--public-ip) OPT_PUBLIC_IP=$2 ;;
					--public-ipv6) OPT_PUBLIC_IPV6=$2 ;;
					--private-ip) OPT_PRIVATE_IP=$2 ;;
					--private-ipv6) OPT_PRIVATE_IPV6=$2 ;;
					--storage-root) OPT_STORAGE_ROOT=$2 ;;
					--bwlimit) BWLIMIT=$2 ;;
					--redo-from) REDO_FROM=$2 ;;
				esac
				shift 2
				;;
			--keep-timezone) KEEP_TIMEZONE=1; shift ;;
			--sync-only) SYNC_ONLY=1; shift ;;
			--rehearse) REHEARSE=1; shift ;;
			--switch-over) SWITCH_OVER=1; shift ;;
			--skip-network-checks) SKIP_NETWORK_CHECKS=1; shift ;;
			--compress) COMPRESS=1; shift ;;
			--with-owncloud-backup) WITH_OWNCLOUD_BACKUP=1; shift ;;
			--skip-local-backups) SKIP_LOCAL_BACKUPS=1; shift ;;
			--no-extras) NO_EXTRAS=1; shift ;;
			--yes | -y) ASSUME_YES=1; shift ;;
			--no-tmux) NO_TMUX=1; shift ;;
			--check | --dry-run) CHECK_ONLY=1; shift ;;
			--verbose) VERBOSE=1; shift ;;
			--rollback) COMMAND=rollback; shift ;;
			--status) COMMAND=status; shift ;;
			--check-old) COMMAND=check_old; shift ;;
			--finish) COMMAND=finish; shift ;;
			--push-zones-to-old) COMMAND=push_zones; shift ;;
			--ack-local) COMMAND=ack_local; shift ;;
			-h | --help) usage; exit 0 ;;
			*) die "Unknown option $1. See --help." ;;
		esac
	done
	# The command line without --check / --dry-run, for check_summary.
	START_ARGS=()
	local i=0 a
	while [ "$i" -lt ${#orig_args[@]} ]; do
		a=${orig_args[$i]}
		case "$a" in
			--check | --dry-run) ;;
			--from | --from-backup | --backup-key | --ssh-key | --ssh-port | --hostname | --public-ip | --public-ipv6 \
				| --private-ip | --private-ipv6 | --storage-root | --bwlimit | --redo-from)
				START_ARGS+=("$a" "${orig_args[$((i + 1))]}")
				i=$((i + 1))
				;;
			*) START_ARGS+=("$a") ;;
		esac
		i=$((i + 1))
	done
	if [ "$OPT_PUBLIC_IPV6" = none ]; then
		die "--public-ipv6 none is not supported: setup always uses the IPv6 address it detects
on this machine (also on later runs). To have no IPv6, remove it from the machine."
	fi

	[ "$(id -u)" = 0 ] || die "This must be run as root on the new machine. Did you leave out sudo?"
	# Absolute path of this script (for messages), before leaving the working directory.
	if [[ ${BASH_SOURCE[0]:-} == *.sh ]] && [ -f "${BASH_SOURCE[0]}" ]; then
		SELF_FILE=$(readlink -f "${BASH_SOURCE[0]}")
		SELF=$SELF_FILE
	fi
	cd /
	trap 'on_err "$LINENO" "$BASH_COMMAND"' ERR
	trap on_exit EXIT

	case "$COMMAND" in
		status)
			do_status
			return 0
			;;
		ack_local)
			[ "$(id -u)" = 0 ] || die "This must be run as root. Did you leave out sudo?"
			do_ack_local
			return 0
			;;
	esac

	if [ -n "$CHECK_ONLY" ]; then
		[ "$COMMAND" = migrate ] || die "--check only works for a migration (--from or --from-backup)."
		CHECK_TMP=$(mktemp -d)
		local d
		if d=$(checkout_dir); then check_checkout_owner "$d"; fi
	else
		if [ "$COMMAND" = migrate ]; then
			resolve_miab_dir "${orig_args[@]}"
		fi
		(umask 077 && mkdir -p "$STATE_DIR")
		chmod 700 "$STATE_DIR"
		private_state
		# From the real file (after the clone); --check-old changes nothing.
		if [ "$COMMAND" != check_old ]; then run_in_multiplexer "${orig_args[@]}"; fi
		(umask 077 && : >> "$LOG_FILE")
		exec > >(tee -a "$LOG_FILE") 2>&1
		LOG_READY=1
		echo
		echo "=== migrate-to-2604.sh $(date -u +%FT%TZ) ${orig_args[*]}"
	fi

	case "$COMMAND" in
		rollback) do_rollback; return 0 ;;
		check_old) do_check_old; return 0 ;;
		finish) do_finish; return 0 ;;
		push_zones) do_push_zones; return 0 ;;
	esac

	if [ -n "$FROM" ] && [ -n "$FROM_BACKUP" ]; then die "Use either --from or --from-backup."; fi
	if [ -z "$FROM" ] && [ -z "$FROM_BACKUP" ]; then
		# Continue a migration with the recorded source.
		case "$(state_get SOURCE_MODE)" in
			ssh) FROM=$(state_get FROM) ;;
			backup) FROM_BACKUP=$(state_get FROM_BACKUP) ;;
			*) usage; exit 1 ;;
		esac
	fi
	if [ -n "$FROM" ]; then
		SSH_KEY=${SSH_KEY:-$(state_get SSH_KEY)}
		SSH_PORT=${SSH_PORT:-$(state_get SSH_PORT)}
	fi
	if [ -n "$BWLIMIT" ] && ! [[ $BWLIMIT =~ ^[0-9]+$ ]]; then die "--bwlimit takes KiB/s as a number."; fi
	if [ -n "$REHEARSE" ] && [ -n "$SYNC_ONLY" ]; then die "Use either --rehearse or --sync-only."; fi

	preflight_local

	if [ -n "$REDO_FROM" ] && [ -z "$CHECK_ONLY" ]; then
		case "$REDO_FROM" in
			sync-final)
				phase_is_done stop_old || die "--redo-from sync-final needs a stopped old box."
				if [ "$(state_get NEW_RAN_LIVE)" = 1 ] || phase_is_done verify; then
					warn "This machine has run as the mail server. Copying from the old box again REPLACES
the mail and all other changes made here since with the old box's data (what is replaced
is kept in $(state_get STORAGE_ROOT)/$OVERWRITTEN/)."
					confirm always "Really copy everything from the old box again?"
				fi
				phases_reset_from sync_final
				;;
			setup | extras | verify) phases_reset_from "$REDO_FROM" ;;
			*) die "--redo-from takes sync-final, setup, extras or verify." ;;
		esac
	fi

	if phase_is_done verify && [ -z "$REDO_FROM" ]; then
		say "This migration is finished ($(state_get FINISHED_AT)). Use --redo-from verify to check again,"
		say "--status to see the state."
		return 0
	fi

	if [ -n "$FROM" ]; then
		migrate_ssh
	else
		migrate_backup
	fi
}

migrate_ssh() {
	if [ -n "$ASSUME_YES" ] && [ -z "$SYNC_ONLY$REHEARSE$SWITCH_OVER$CHECK_ONLY" ] && ! phase_is_done stop_old; then
		die "--yes does not start the downtime on its own. Use '--sync-only --yes' for unattended
copying and run the switch-over attended, or add --switch-over to stop the old box
unattended right after the copy."
	fi
	ssh_init
	preflight_old
	STORAGE_ROOT=${OLD[CONF_STORAGE_ROOT]:-}
	STORAGE_USER=${OLD[CONF_STORAGE_USER]:-user-data}
	MTA_STS_MODE=${OLD[CONF_MTA_STS_MODE]:-enforce}
	[[ $STORAGE_ROOT == /* && $STORAGE_ROOT != *" "* && $STORAGE_ROOT != / ]] \
		|| die "Unexpected STORAGE_ROOT '$STORAGE_ROOT' on the old box."
	if [ -n "$OPT_STORAGE_ROOT" ] && [ "$OPT_STORAGE_ROOT" != "$STORAGE_ROOT" ]; then
		die "--storage-root cannot change the path with --from (Nextcloud keeps it in config.php)."
	fi
	state_set STORAGE_ROOT "$STORAGE_ROOT"
	state_set STORAGE_USER "$STORAGE_USER"
	state_set NC_VERSION "${OLD[NC_VERSION]:-}"
	if [ -n "$CHECK_ONLY" ]; then check_rsync_old; fi

	section "Checking this machine"
	local key
	key=$(old_owner_key)
	check_target "$STORAGE_ROOT" "$key"
	if [ -n "$CHECK_ONLY" ]; then check_big_ids "$(nearest_dir "$STORAGE_ROOT")"; fi
	check_space "$STORAGE_ROOT"
	choose_new_settings
	network_checks

	if [ -n "$CHECK_ONLY" ]; then
		show_plan_ssh
		check_summary
	fi

	if ! phase_is_done stop_old; then
		[ -z "$REHEARSE" ] || phase_is_done sync_live || say "The rehearsal first makes the live copy."
		show_plan_ssh
		if [ "$(state_get NEW_RAN_LIVE)" = 1 ]; then
			warn "This machine has already run as the mail server (setup ran here before a rollback).
Copying from the old box again REPLACES $STORAGE_ROOT here, including mail that reached this
machine. What the copy replaces or deletes is kept in $STORAGE_ROOT/$OVERWRITTEN/."
			confirm always "Copy the old box's data over this machine's data again?"
		elif ! phase_is_done sync_live; then
			confirm "Start copying? The old box keeps running."
		fi
		claim_target "$STORAGE_ROOT" "$key"
		save_reference
		session_check
		phase_sync_live
		if [ -n "$REHEARSE" ]; then
			do_rehearsal
			return 0
		fi
		if [ -n "$SYNC_ONLY" ]; then
			say
			say "Live copy done ($(state_get LAST_LIVE_SYNC), took $(fmt_dur "$(state_get LAST_LIVE_SYNC_SECONDS)"))."
			say "Run the command again with --sync-only to refresh it, with --rehearse to try setup,"
			say "or without them to switch over."
			return 0
		fi
		phase_stop_old
	else
		[ -z "$SYNC_ONLY$REHEARSE" ] || die "The old box is already stopped; --sync-only and --rehearse make no sense now. Run without them to continue."
		claim_target "$STORAGE_ROOT" "$key"
	fi
	phase_is_done sync_final || phase_sync_final
	phase_is_done prepare || phase_prepare
	phase_is_done setup || phase_setup
	phase_is_done ownership || phase_ownership
	phase_is_done extras || phase_extras
	phase_verify
	next_steps
	print_result
}

migrate_backup() {
	preflight_backup
	if [ -n "$CHECK_ONLY" ]; then
		section "Plan"
		say "Restore $FROM_BACKUP into $STORAGE_ROOT, then run setup (hostname from --hostname"
		say "or the restored TLS certificate)."
		check_summary
	fi
	if ! phase_is_done restore; then
		confirm "Restore the backup into $STORAGE_ROOT?"
		phase_restore
	fi
	after_restore_checks
	choose_new_settings
	if ! phase_is_done prepare; then
		section "Plan"
		say "Hostname:  $NEW_PRIMARY_HOSTNAME"
		say "IPs:       $NEW_PUBLIC_IP ${NEW_PUBLIC_IPV6:-}"
		say "Data:      $STORAGE_ROOT (user $STORAGE_USER)"
		network_checks
		confirm "Run setup for $NEW_PRIMARY_HOSTNAME on the restored data?"
		phase_prepare
	fi
	phase_is_done setup || phase_setup
	phase_is_done ownership || phase_ownership
	phase_verify
	next_steps
	print_result
}

main "$@"
