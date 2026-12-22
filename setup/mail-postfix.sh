#!/bin/bash
#
# Postfix (SMTP)
# --------------
#
# Postfix handles the transmission of email between servers
# using the SMTP protocol. It is a Mail Transfer Agent (MTA).
#
# Postfix listens on port 25 (SMTP) for incoming mail from
# other servers on the Internet. It is responsible for very
# basic email filtering such as by IP address and greylisting,
# it checks that the destination address is valid, rewrites
# destinations according to aliases, and passses email on to
# another service for local mail delivery.
#
# The first hop in local mail delivery is to spampd via
# LMTP. spampd then passes mail over to Dovecot for
# storage in the user's mailbox.
#
# Postfix also listens on ports 465/587 (SMTPS, SMTP+STARTLS) for
# connections from users who can authenticate and then sends
# their email out to the outside world. Postfix queries Dovecot
# to authenticate users.
#
# Address validation, alias rewriting, and user authentication
# is configured in a separate setup script mail-users.sh
# because of the overlap of this part with the Dovecot
# configuration.

source setup/functions.sh # load our functions
source /etc/mailinabox.conf # load global vars

# ### Install packages.

# Install postfix's packages.
#
# * `postfix`: The SMTP server.
# * `postfix-pcre`: Enables header filtering.
# * `postgrey`: A mail policy service that soft-rejects mail the first time
#   it is received. Spammers don't usually try again. Legitimate mail
#   always will.
# * `ca-certificates`: A trust store used to squelch postfix warnings about
#   untrusted opportunistically-encrypted connections.
echo "Installing Postfix (SMTP server)..."
apt_install postfix postfix-sqlite postfix-pcre postgrey ca-certificates python3-milter

# The listen settings as they were before this run: Postfix needs a restart
# (not a reload) only when they change, see the end of this file.
postfix_listen_before=$(postconf -h inet_interfaces inet_protocols 2> /dev/null || true)

# ### Basic Settings

# Set some basic settings...
#
# * Have postfix listen on all network interfaces.
# * Make outgoing connections on a particular interface (if multihomed) so that SPF passes on the receiving side.
# * Set our name (the Debian default seems to be "localhost" but make it our hostname).
# * Set the name of the local machine to localhost, which means xxx@localhost is delivered locally, although we don't use it.
# * Set the SMTP banner (which must have the hostname first, then anything).
tools/editconf.py /etc/postfix/main.cf \
	inet_interfaces=all \
	smtp_bind_address="$PRIVATE_IP" \
	smtp_bind_address6="$PRIVATE_IPV6" \
	myhostname="$PRIMARY_HOSTNAME"\
	smtpd_banner="\$myhostname ESMTP Hi, I'm a Mail-in-a-Box (Ubuntu 26.04 fork/Postfix; see https://github.com/LM1337/Mail-in-a-box-26)" \
	mydestination=localhost

# When a new process of a service exits before it served its first client,
# Postfix's master starts no new one for service_throttle_time (default
# 60 s). A submission process does so when it cannot reach Dovecot's auth
# socket, which happens for a moment at each restart of Dovecot (setup, a
# package update, a reboot): the mail programs of the users then got no
# answer on ports 465 and 587 for a minute (B224). 10 s still keeps a
# service that is really broken from being started again and again.
tools/editconf.py /etc/postfix/main.cf \
	service_throttle_time=10s

# Tweak some queue settings:
# * Inform users when their e-mail delivery is delayed more than 3 hours (default is not to warn).
# * Stop trying to send an undeliverable e-mail after 2 days (instead of 5), and for bounce messages just try for 1 day.
tools/editconf.py /etc/postfix/main.cf \
	delay_warning_time=3h \
	maximal_queue_lifetime=2d \
	bounce_queue_lifetime=1d

# Guard against SMTP smuggling
# This "long-term" fix is recommended at https://www.postfix.org/smtp-smuggling.html.
# This beecame supported in a backported fix in package version 3.6.4-1ubuntu1.3. It is
# unnecessary in Postfix 3.9+ where this is the default. The "short-term" workarounds
# that we previously had are reverted to postfix defaults (though smtpd_discard_ehlo_keywords
# was never included in a released version of Mail-in-a-Box).
tools/editconf.py /etc/postfix/main.cf -e \
       smtpd_data_restrictions= \
       smtpd_discard_ehlo_keywords=
tools/editconf.py /etc/postfix/main.cf \
       smtpd_forbid_bare_newline=normalize

# ### Outgoing Mail

# The sending limit of the box (fork, B221): the milter conf/send-limit/sendlimit-milter.py
# (package python3-milter, universe) lets at most a number of mails within a
# number of seconds go out (default 30 in 1 s, each recipient counts as one),
# of all mail sent through the submission ports 465/587 (mail programs,
# Roundcube), through sendmail (Z-Push, Nextcloud, Sieve redirects, cron) and
# by SMTP from the box itself (127.0.0.0/8, ::1 on port 25). Mail that other
# servers send to the box is not counted. A mail that does not fit is
# accepted and put on hold; conf/send-limit/sendlimit-release.py (service
# miab-sendlimit-release, root) releases the held mails at the limit, the
# senders in turn. Without the release service the milter holds nothing: a
# mail waits at most 60 s and is then deferred (4.7.1). The limit is set in
# System > Intrusion Detection and Prevention (management/send_limit.py
# writes the settings file, which both read again when it changes); the cron
# job of setup/management.sh mails the minutes in which mail waited or was
# held to the administrator. The milter runs as a dynamic user, its state in
# /var/lib/miab-sendlimit; when it does not answer, Postfix refuses the mail
# with a temporary error instead of passing it on without a limit
# (default_action tempfail for this milter only, dkim.sh). Both are started
# before the milter
# is added to Postfix, and restarted only when their program, unit or
# package changed.
install -d -m 0755 -o root -g root /usr/local/lib/mailinabox/miab-sendlimit
for f in sendlimit_common.py sendlimit-milter.py sendlimit-release.py; do
	# Only when it changed: needrestart takes a service for outdated whose Python
	# files are newer than its process, and restarts it with the next package (B244).
	if ! cmp -s conf/send-limit/$f /usr/local/lib/mailinabox/miab-sendlimit/$f; then
		install -m 0755 -o root -g root conf/send-limit/$f /usr/local/lib/mailinabox/miab-sendlimit/$f
	fi
done
install_unit miab-sendlimit.service
install_unit miab-sendlimit-release.service
restart_on_change miab-sendlimit "python3-milter libmilter1.0.1" /usr/local/lib/mailinabox/miab-sendlimit/sendlimit-milter.py \
	/usr/local/lib/mailinabox/miab-sendlimit/sendlimit_common.py /lib/systemd/system/miab-sendlimit.service
restart_on_change miab-sendlimit-release "" /usr/local/lib/mailinabox/miab-sendlimit/sendlimit-release.py \
	/usr/local/lib/mailinabox/miab-sendlimit/sendlimit_common.py /lib/systemd/system/miab-sendlimit-release.service

# Enable the 'submission' ports 465 and 587 and tweak their settings.
#
# * Enable authentication. It's disabled globally so that it is disabled on port 25,
#   so we need to explicitly enable it here.
# * Do not add the OpenDMAC Authentication-Results header. That should only be added
#   on incoming mail. Omit the OpenDMARC milter by re-setting smtpd_milters to the
#   OpenDKIM milter and the sending limit (above) only ($sendlimit_submission_milters,
#   the sending limit with default_action tempfail, so that it fails closed), and
#   smtpd_milter_maps (port 25's milters for mail from the box itself) to none.
#   See dkim.sh.
# * Even though we dont allow auth over non-TLS connections (smtpd_tls_auth_only below, and without auth the client cant
#   send outbound mail), don't allow non-TLS mail submission on this port anyway to prevent accidental misconfiguration.
#   On port 587 smtpd_tls_security_level=encrypt does that, and it also triggers the use of the 'mandatory' settings below.
#   On port 465 smtpd_tls_wrappermode=yes does both: Postfix's smtpd enforces TLS in wrapper mode, so the 'mandatory'
#   settings apply there too, whatever smtpd_tls_security_level says.
# * Give it a different name in syslog to distinguish it from the port 25 smtpd server.
# * Add a new cleanup service specific to the submission service ('authclean')
#   that filters out privacy-sensitive headers on mail being sent out by
#   authenticated users.  By default Postfix also applies this to attached
#   emails but we turn this off by setting nested_header_checks empty.
# * Sign the key exchange with SHA-256 or better only, and no DHE in TLS 1.3 (tls_config_file, see conf/postfix-tls-server.cnf).
tools/write_conf.py /etc/postfix/tls-server.cnf < conf/postfix-tls-server.cnf

# Port 25's part of it, and its cipher list without DHE (see "Enable TLS on incoming connections" below),
# in master.cf (editconf.py cannot tell "smtp inet" from "smtp unix"). Only what differs, and before the
# services below are written: postconf moves the service behind the comments that follow it, also between
# a service of editconf.py and the commented line that it goes after, which the next run would then undo.
for setting in \
	"smtp/inet/smtpd_tls_exclude_ciphers=aNULL,RC4,kDHE" \
	"smtp/inet/tls_config_file=/etc/postfix/tls-server.cnf" \
	"smtp/inet/tls_config_name=postfix_server"; do
	if [ "$(postconf -Ph "${setting%%=*}" 2> /dev/null)" != "${setting#*=}" ]; then
		postconf -P "$setting"
	fi
done

# Without the sending limit when it is turned off (see dkim.sh).
if grep -qx 'enabled 0' /usr/local/lib/mailinabox/miab-sendlimit/settings 2> /dev/null; then
	tools/editconf.py /etc/postfix/main.cf "sendlimit_submission_milters=inet:127.0.0.1:8891"
else
	tools/editconf.py /etc/postfix/main.cf \
		"sendlimit_submission_milters=inet:127.0.0.1:8891 { inet:127.0.0.1:8895, default_action=tempfail }"
fi
tools/editconf.py /etc/postfix/master.cf -s -w \
	"smtps=inet n       -       -       -       -       smtpd
	  -o smtpd_tls_wrappermode=yes
	  -o tls_config_file=/etc/postfix/tls-server.cnf
	  -o tls_config_name=postfix_server
	  -o smtpd_sasl_auth_enable=yes
	  -o syslog_name=postfix/submission
	  -o smtpd_milters=\$sendlimit_submission_milters
	  -o smtpd_milter_maps=
	  -o cleanup_service_name=authclean" \
	"submission=inet n       -       -       -       -       smtpd
	  -o smtpd_sasl_auth_enable=yes
	  -o syslog_name=postfix/submission
	  -o smtpd_milters=\$sendlimit_submission_milters
	  -o smtpd_milter_maps=
	  -o smtpd_tls_security_level=encrypt
	  -o tls_config_file=/etc/postfix/tls-server.cnf
	  -o tls_config_name=postfix_server
	  -o cleanup_service_name=authclean" \
	"authclean=unix  n       -       -       -       0       cleanup
	  -o header_checks=pcre:/etc/postfix/outgoing_mail_header_filters
	  -o nested_header_checks="

# The listener of the box's own reports (fork, B221): management/email_administrator.py
# and admin_mail.py send the status checks, backup and TLS reports, the
# usage report and the mails of the guard and of the sending limit to
# 127.0.0.1:10587, which does not pass the milter of the sending limit: that
# milter fails closed (dkim.sh), and the mail that says it is down must still
# reach the administrator. It takes mail only to administrator@ and the report
# recipient (the table written by management/send_limit.py --apply; a first
# one with administrator@ here), only from the box itself, and at most 20
# mails and 20 recipients a minute (no exception for mynetworks), so that a
# process on the box cannot use it to send mail elsewhere or many mails.
# OpenDKIM signs it as before.
if [ ! -f /etc/postfix/sendlimit-admin-recipients ]; then
	printf '# Mail-in-a-Box --- written again by management/send_limit.py --apply.\nadministrator@%s\tOK\n' "$PRIMARY_HOSTNAME" \
		| tools/write_conf.py /etc/postfix/sendlimit-admin-recipients
fi
tools/editconf.py /etc/postfix/master.cf -s -w \
	"127.0.0.1:10587=inet n       -       -       -       -       smtpd
	  -o syslog_name=postfix/adminmail
	  -o smtpd_milters=inet:127.0.0.1:8891
	  -o smtpd_milter_maps=
	  -o smtpd_client_restrictions=permit_mynetworks,reject
	  -o smtpd_helo_restrictions=
	  -o smtpd_sender_restrictions=
	  -o smtpd_relay_restrictions=check_recipient_access,texthash:/etc/postfix/sendlimit-admin-recipients,reject
	  -o smtpd_recipient_restrictions=check_recipient_access,texthash:/etc/postfix/sendlimit-admin-recipients,reject
	  -o smtpd_client_message_rate_limit=20
	  -o smtpd_client_recipient_rate_limit=20
	  -o smtpd_client_event_limit_exceptions=
	  -o smtpd_tls_security_level=none"

# Install the `outgoing_mail_header_filters` file required by the new 'authclean' service.
cp conf/postfix_outgoing_mail_header_filters /etc/postfix/outgoing_mail_header_filters

# Modify the `outgoing_mail_header_filters` file to use the local machine name and ip
# on the first received header line.  This may help reduce the spam score of email by
# removing the 127.0.0.1 reference.
sed -i "s/PRIMARY_HOSTNAME/$PRIMARY_HOSTNAME/" /etc/postfix/outgoing_mail_header_filters
sed -i "s/PUBLIC_IP/$PUBLIC_IP/" /etc/postfix/outgoing_mail_header_filters

# Enable TLS on incoming connections. It is not required on port 25, allowing for opportunistic
# encryption. On ports 465 and 587 it is mandatory (see above). Shared and non-shared settings are
# given here. Shared settings include:
# * Require TLS before a user is allowed to authenticate.
# * Set the path to the server TLS certificate. The DH parameters for the DHE ciphers (ports 465
#   and 587 only) are OpenSSL's: a standard group of RFC 3526 as strong as the certificate's key.
#   Postfix 3.10 warns that support for smtpd_tls_dh1024_param_file will be removed, so an
#   existing setting is removed below.
# For port 25 only (fork):
# * TLS 1.2 and 1.3 only, and with TLS 1.2 only ECDHE with an AEAD cipher: the "high" list below
#   without its DHE ciphers, and the signatures and groups of conf/postfix-tls-server.cnf (all set above). This is the SMTP
#   profile of NCSC-NL's TLS guidelines 2026-12, and what internet.nl's mail test accepts without
#   a remark. Upstream uses Mozilla's "Old" profile here (TLS 1.0, CBC, RSA key exchange), as a
#   server that can use none of the ciphers sends its mail in cleartext instead. Only servers
#   without TLS 1.2 or without ECDHE and AES-GCM or ChaCha20 are left to do so, such as those on
#   Windows Server 2012 R2 and older (which have ECDHE with AES-GCM for ECDSA certificates only).
#   Outgoing mail keeps the "Old" list (tls_medium_cipherlist).
tools/editconf.py /etc/postfix/main.cf \
	smtpd_tls_security_level=may\
	smtpd_tls_auth_only=yes \
	smtpd_tls_cert_file="$STORAGE_ROOT/ssl/ssl_certificate.pem" \
	smtpd_tls_key_file="$STORAGE_ROOT/ssl/ssl_private_key.pem" \
	smtpd_tls_protocols="!SSLv2,!SSLv3,!TLSv1,!TLSv1.1" \
	smtpd_tls_ciphers=high \
	smtpd_tls_exclude_ciphers=aNULL,RC4 \
	tls_preempt_cipherlist=no \
	smtpd_tls_received_header=yes
tools/editconf.py /etc/postfix/main.cf -e \
	smtpd_tls_dh1024_param_file=

# Key exchange (TLS 1.3 groups), for the SMTP server and the SMTP client: both
# lists empty, so Postfix uses OpenSSL's own group preferences, as postconf(5)
# says for post-quantum cryptography ("tls_eecdh_auto_curves"). With OpenSSL
# 3.5 that is the hybrid post-quantum group X25519MLKEM768 first, then X25519,
# P-256, X448, P-384, P-521, ffdhe2048 and ffdhe3072. The SMTP server and nginx
# use that list without the last two (conf/postfix-tls-server.cnf,
# conf/nginx-ssl.conf). A client without X25519MLKEM768 gets X25519 or P-256 as before; the
# SMTP client sends key shares for X25519MLKEM768 and X25519, so servers
# without it answer at once. Postfix's own lists (postconf -d) have no
# post-quantum group. TLS 1.2 does not change.
tools/editconf.py /etc/postfix/main.cf \
	tls_eecdh_auto_curves= \
	tls_ffdhe_auto_groups=

# For ports 465/587 (via the 'mandatory' settings):
# * Use Mozilla's "Intermediate" TLS recommendations from https://ssl-config.mozilla.org/#server=postfix&server-version=3.3.0&config=intermediate&openssl-version=1.1.1
#   using and overriding the "high" cipher list. Port 25 uses it too, without DHE (above).
tools/editconf.py /etc/postfix/main.cf \
	smtpd_tls_mandatory_protocols="!SSLv2,!SSLv3,!TLSv1,!TLSv1.1" \
	smtpd_tls_mandatory_ciphers=high \
	tls_high_cipherlist=ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:DHE-RSA-AES128-GCM-SHA256:DHE-RSA-AES256-GCM-SHA384 \
	smtpd_tls_mandatory_exclude_ciphers=aNULL,DES,3DES,MD5,DES+MD5,RC4

# Prevent non-authenticated users from sending mail that requires being
# relayed elsewhere. We don't want to be an "open relay". On outbound
# mail, require one of:
#
# * `permit_sasl_authenticated`: Authenticated users (i.e. on port 465/587).
# * `permit_mynetworks`: Mail that originates locally.
# * `reject_unauth_destination`: No one else. (Permits mail whose destination is local and rejects other mail.)
tools/editconf.py /etc/postfix/main.cf \
	smtpd_relay_restrictions=permit_sasl_authenticated,permit_mynetworks,reject_unauth_destination


# ### DANE

# When connecting to remote SMTP servers, prefer TLS and use DANE if available.
#
# Preferring ("opportunistic") TLS means Postfix will use TLS if the remote end
# offers it, otherwise it will transmit the message in the clear. Postfix will
# accept whatever SSL certificate the remote end provides. Opportunistic TLS
# protects against passive easvesdropping (but not man-in-the-middle attacks).
# Since we'd rather have poor encryption than none at all, we use Mozilla's
# "Old" recommendations at https://ssl-config.mozilla.org/#server=postfix&server-version=3.3.0&config=old&openssl-version=1.1.1
# for opportunistic encryption but "Intermediate" recommendations when DANE
# is used (see next and above). The "high" cipher list is set above, the "medium" one (Mozilla's
# "Old") here: only the SMTP client uses it.

# DANE takes this a step further:
# Postfix queries DNS for the TLSA record on the destination MX host. If no TLSA records are found,
# then opportunistic TLS is used. Otherwise the server certificate must match the TLSA records
# or else the mail bounces. TLSA also requires DNSSEC on the MX host. Postfix doesn't do DNSSEC
# itself but assumes the system's nameserver does and reports DNSSEC status. Thus this also
# relies on our local DNS server (see system.sh) and `smtp_dns_support_level=dnssec`.
#
# The `smtp_tls_CAfile` is superfluous, but it eliminates warnings in the logs about untrusted certs,
# which we don't care about seeing because Postfix is doing opportunistic TLS anyway. Better to encrypt,
# even if we don't know if it's to the right party, than to not encrypt at all. Instead we'll
# now see notices about trusted certs. The CA file is provided by the package `ca-certificates`.
tools/editconf.py /etc/postfix/main.cf \
	smtp_tls_protocols=\!SSLv2,\!SSLv3 \
	smtp_tls_ciphers=medium \
	tls_medium_cipherlist=ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:DHE-RSA-AES128-GCM-SHA256:DHE-RSA-AES256-GCM-SHA384:DHE-RSA-CHACHA20-POLY1305:ECDHE-ECDSA-AES128-SHA256:ECDHE-RSA-AES128-SHA256:ECDHE-ECDSA-AES128-SHA:ECDHE-RSA-AES128-SHA:ECDHE-ECDSA-AES256-SHA384:ECDHE-RSA-AES256-SHA384:ECDHE-ECDSA-AES256-SHA:ECDHE-RSA-AES256-SHA:DHE-RSA-AES128-SHA256:DHE-RSA-AES256-SHA256:AES128-GCM-SHA256:AES256-GCM-SHA384:AES128-SHA256:AES256-SHA256:AES128-SHA:AES256-SHA:DES-CBC3-SHA \
	smtp_tls_exclude_ciphers=aNULL,RC4 \
	smtp_tls_security_level=dane \
	smtp_dns_support_level=dnssec \
	smtp_tls_mandatory_protocols="!SSLv2,!SSLv3,!TLSv1,!TLSv1.1" \
	smtp_tls_mandatory_ciphers=high \
	smtp_tls_CAfile=/etc/ssl/certs/ca-certificates.crt \
	smtp_tls_loglevel=2

# ### Incoming Mail

# Pass mail to spampd, which acts as the local delivery agent (LDA),
# which then passes the mail over to the Dovecot LMTP server after.
# spampd runs on port 10025 by default.
#
# In a basic setup we would pass mail directly to Dovecot by setting
# virtual_transport to `lmtp:unix:private/dovecot-lmtp`.
tools/editconf.py /etc/postfix/main.cf "virtual_transport=lmtp:[127.0.0.1]:10025"
# Clear the lmtp_destination_recipient_limit setting which in previous
# versions of Mail-in-a-Box was set to 1 because of a spampd bug.
# See https://github.com/mail-in-a-box/mailinabox/issues/1523.
tools/editconf.py /etc/postfix/main.cf  -e lmtp_destination_recipient_limit=


# Who can send mail to us? Some basic filters.
#
# * `reject_non_fqdn_sender`: Reject not-nice-looking return paths.
# * `reject_unknown_sender_domain`: Reject return paths with invalid domains.
# * `reject_authenticated_sender_login_mismatch`: Reject if mail FROM address does not match the client SASL login
# * `reject_rhsbl_sender`: Reject return paths that use blacklisted domains.
# * `permit_sasl_authenticated`: Authenticated users (i.e. on port 587) can skip further checks.
# * `permit_mynetworks`: Mail that originates locally can skip further checks.
# * `reject_rbl_client`: Reject connections from IP addresses blacklisted in zen.spamhaus.org
# * `reject_unlisted_recipient`: Although Postfix will reject mail to unknown recipients, it's nicer to reject such mail ahead of greylisting rather than after.
# * `check_policy_service`: Apply greylisting using postgrey.
#
# Note the spamhaus rbl return codes are taken into account as advised here: https://docs.spamhaus.com/datasets/docs/source/40-real-world-usage/PublicMirrors/MTAs/020-Postfix.html
# Notes: #NODOC
# permit_dnswl_client can pass through mail from whitelisted IP addresses, which would be good to put before greylisting #NODOC
# so these IPs get mail delivered quickly. But when an IP is not listed in the permit_dnswl_client list (i.e. it is not #NODOC
# whitelisted) then postfix does a DEFER_IF_REJECT, which results in all "unknown user" sorts of messages turning into #NODOC
# "450 4.7.1 Client host rejected: Service unavailable". This is a retry code, so the mail doesn't properly bounce. #NODOC
# reject_authenticated_sender_login_mismatch only acts where SASL is enabled (ports 465/587). On port 25 Postfix #NODOC
# logs "restriction `reject_authenticated_sender_login_mismatch' ignored: no SASL support" for incoming mail; that is #NODOC
# expected and harmless (same in upstream Mail-in-a-Box on 22.04, the smtpd_check.c code is unchanged up to 3.10). #NODOC
#
# Senders that skip greylisting (fork feature): if the administrator keeps the file
# /etc/postfix/greylist_bypass_senders (Postfix access(5) format: one sender address or
# domain per line followed by OK), mail from those senders is not greylisted. The file
# is the administrator's, setup only runs postmap on it (run it yourself after editing).
# The entries are meant for single senders, not for whole provider pools. OK ends
# smtpd_recipient_restrictions, so the quota check (port 12340) moves in front of the
# sender check; without the file the restrictions are those of upstream Mail-in-a-Box.
# To turn it off, delete the file and run setup: until then main.cf still names the
# table, so keep its .db (without it Postfix defers all incoming mail, 451 4.3.5).
GREYLIST_BYPASS=/etc/postfix/greylist_bypass_senders
POLICY_CHECKS="check_policy_service inet:127.0.0.1:10023,check_policy_service inet:127.0.0.1:12340"
if [ -f "$GREYLIST_BYPASS" ]; then
	if postmap "hash:$GREYLIST_BYPASS"; then
		POLICY_CHECKS="check_policy_service inet:127.0.0.1:12340,check_sender_access hash:$GREYLIST_BYPASS,check_policy_service inet:127.0.0.1:10023"
	else
		echo "WARNING: postmap failed on $GREYLIST_BYPASS, its senders are greylisted like all others."
	fi
fi
tools/editconf.py /etc/postfix/main.cf \
	smtpd_sender_restrictions="reject_non_fqdn_sender,reject_unknown_sender_domain,reject_authenticated_sender_login_mismatch,reject_rhsbl_sender dbl.spamhaus.org=127.0.1.[2..99]" \
	smtpd_recipient_restrictions="permit_sasl_authenticated,permit_mynetworks,reject_rbl_client zen.spamhaus.org=127.0.0.[2..11],reject_unlisted_recipient,$POLICY_CHECKS"

# Postfix connects to Postgrey on the 127.0.0.1 interface specifically. Ensure that
# Postgrey listens on the same interface (and not IPv6, for instance).
# A lot of legit mail servers try to resend before 300 seconds.
# As a matter of fact RFC is not strict about retry timer so postfix and
# other MTA have their own intervals. To fix the problem of receiving
# e-mails really latter, delay of greylisting has been set to
# 180 seconds (default is 300 seconds). We will move the postgrey database
# under $STORAGE_ROOT. This prevents a "warming up" that would have occurred
# previously with a migrated or reinstalled OS.  We will specify this new path
# with the --dbdir=... option. Arguments within POSTGREY_OPTS can not have spaces,
# including dbdir. This is due to the way the init script sources the
# /etc/default/postgrey file. --dbdir=... either needs to be a path without spaces
# (luckily $STORAGE_ROOT does not currently work with spaces), or it needs to be a
# symlink without spaces that can point to a folder with spaces).  We'll just assume
# $STORAGE_ROOT won't have spaces to simplify things.
tools/editconf.py /etc/default/postgrey \
	POSTGREY_OPTS=\""--inet=127.0.0.1:10023 --delay=180 --dbdir=$STORAGE_ROOT/mail/postgrey/db"\"


# If the $STORAGE_ROOT/mail/postgrey is empty, copy the postgrey database over from the old location
if [ ! -d "$STORAGE_ROOT/mail/postgrey/db" ]; then
	# Stop the service
	service postgrey stop
	# Ensure the new paths for postgrey db exists
	mkdir -p "$STORAGE_ROOT/mail/postgrey/db"
	# Move over database files, as postgrey, which owns them and (given to it
	# through descriptors, refusing links) the new directories: www-data may
	# write in $STORAGE_ROOT/mail (setup/webmail.sh), and root's mv followed a
	# link put there into any directory (B147).
	tools/write_conf.py --own "$STORAGE_ROOT/mail/postgrey" postgrey postgrey 700
	tools/write_conf.py --own "$STORAGE_ROOT/mail/postgrey/db" postgrey postgrey 700
	sudo -u postgrey mv /var/lib/postgrey/* "$STORAGE_ROOT/mail/postgrey/db/" || true
fi
# Ensure permissions are set. www-data may write in $STORAGE_ROOT/mail
# (setup/webmail.sh): chown -R without a trailing slash and the modes through
# a descriptor do not follow a symbolic link put there (B147).
chown -R postgrey:postgrey "$STORAGE_ROOT/mail/postgrey"
tools/write_conf.py --own "$STORAGE_ROOT/mail/postgrey" postgrey postgrey 700
tools/write_conf.py --own "$STORAGE_ROOT/mail/postgrey/db" postgrey postgrey 700

# We are going to setup a newer whitelist for postgrey, the version included in the distribution is old
cat > /etc/cron.daily/mailinabox-postgrey-whitelist << EOF;
#!/bin/bash

# Mail-in-a-Box

# check we have a postgrey_whitelist_clients file and that it is not older than 28 days
if [ ! -f /etc/postgrey/whitelist_clients ] || find /etc/postgrey/whitelist_clients -mtime +28 | grep -q '.' ; then
    # ok we need to update the file, so lets try to fetch it
    # (into a directory of root's own, not under a fixed name in /tmp, B97)
    tmp=\$(mktemp -d) || exit 1
    if curl https://postgrey.schweikert.ch/pub/postgrey_whitelist_clients --output "\$tmp/postgrey_whitelist_clients" -sS --fail > /dev/null 2>&1 ; then
        # if fetching hasn't failed yet then check it is a plain text file
        # curl manual states that --fail sometimes still produces output
        # this final check will at least check the output is not html
        # before moving it into place
        if [ "\$(file -b --mime-type "\$tmp/postgrey_whitelist_clients")" == "text/plain" ]; then
            mv "\$tmp/postgrey_whitelist_clients" /etc/postgrey/whitelist_clients
            service postgrey restart
        fi
    fi
    rm -rf "\$tmp"
fi
EOF
chmod +x /etc/cron.daily/mailinabox-postgrey-whitelist
/etc/cron.daily/mailinabox-postgrey-whitelist

# Increase the message size limit from 10MB to 128MB.
# The same limit is specified in nginx.conf for mail submitted via webmail and Z-Push.
tools/editconf.py /etc/postfix/main.cf \
	message_size_limit=134217728

# Allow the two SMTP ports in the firewall.

ufw_allow smtp
ufw_allow smtps
ufw_allow submission

# A stop or restart of Postfix while tlsmgr opens its TLS session cache (a
# Berkeley DB btree, the package default for smtp_tls_session_cache_database)
# can leave Berkeley DB's temporary file __db.smtp_scache.db behind. Every
# later tlsmgr then waits 100 seconds and fails ("open database ... File
# exists"), and the first SMTP connections after each start get no greeting
# meanwhile. While Postfix is stopped such files are stale (tlsmgr empties
# the cache when it starts anyway), so remove them before each start.
POSTFIX_DROPIN=/etc/systemd/system/postfix.service.d/mailinabox-stale-db.conf
POSTFIX_DROPIN_TEXT="[Service]
ExecStartPre=+/bin/sh -c 'rm -f /var/lib/postfix/__db.*'"
if [ "$(cat "$POSTFIX_DROPIN" 2> /dev/null)" != "$POSTFIX_DROPIN_TEXT" ]; then
	mkdir -p "$(dirname "$POSTFIX_DROPIN")"
	echo "$POSTFIX_DROPIN_TEXT" > "$POSTFIX_DROPIN"
	systemctl daemon-reload
fi

# Restart services. Postfix reloads (B122): a restart only when the listen
# settings changed (on the first run) or Postfix does not run.

if [ "$(postconf -h inet_interfaces inet_protocols)" != "$postfix_listen_before" ]; then
	reload_postfix restart
else
	reload_postfix
fi
# Its Perl modules (Net::Server) are read, not mapped: their updates count too.
restart_on_change postgrey "postgrey libnet-server-perl" /etc/default/postgrey tree:/etc/postgrey \
	tree:/etc/systemd/system/postgrey.service.d
