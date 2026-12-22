#!/bin/bash
# Nextcloud
##########################

source setup/functions.sh # load our functions
source /etc/mailinabox.conf # load global vars

# ### Installing Nextcloud

echo "Installing Nextcloud (contacts/calendar)..."

# Nextcloud core and app (plugin) versions to install.
# With each version we store a hash to ensure we install what we expect.

# Nextcloud core
# --------------
# * See https://nextcloud.com/changelog for the latest version.
# * Check https://docs.nextcloud.com/server/latest/admin_manual/installation/system_requirements.html
#   for whether it supports the version of PHP available on this machine.
# * Since Nextcloud only supports upgrades from consecutive major versions,
#   we automatically install intermediate versions as needed.
# * The hash is the SHA256 hash of the ZIP package. Nextcloud publishes it next to the download
#   (https://download.nextcloud.com/server/releases/nextcloud-<ver>.zip.sha256; there is no .sha1).
#   Check it against the hash this script prints when it doesn't match what is below.
nextcloud_ver=34.0.6
nextcloud_hash=ec74a0cf6de20e2a234c5bde55e370e4a7f12b46a266ae3d33c8f3edc17b153e

# Nextcloud apps
# --------------
# * Find the most recent tag that is compatible with the Nextcloud version above by:
#   https://github.com/nextcloud-releases/contacts/tags
#   https://github.com/nextcloud-releases/calendar/tags
#   https://github.com/nextcloud-releases/user_external/tags
#
# * For these three packages, contact, calendar and user_external, the hash is the SHA256 hash of
# the release tarball (from the releases/download URL, not the source archive). GitHub shows it as
# the asset "digest" on https://github.com/nextcloud-releases/<app>/releases/expanded_assets/v<ver>
# (the unauthenticated API is rate-limited). Cross-check with: curl -sL <url> | sha256sum
# (wget_verify still accepts 40-char SHA1 hashes, but don't add new ones.)

# Always ensure the versions are supported, see https://apps.nextcloud.com/apps/contacts
contacts_ver=8.10.0
contacts_hash=035d943115f129d20fbaba19b2124a0d2f65a59c35cabe142495bb6ae650d549

# Always ensure the versions are supported, see https://apps.nextcloud.com/apps/calendar
calendar_ver=6.6.6
calendar_hash=b19149fad6462ce8ec028e53551651d1b1291f30cd3dbd70e85434b1d28b4abe

# Always ensure the versions are supported, see https://apps.nextcloud.com/apps/user_external
# user_external 4.0.0 declares nextcloud min-version=31 max-version=34 and there is no release
# for Nextcloud 35 yet (checked 2026-10-22), so Nextcloud 34 is the ceiling for now.
user_external_ver=4.0.0
user_external_hash=f1f98c577bd02177fe74e9199f8e50d0c288ffa94bb50a227101a5ba0633c529

# Developer advice (test plan)
# ----------------------------
# When upgrading above versions, how to test?
#
# 1. Enter your server instance (or on the Vagrant image)
# 1. Git clone <your fork>
# 2. Git checkout <your fork>
# 3. Run `sudo ./setup/nextcloud.sh`
# 4. Ensure the installation completes. If any hashes mismatch, correct them.
# 5. Enter nextcloud web, run following tests:
# 5.1 You still can create, edit and delete contacts
# 5.2 You still can create, edit and delete calendar events
# 5.3 You still can create, edit and delete users
# 5.4 Go to Administration > Logs and ensure no new errors are shown

# Clear prior packages and install dependencies from apt.
apt_get_quiet purge 'owncloud*' # we used to use the package manager

apt_install curl php"${PHP_VER}" php"${PHP_VER}"-fpm \
	php"${PHP_VER}"-cli php"${PHP_VER}"-sqlite3 php"${PHP_VER}"-gd php"${PHP_VER}"-imap php"${PHP_VER}"-curl \
	php"${PHP_VER}"-dev php"${PHP_VER}"-gd php"${PHP_VER}"-xml php"${PHP_VER}"-mbstring php"${PHP_VER}"-zip php"${PHP_VER}"-apcu \
	php"${PHP_VER}"-intl php"${PHP_VER}"-imagick php"${PHP_VER}"-gmp php"${PHP_VER}"-bcmath

# Enable APC before Nextcloud tools are run.
tools/editconf.py /etc/php/"$PHP_VER"/mods-available/apcu.ini -c ';' \
	apc.enabled=1 \
	apc.enable_cli=1

# Called when a Nextcloud upgrade step fails. php-fpm was stopped before the upgrade chain
# and also serves Roundcube and Z-Push, so start it again before bailing out.
NextcloudUpgradeFailed() {
	echo "Nextcloud upgrade failed. A copy of ${NEXTCLOUD_BACKUP_WHAT:-the installation, database and configuration} from"
	echo "before the upgrade is in ${BACKUP_DIRECTORY:-$STORAGE_ROOT/owncloud-backup}."
	if [ -n "${NEXTCLOUD_RESTORE_HINT:-}" ]; then echo "$NEXTCLOUD_RESTORE_HINT"; fi
	echo "See $STORAGE_ROOT/owncloud/nextcloud.log, fix the cause and run setup again."
	service php"$PHP_VER"-fpm start &> /dev/null || /bin/true
	exit 1
}

# Run "occ upgrade" with the given PHP binary (e.g. php8.2) and retry it if it fails.
# The setup scripts run with "set -e", so the exit code must be caught explicitly.
# occ upgrade exits with 0 on success and when no upgrade is needed, with 2 when no
# upgrade is needed but maintenance mode is still on (e.g. left over from a failed
# attempt), and with 5 when the upgrade failed. Three attempts are needed so that an
# attempt that only turns off maintenance mode is checked once more. A failed attempt
# leaves maintenance mode on, and an upgrade that starts in maintenance mode keeps it
# on even when it succeeds, so it is turned off after a successful retry.
NextcloudUpgrade() {
	local php=$1 E attempt
	for attempt in 1 2 3; do
		E=0
		sudo -u www-data "$php" /usr/local/lib/owncloud/occ upgrade || E=$?
		case $E in
			0)
				if [ "$attempt" -gt 1 ]; then
					sudo -u www-data "$php" /usr/local/lib/owncloud/occ maintenance:mode --off || /bin/true
				fi
				break ;;
			2)
				echo "Nextcloud is still in maintenance mode, turning it off and trying again..."
				sudo -u www-data "$php" /usr/local/lib/owncloud/occ maintenance:mode --off || /bin/true ;;
			*)
				echo "Nextcloud upgrade failed (exit code $E, attempt $attempt of 3)." ;;
		esac
	done
	if [ $E -ne 0 ]; then NextcloudUpgradeFailed; fi
}

# Database maintenance after each upgrade step, with the given PHP binary.
NextcloudUpgradeDb() {
	local php=$1

	# Add missing indices. NextCloud didn't include this in the normal upgrade because it might take some time.
	sudo -u www-data "$php" /usr/local/lib/owncloud/occ db:add-missing-indices || NextcloudUpgradeFailed
	sudo -u www-data "$php" /usr/local/lib/owncloud/occ db:add-missing-primary-keys || NextcloudUpgradeFailed

	# Run conversion to BigInt identifiers, this process may take some time on large tables.
	sudo -u www-data "$php" /usr/local/lib/owncloud/occ db:convert-filecache-bigint --no-interaction || NextcloudUpgradeFailed
}

# Whether the next upgrade step runs with PHP_LEGACY_VER (see InstallNextcloud).
needs_legacy_php() {
	[[ ${CURRENT_NEXTCLOUD_VER} =~ ^2[6789] || ${CURRENT_NEXTCLOUD_VER} =~ ^3[01] ]]
}

# The PHP of the upgrade steps, from deb.sury.org. Its builds may need a newer
# library than Ubuntu 26.04 has: since December 2026 php8.2-cli needs
# libpcre2-8-0 10.47 (Ubuntu: 10.46), and with the pin of setup/system.sh, which
# keeps everything else from there out, it could not be installed any more
# (B239). So libpcre2 may come from deb.sury.org too, only during this call;
# at the end of this script sury_packages_to_ubuntu moves it back. Keep both
# lists in sync with legacy_php_check in tools/upgrade-in-place-to-2604.sh and
# tools/migrate-to-2604.sh (tests/fork/legacy-php.py compares them).
LEGACY_PHP_LIBS="libpcre2-*"
LEGACY_PHP_MODULES="cli sqlite3 gd imap curl dev xml mbstring zip apcu intl imagick gmp bcmath"
install_legacy_php() {
	local rc=0
	echo "Installing Legacy PHP version for Nextcloud upgrade..."
	cat > "$SURY_LEGACY_PINS" << EOF
# Mail-in-a-Box (setup/nextcloud.sh), only while setup installs PHP $PHP_LEGACY_VER.
Package: $LEGACY_PHP_LIBS
Pin: origin packages.sury.org
Pin-Priority: 500
EOF
	# shellcheck disable=SC2086
	( apt_install $(printf "php$PHP_LEGACY_VER-%s " $LEGACY_PHP_MODULES) ) || rc=$?
	rm -f "$SURY_LEGACY_PINS"
	if [ "$rc" != 0 ]; then
		echo "PHP $PHP_LEGACY_VER for the Nextcloud upgrade could not be installed (see above). This step has not changed Nextcloud."
		exit "$rc"
	fi

	tools/editconf.py /etc/php/"$PHP_LEGACY_VER"/mods-available/apcu.ini -c ';' \
		apc.enabled=1 \
		apc.enable_cli=1
}

InstallNextcloud() {

	version=$1
	hash=$2
	version_contacts=$3
	hash_contacts=$4
	version_calendar=$5
	hash_calendar=$6
	version_user_external=${7:-}
	hash_user_external=${8:-}

	echo
	echo "Upgrading to Nextcloud version $version"
	echo

	# The PHP this step needs, before anything is removed: when it cannot be
	# installed, setup stops here with the old code and its database still
	# matching (B239). And before the download, which would be left behind in
	# /tmp (a tmpfs) by every try.
	if [ -e "$STORAGE_ROOT/owncloud/owncloud.db" ] && needs_legacy_php; then
		install_legacy_php
	fi

	# Download and verify, into a directory of root's own, not under fixed
	# names in /tmp that another local user could create first (B97).
	local dl; dl=$(mktemp -d)
	wget_verify "https://download.nextcloud.com/server/releases/nextcloud-$version.zip" "$hash" "$dl/nextcloud.zip"

	# Remove the current owncloud/Nextcloud
	rm -rf /usr/local/lib/owncloud

	# Extract ownCloud/Nextcloud
	unzip -q "$dl/nextcloud.zip" -d /usr/local/lib
	mv /usr/local/lib/nextcloud /usr/local/lib/owncloud
	rm -f "$dl/nextcloud.zip"

	# The two apps we actually want are not in Nextcloud core. Download the releases from
	# their github repositories.
	mkdir -p /usr/local/lib/owncloud/apps

	wget_verify "https://github.com/nextcloud-releases/contacts/releases/download/v$version_contacts/contacts-v$version_contacts.tar.gz" "$hash_contacts" "$dl/contacts.tgz"
	tar xf "$dl/contacts.tgz" -C /usr/local/lib/owncloud/apps/
	rm "$dl/contacts.tgz"

	wget_verify "https://github.com/nextcloud-releases/calendar/releases/download/v$version_calendar/calendar-v$version_calendar.tar.gz" "$hash_calendar" "$dl/calendar.tgz"
	tar xf "$dl/calendar.tgz" -C /usr/local/lib/owncloud/apps/
	rm "$dl/calendar.tgz"

	# Starting with Nextcloud 15, the app user_external is no longer included in Nextcloud core,
	# we will install from their github repository.
	if [ -n "$version_user_external" ]; then
		wget_verify "https://github.com/nextcloud-releases/user_external/releases/download/v$version_user_external/user_external-v$version_user_external.tar.gz" "$hash_user_external" "$dl/user_external.tgz"
		tar -xf "$dl/user_external.tgz" -C /usr/local/lib/owncloud/apps/
		rm "$dl/user_external.tgz"
	fi
	rm -rf "$dl"

	# Fix weird permissions.
	chmod 750 /usr/local/lib/owncloud/{apps,config}

	# Create a symlink to the config.php in STORAGE_ROOT (for upgrades we're restoring the symlink we previously
	# put in, and in new installs we're creating a symlink and will create the actual config later).
	ln -sf "$STORAGE_ROOT/owncloud/config.php" /usr/local/lib/owncloud/config/config.php

	# Make sure permissions are correct or the upgrade step won't run.
	# $STORAGE_ROOT/owncloud may not yet exist, so use -f to suppress
	# that error.
	chown -f -R www-data:www-data "$STORAGE_ROOT/owncloud" /usr/local/lib/owncloud || /bin/true

	# If this isn't a new installation, immediately run the upgrade script.
	# NextcloudUpgrade checks for success and retries (ownCloud 8.1.1 broke upgrades,
	# it may fail on the first attempt, but that can be OK).
	if [ -e "$STORAGE_ROOT/owncloud/owncloud.db" ]; then
		if needs_legacy_php; then
            #
            # CURRENT_NEXTCLOUD_VER is still the version *before* this step, while occ runs the code
            # of the version just unpacked. CURRENT 26..31 means we are installing 27..32, which need
            # PHP 8.2 (lib/versioncheck.php: NC 27 < 8.3, NC 30 < 8.4, NC 31 and 32 < 8.5).
            # CURRENT 32 and later means installing 33/34, which accept 8.2 to 8.5, so they use PHP 8.5.
            # Older versions never get here (see the "not supported" branches below).
            #
            # (Installed above, before the old code was removed: install_legacy_php.)
            NextcloudUpgrade php"$PHP_LEGACY_VER"
            NextcloudUpgradeDb php"$PHP_LEGACY_VER"
        else
            #
            # Upgrade using 8.5
            #
            NextcloudUpgrade php"$PHP_VER"
            NextcloudUpgradeDb php"$PHP_VER"
        fi
	fi
}

# Current Nextcloud Version, #1623
# Checking /usr/local/lib/owncloud/version.php shows version of the Nextcloud application, not the DB
# $STORAGE_ROOT/owncloud is kept together even during a backup. It is better to rely on config.php than
# version.php since the restore procedure can leave the system in a state where you have a newer Nextcloud
# application version than the database.

# The copies in $STORAGE_ROOT/owncloud-backup (owncloud.db holds every user's
# calendars and contacts) were readable by every local account: the directory
# and its subdirectories 0755, the database copies 0644 (B177). Only root needs
# them (tools/owncloud-restore.sh), so the directory is 0700, which closes all
# copies, also those of earlier runs. With "create" it is made if missing (just
# before a backup); otherwise only an existing one is closed. Something else
# than a directory there (a symbolic link, which chmod, mkdir -p and cp would
# follow, or a file) is left alone: without "create" it is reported, with
# "create" setup stops, as the backup must not be written through it.
owncloud_backup_private() {
	local d="$STORAGE_ROOT/owncloud-backup"
	if [ -L "$d" ] || { [ -e "$d" ] && [ ! -d "$d" ]; }; then
		if [ "${1:-}" = "create" ]; then
			echo "Setup stopped: $d is not a directory (a symbolic link or a file), so Nextcloud's backup copies cannot go there. Move it away and run setup again." >&2
			exit 1
		fi
		echo "Not changing $d: it is not a directory (a symbolic link or a file)."
		return 0
	fi
	if [ ! -e "$d" ] && [ "${1:-}" = "create" ]; then
		mkdir -m 0700 "$d"
	fi
	if [ -d "$d" ]; then
		chmod 0700 "$d"
	fi
}
owncloud_backup_private

# If config.php exists, get version number, otherwise CURRENT_NEXTCLOUD_VER is empty.
# Read from the file's 'version' line (Nextcloud writes it with var_export, one
# key per line), as www-data, which owns it. Up to v78-r2604.1 root included
# the file in PHP, so PHP code that www-data had added to it ran as root (B147).
if [ -f "$STORAGE_ROOT/owncloud/config.php" ]; then
	CURRENT_NEXTCLOUD_VER=$(sudo -u www-data sed -n "/^[[:space:]]*'version'[[:space:]]*=>[[:space:]]*'\([0-9.]*\)'.*/{s//\1/p;q}" "$STORAGE_ROOT/owncloud/config.php")
else
	CURRENT_NEXTCLOUD_VER=""
fi

# If the Nextcloud directory is missing (never been installed before, or the nextcloud version to be installed is different
# from the version currently installed, do the install/upgrade
if [ ! -d /usr/local/lib/owncloud/ ] || [[ ! ${CURRENT_NEXTCLOUD_VER} =~ ^$nextcloud_ver ]]; then

	# Stop php-fpm if running. If they are not running (which happens on a previously failed install), dont bail.
	# setup/start.sh starts it again if the run ends before its restart after zpush.sh (B149).
	stop_php_fpm

	# Backup the existing ownCloud/Nextcloud.
	# Create a backup directory to store the current installation and database to
	BACKUP_DIRECTORY=$STORAGE_ROOT/owncloud-backup/$(date +"%Y-%m-%d-%T")
	owncloud_backup_private create
	mkdir -p "$BACKUP_DIRECTORY"
	if [ -d /usr/local/lib/owncloud/ ]; then
		echo "Upgrading Nextcloud --- backing up existing installation, configuration, and database to directory to $BACKUP_DIRECTORY..."
		cp -r /usr/local/lib/owncloud "$BACKUP_DIRECTORY/owncloud-install"
	fi
	# Only a regular file is backed up: www-data owns $STORAGE_ROOT/owncloud and
	# could have put a symbolic link there, whose target root would read into
	# the backup (or, kept as a link, tools/owncloud-restore.sh later) (B147).
	# cp -P: a link put there after the test is copied as a link.
	for f in owncloud.db config.php; do
		if [ -L "$STORAGE_ROOT/owncloud/$f" ] || { [ -e "$STORAGE_ROOT/owncloud/$f" ] && [ ! -f "$STORAGE_ROOT/owncloud/$f" ]; }; then
			echo "Not backing up $STORAGE_ROOT/owncloud/$f: it is not a regular file."
		elif [ -e "$STORAGE_ROOT/owncloud/$f" ]; then
			cp -P "$STORAGE_ROOT/owncloud/$f" "$BACKUP_DIRECTORY"
		fi
	done

	# If ownCloud or Nextcloud was previously installed....
	if [ -n "${CURRENT_NEXTCLOUD_VER}" ]; then
		# Database migrations from ownCloud are no longer possible because ownCloud cannot be run under
		# PHP 7.

		if [ -e "$STORAGE_ROOT/owncloud/config.php" ]; then
			# Remove the read-onlyness of the config, which is needed for migrations, especially for v24
			sudo -u www-data sed -i -e '/config_is_read_only/d' "$STORAGE_ROOT/owncloud/config.php"
		fi

		if [[ ${CURRENT_NEXTCLOUD_VER} =~ ^[89] ]]; then
			echo "Upgrades from Mail-in-a-Box prior to v0.28 (dated July 30, 2018) with Nextcloud < 13.0.6 (you have ownCloud 8 or 9) are not supported. Upgrade to Mail-in-a-Box version v0.30 first. Setup will continue, but skip the Nextcloud migration."
			return 0
		elif [[ ${CURRENT_NEXTCLOUD_VER} =~ ^1[012] ]]; then
			echo "Upgrades from Mail-in-a-Box prior to v0.28 (dated July 30, 2018) with Nextcloud < 13.0.6 (you have ownCloud 10, 11 or 12) are not supported. Upgrade to Mail-in-a-Box version v0.30 first. Setup will continue, but skip the Nextcloud migration."
			return 0
		elif [[ ${CURRENT_NEXTCLOUD_VER} =~ ^1[3456789] ]]; then
			echo "Upgrades from Mail-in-a-Box prior to v60 with Nextcloud 19 or earlier are not supported. Upgrade to the latest Mail-in-a-Box version supported on your machine first. Setup will continue, but skip the Nextcloud migration."
			return 0
		elif [[ ${CURRENT_NEXTCLOUD_VER} =~ ^2[012345] ]]; then
			# The upgrade chain starts at Nextcloud 26. Nextcloud 20-23 need PHP <= 8.0 and 24/25 need
			# PHP <= 8.1 (lib/versioncheck.php); this release only provides PHP 8.5 and, for the chain, 8.2.
			echo "Upgrades from Nextcloud 25 or earlier are not supported on this version of Mail-in-a-Box. Upgrade to Mail-in-a-Box v68 or later on Ubuntu 22.04 first (Nextcloud 26). Setup will continue, but skip the Nextcloud migration."
			return 0
		fi

		# Hint: whenever you bump, remember this:
		# - Run a server with the previous version
		# - On a new if-else block, copy the versions/hashes from the previous version
		# - Run sudo ./setup/start.sh on the new machine. Upon completion, test its basic functionalities.
		# Each step uses the newest patch release of its major and the newest app releases whose
		# appinfo/info.xml accepts that major (and the PHP version the step runs with). All hashes are SHA256.

		if [[ ${CURRENT_NEXTCLOUD_VER} =~ ^26 ]]; then
			# runs with PHP 8.2 (NC 27: PHP 8.0-8.2)
			InstallNextcloud 27.1.11 ffbfd9857bcaaacaea97d709063b7d81132feb41051063ab6c171c95c6daf142 5.5.4 178aa6ec0b06d6bd72ff8eb87ac32ff267e97ccd93246b1eae1b5bb5263a61b0 4.7.20 f62b43853dfc1fc971b4ffe5992cedc499e8ed7dc118265cfdfe8c1531d4a912 3.4.0 5a7fbed5da3cbe335f753027b662179c92c17fb37babc875e9e285d8a13d47f3
			CURRENT_NEXTCLOUD_VER="27.1.11"
		fi
		if [[ ${CURRENT_NEXTCLOUD_VER} =~ ^27 ]]; then
			# runs with PHP 8.2
			InstallNextcloud 28.0.14 593f174f5098c793fb0314fd5847d891ed4e4db908ceba0d4e571544ac855c2d 5.5.4 178aa6ec0b06d6bd72ff8eb87ac32ff267e97ccd93246b1eae1b5bb5263a61b0 4.7.20 f62b43853dfc1fc971b4ffe5992cedc499e8ed7dc118265cfdfe8c1531d4a912 3.4.0 5a7fbed5da3cbe335f753027b662179c92c17fb37babc875e9e285d8a13d47f3
			CURRENT_NEXTCLOUD_VER="28.0.14"
		fi
		if [[ ${CURRENT_NEXTCLOUD_VER} =~ ^28 ]]; then
			# runs with PHP 8.2
			InstallNextcloud 29.0.16 6221c764b63369be6122bc414ee26a25bd9ce466f7d9ab29cd5ddb0c124c8eeb 6.0.7 29b4942b9b224dcb7e7528fafb6a6094e45593e893dff61e519c34b19bed29a6 4.7.20 f62b43853dfc1fc971b4ffe5992cedc499e8ed7dc118265cfdfe8c1531d4a912 3.4.0 5a7fbed5da3cbe335f753027b662179c92c17fb37babc875e9e285d8a13d47f3
			CURRENT_NEXTCLOUD_VER="29.0.16"
		fi
		if [[ ${CURRENT_NEXTCLOUD_VER} =~ ^29 ]]; then
			# runs with PHP 8.2 (NC 30: PHP 8.1-8.3)
			# No user_external release covers Nextcloud 30 (3.4.0 has max-version 29, 4.0.0 has
			# min-version 31), so occ upgrade disables it on this step; the 31 step installs 4.0.0
			# and the app:enable user_external further below turns it back on.
			InstallNextcloud 30.0.17 da51e17762785a36c1cf3fe2dc96cb356870695e384485e5980395493c15caf9 7.3.19 568472420cf212ceeb1dccc044c0bdaa83504ef15251a2c6e39b22b6064a3ab8 5.5.24 9a4e1b869aa478317363cb0876a5d128aa584e427216d2cbfb808215f5c296a8 3.4.0 5a7fbed5da3cbe335f753027b662179c92c17fb37babc875e9e285d8a13d47f3
			CURRENT_NEXTCLOUD_VER="30.0.17"
		fi
		if [[ ${CURRENT_NEXTCLOUD_VER} =~ ^30 ]]; then
			# runs with PHP 8.2
			InstallNextcloud 31.0.14 6f34d623f7c24c5ecb3c165083ddb5d6a10186dbc2fa73a23efda26ec92091a7 7.3.19 568472420cf212ceeb1dccc044c0bdaa83504ef15251a2c6e39b22b6064a3ab8 5.5.24 9a4e1b869aa478317363cb0876a5d128aa584e427216d2cbfb808215f5c296a8 4.0.0 f1f98c577bd02177fe74e9199f8e50d0c288ffa94bb50a227101a5ba0633c529
			CURRENT_NEXTCLOUD_VER="31.0.14"
		fi
		if [[ ${CURRENT_NEXTCLOUD_VER} =~ ^31 ]]; then
			# runs with PHP 8.2 (NC 32: PHP 8.1-8.4)
			InstallNextcloud 32.0.15 33e7adbe81c1ad0be61123a0fadc63ae2e392759f0c2557e008863eb69c6453d 8.3.21 45d12ff526515ce5efc52d8e0d42bd3446a66b9a423ee4eb92ebd44a6b5974c3 6.6.4 0557b6b5852a467cf3f746e59d56478d227f78bf7a66357b30dfc10cae4c7e3c 4.0.0 f1f98c577bd02177fe74e9199f8e50d0c288ffa94bb50a227101a5ba0633c529
			CURRENT_NEXTCLOUD_VER="32.0.15"
		fi
		if [[ ${CURRENT_NEXTCLOUD_VER} =~ ^32 ]]; then
			# runs with PHP 8.5 (NC 33: PHP 8.2-8.5)
			InstallNextcloud 33.0.10 ff602a1f1ba202f2137f10eecd201d3e80c5d94fd17ab984c688fb1bcb290645 8.9.2 92f7c79c411273045ed6346f6988c05af673c3170a3adaba91a15066b8dce7c5 6.6.4 0557b6b5852a467cf3f746e59d56478d227f78bf7a66357b30dfc10cae4c7e3c 4.0.0 f1f98c577bd02177fe74e9199f8e50d0c288ffa94bb50a227101a5ba0633c529
			CURRENT_NEXTCLOUD_VER="33.0.10"
		fi
		##
		# Placeholder for the move to Nextcloud 35. Not active: user_external (IMAP login) has no
		# release for Nextcloud 35 yet (4.0.0 has max-version 34, checked 2026-10-22). Today the
		# 33 -> 34 step is the final InstallNextcloud call below. Once user_external supports 35,
		# enable this explicit 33 -> 34 step (same values as nextcloud_ver/contacts/calendar today)
		# and move nextcloud_ver and the app pins at the top of this file to 35.
		# if [[ ${CURRENT_NEXTCLOUD_VER} =~ ^33 ]]; then
		#	# runs with PHP 8.5
		#	InstallNextcloud 34.0.6 ec74a0cf6de20e2a234c5bde55e370e4a7f12b46a266ae3d33c8f3edc17b153e 8.10.0 035d943115f129d20fbaba19b2124a0d2f65a59c35cabe142495bb6ae650d549 6.6.6 b19149fad6462ce8ec028e53551651d1b1291f30cd3dbd70e85434b1d28b4abe 4.0.0 f1f98c577bd02177fe74e9199f8e50d0c288ffa94bb50a227101a5ba0633c529
		#	CURRENT_NEXTCLOUD_VER="34.0.6"
		# fi
		##
	fi

	InstallNextcloud $nextcloud_ver $nextcloud_hash $contacts_ver $contacts_hash $calendar_ver $calendar_hash $user_external_ver $user_external_hash
fi

# Update the apps contacts, calendar and user_external to the versions at the
# top of this file when Nextcloud itself stays (B176). InstallNextcloud puts
# them in only together with a new Nextcloud, so up to v78-r2604.3 a new
# version of an app (a fix of calendar, say) reached an existing box only with
# the next update of Nextcloud. An app whose version (its appinfo/info.xml) is
# older than the pin, or that is missing, is replaced; a newer one is kept
# (Nextcloud does not downgrade an app). After InstallNextcloud, and on a
# fresh install, the versions match and nothing happens.
#
# www-data owns /usr/local/lib/owncloud and can create, replace or link any
# name in apps/ at any moment, so root never uses a name there that it chose
# itself (a fixed name like apps/.calendar.old could be a link to a directory
# by then, into which mv would move the app, e.g. into Python's library as a
# package that shadows a module of root's) and never moves into a name there
# without -T. The work is done in a directory of root's own in /usr/local/lib
# (mode 0700, the same file system as Nextcloud, not the tmpfs /tmp, from
# where mv would copy file by file):
#  1. every app to update is downloaded, checked against its SHA256 hash and
#     unpacked there first, so a failed download changes nothing;
#  2. PHP-FPM is stopped, as for an update of Nextcloud above (start.sh starts
#     it again, B149), and the database, config.php and the old apps are
#     copied to a new directory in $STORAGE_ROOT/owncloud-backup (only
#     regular files, as above, B147);
#  3. each old app is moved out of apps/ into root's directory and the new one
#     in with mv -T (rename(2), which does not follow a link: if www-data put
#     something in the way, mv fails and setup stops);
#  4. "occ upgrade" runs the apps' migrations. It refuses the read-only
#     config.php that the last setup run left (config_is_read_only, set again
#     at the end of this script), so the flag is removed first, as for an
#     update of Nextcloud. The old apps stay in the backup directory if it
#     fails; root's directory is removed on success, and a run that stopped
#     before leaves one that the next run removes.
# The installed version is read as www-data, with a time limit: root opens no
# path in apps/, which www-data could have made a FIFO or a link.
nextcloud_app_version() {
	timeout 20 sudo -u www-data sed -n 's:.*<version>\([0-9][0-9A-Za-z.~+-]*\)</version>.*:\1:p' "/usr/local/lib/owncloud/apps/$1/appinfo/info.xml" 2> /dev/null | head -n 1 || true
}
UpdateNextcloudApps() {
	local apps=/usr/local/lib/owncloud/apps dl item app version hash installed f
	local todo=()
	rm -rf /usr/local/lib/.nextcloud-apps.* /usr/local/lib/.nextcloud-db.* # of a run that stopped here
	for item in "contacts $contacts_ver $contacts_hash" "calendar $calendar_ver $calendar_hash" "user_external $user_external_ver $user_external_hash"; do
		read -r app version hash <<< "$item"
		installed=$(nextcloud_app_version "$app")
		if [ "$installed" = "$version" ]; then
			continue
		fi
		if [ -n "$installed" ] && [ "$(printf '%s\n%s\n' "$installed" "$version" | sort -V | tail -n 1)" = "$installed" ]; then
			echo "Nextcloud: $app $installed is newer than $version, keeping it."
			continue
		fi
		todo+=("$app $version $hash ${installed:--}")
	done
	if [ ${#todo[@]} = 0 ]; then
		return 0
	fi

	# 1. Download, check and unpack.
	dl=$(mktemp -d /usr/local/lib/.nextcloud-apps.XXXXXXXX)
	mkdir "$dl/new" "$dl/old"
	for item in "${todo[@]}"; do
		read -r app version hash installed <<< "$item"
		echo "Downloading the Nextcloud app $app $version..."
		wget_verify "https://github.com/nextcloud-releases/$app/releases/download/v$version/$app-v$version.tar.gz" "$hash" "$dl/$app.tgz"
		mkdir "$dl/unpack-$app"
		if ! tar -xf "$dl/$app.tgz" -C "$dl/unpack-$app" || [ ! -f "$dl/unpack-$app/$app/appinfo/info.xml" ]; then
			echo "Nextcloud: the archive of $app $version could not be unpacked or has no $app/appinfo/info.xml. Nothing was changed." >&2
			rm -rf "$dl"
			exit 1
		fi
		mv -T "$dl/unpack-$app/$app" "$dl/new/$app"
		chown -R www-data:www-data "$dl/new/$app"
	done

	# 2. Stop PHP-FPM and back up. The database is in WAL mode, and a cron.php
	# that started before setup stopped cron may still write to it (cron's
	# KillMode leaves its jobs running, see setup/start.sh), so copying
	# owncloud.db could miss transactions that are only in owncloud.db-wal.
	# www-data, the owner of the database, writes a consistent copy with
	# "VACUUM INTO" (root opens no database of www-data's) into a directory of
	# its own that root made for it in /usr/local/lib; root takes the file
	# from there if it is a regular file (B147) and removes the directory.
	stop_php_fpm
	BACKUP_DIRECTORY=$STORAGE_ROOT/owncloud-backup/$(date +"%Y-%m-%d-%T")
	owncloud_backup_private create
	mkdir -p "$BACKUP_DIRECTORY/apps"
	if [ -L "$STORAGE_ROOT/owncloud/owncloud.db" ] || { [ -e "$STORAGE_ROOT/owncloud/owncloud.db" ] && [ ! -f "$STORAGE_ROOT/owncloud/owncloud.db" ]; }; then
		echo "Not backing up $STORAGE_ROOT/owncloud/owncloud.db: it is not a regular file."
	elif [ -e "$STORAGE_ROOT/owncloud/owncloud.db" ]; then
		local dbcopy; dbcopy=$(mktemp -d /usr/local/lib/.nextcloud-db.XXXXXXXX)
		chown www-data:www-data "$dbcopy"
		if ! timeout 900 sudo -u www-data python3 -I -c 'import sqlite3, sys, urllib.parse
con = sqlite3.connect("file:" + urllib.parse.quote(sys.argv[1]) + "?mode=ro", uri=True, timeout=60)
con.execute("VACUUM INTO ?", (sys.argv[2],))
con.close()' "$STORAGE_ROOT/owncloud/owncloud.db" "$dbcopy/owncloud.db" \
				|| ! chown root:root "$dbcopy" || ! chmod 0700 "$dbcopy" \
				|| [ -L "$dbcopy/owncloud.db" ] || [ ! -f "$dbcopy/owncloud.db" ]; then
			# (The directory is root's again before the checks: www-data can no
			# longer swap the file for a link or a FIFO between them and cp.)
			rm -rf "$dbcopy"
			echo "Nextcloud: could not make a copy of the database for the backup (VACUUM INTO). Nothing was changed." >&2
			exit 1
		fi
		cp -P "$dbcopy/owncloud.db" "$BACKUP_DIRECTORY/owncloud.db"
		rm -rf "$dbcopy"
	fi
	if [ -L "$STORAGE_ROOT/owncloud/config.php" ] || { [ -e "$STORAGE_ROOT/owncloud/config.php" ] && [ ! -f "$STORAGE_ROOT/owncloud/config.php" ]; }; then
		echo "Not backing up $STORAGE_ROOT/owncloud/config.php: it is not a regular file."
	elif [ -e "$STORAGE_ROOT/owncloud/config.php" ]; then
		cp -P "$STORAGE_ROOT/owncloud/config.php" "$BACKUP_DIRECTORY"
	fi

	# 3. Swap.
	for item in "${todo[@]}"; do
		read -r app version hash installed <<< "$item"
		echo "Updating the Nextcloud app $app from ${installed/#-/(not installed)} to $version..."
		if [ -e "$apps/$app" ] || [ -L "$apps/$app" ]; then
			mv -T "$apps/$app" "$dl/old/$app"
			cp -a "$dl/old/$app" "$BACKUP_DIRECTORY/apps/$app"
		fi
		mv -T "$dl/new/$app" "$apps/$app"
	done

	# 4. Upgrade.
	if [ -e "$STORAGE_ROOT/owncloud/owncloud.db" ]; then
		sudo -u www-data sed -i -e '/config_is_read_only/d' "$STORAGE_ROOT/owncloud/config.php"
		NEXTCLOUD_BACKUP_WHAT="the replaced apps (apps/), the database and the configuration"
		NEXTCLOUD_RESTORE_HINT="To go back: with PHP-FPM stopped, copy owncloud.db and config.php from there to $STORAGE_ROOT/owncloud/ and the directories in apps/ to /usr/local/lib/owncloud/apps/ (all owned by www-data)."
		NextcloudUpgrade php"$PHP_VER"
		NEXTCLOUD_BACKUP_WHAT=
		NEXTCLOUD_RESTORE_HINT=
	fi
	rm -rf "$dl"
}
UpdateNextcloudApps

# A run that stopped after a swap and before its upgrade left Nextcloud
# needing an upgrade, in which state occ refuses most commands (app:enable
# below): finish it here. (The output is read first: with pipefail, grep -q
# ending the pipe early could fail it.)
if [ -e "$STORAGE_ROOT/owncloud/owncloud.db" ]; then
	nc_status=$(sudo -u www-data php"$PHP_VER" /usr/local/lib/owncloud/occ status --output=json 2> /dev/null || true)
	if [[ $nc_status == *'"needsDbUpgrade":true'* ]]; then
		echo "Nextcloud needs an upgrade (an earlier setup run stopped before it), running it now..."
		sudo -u www-data sed -i -e '/config_is_read_only/d' "$STORAGE_ROOT/owncloud/config.php"
		NextcloudUpgrade php"$PHP_VER"
	fi
fi

# Each update of Nextcloud or of one of its apps leaves a copy in
# $STORAGE_ROOT/owncloud-backup (the database, config.php and the replaced
# code, up to a few hundred MB each), and nothing removed them; the directory
# is not in the box's backup. Keep the three newest (the one of this run, if
# any, among them) and all of the last 14 days (the copy before an upgrade
# that failed and was tried again), and remove the older ones, through a
# descriptor of the
# directory and without following a symbolic link (the storage user owns
# $STORAGE_ROOT). A problem is reported, and setup goes on.
tools/owncloud_backup_prune.py "$STORAGE_ROOT" 3 \
	|| echo "Old Nextcloud backup copies in $STORAGE_ROOT/owncloud-backup were not removed (see above); setup goes on."

# ### Configuring Nextcloud

# With NEXTCLOUD_SHARE_SCOPE=domain (the default, see tools/nextcloud-share-scope.sh)
# user_external puts each new user into a group named after their mail domain at the
# first login: the 6th argument of the IMAP backend (groupDomain). "all" keeps upstream's
# behaviour without these groups.
if [ "${NEXTCLOUD_SHARE_SCOPE:-domain}" = all ]; then
	NC_GROUP_DOMAIN=false
else
	NC_GROUP_DOMAIN=true
fi

# Setup Nextcloud if the Nextcloud database does not yet exist. Running setup when
# the database does exist wipes the database and user data.
if [ ! -f "$STORAGE_ROOT/owncloud/owncloud.db" ]; then
	# Create user data directory
	mkdir -p "$STORAGE_ROOT/owncloud"

	# Create an initial configuration file. Both files below are written with
	# tools/write_conf.py, which does not follow a symbolic link in a
	# directory of www-data's: this branch also runs on an existing box whose
	# owncloud.db is gone (B147).
	instanceid=oc$(echo "$PRIMARY_HOSTNAME" | sha1sum | fold -w 10 | head -n 1)
	tools/write_conf.py "$STORAGE_ROOT/owncloud/config.php" <<EOF;
<?php
\$CONFIG = array (
  'datadirectory' => '$STORAGE_ROOT/owncloud',

  'instanceid' => '$instanceid',

  'forcessl' => true, # if unset/false, Nextcloud sends a HSTS=0 header, which conflicts with nginx config

  'overwritewebroot' => '/cloud',
  'overwrite.cli.url' => '/cloud',
  'user_backends' => array(
    array(
      'class' => '\OCA\UserExternal\IMAP',
      'arguments' => array(
        '127.0.0.1', 143, null, null, false, $NC_GROUP_DOMAIN
       ),
    ),
  ),
  'memcache.local' => '\OC\Memcache\APCu',
);
?>
EOF

	# Create an auto-configuration file to fill in database settings
	# when the install script is run. Make an administrator account
	# here or else the install can't finish.
	adminpassword=$(dd if=/dev/urandom bs=1 count=40 2>/dev/null | sha1sum | fold -w 30 | head -n 1)
	tools/write_conf.py /usr/local/lib/owncloud/config/autoconfig.php 640 <<EOF;
<?php
\$AUTOCONFIG = array (
  # storage/database
  'directory' => '$STORAGE_ROOT/owncloud',
  'dbtype' => 'sqlite3',

  # create an administrator account with a random password so that
  # the user does not have to enter anything on first load of Nextcloud
  'adminlogin'    => 'root',
  'adminpass'     => '$adminpassword',
);
?>
EOF

	# Set permissions
	chown -R www-data:www-data "$STORAGE_ROOT/owncloud" /usr/local/lib/owncloud

	# Execute Nextcloud's setup step, which creates the Nextcloud sqlite database.
	# It also wipes it if it exists. And it updates config.php with database
	# settings and deletes the autoconfig.php file.
	(cd /usr/local/lib/owncloud || exit; sudo -u www-data php"$PHP_VER" /usr/local/lib/owncloud/index.php;)
fi

# Update config.php.
# * trusted_domains is reset to localhost by autoconfig starting with ownCloud 8.1.1,
#   so set it here. It also can change if the box's PRIMARY_HOSTNAME changes, so
#   this will make sure it has the right value.
# * Some settings weren't included in previous versions of Mail-in-a-Box.
# * We need to set the timezone to the system timezone to allow fail2ban to ban
#   users within the proper timeframe
# * We need to set the logdateformat to something that will work correctly with fail2ban
# * mail_domain' needs to be set every time we run the setup. Making sure we are setting
#   the correct domain name if the domain is being change from the previous setup.
# * trusted_proxies gets 127.0.0.1 (proxies an administrator added stay), and
#   forwarded_for_headers is X-Forwarded-For only (Nextcloud's default): the
#   proxy of /caldav, /carddav and /webdav (conf/nginx-primaryonly.conf)
#   connects from 127.0.0.1 and passes the client's address in that header.
#   Without it Nextcloud saw every client of these paths as 127.0.0.1, which
#   is on its brute-force bypass list (B121, see below). Another header in
#   that list would let a client name its own address through the proxy.
#   nginx passes X-Forwarded-For to Nextcloud's PHP only from that proxy,
#   which proves itself with a secret header (setup/web.sh), so another
#   process on the box cannot name an address from 127.0.0.1 (B213).
# Use PHP to read the settings file, modify it, and write out the new settings array.
# This runs as www-data, which owns config.php and its directory, and replaces the
# file atomically (a new file in the same directory, renamed over it). Up to rc7
# root wrote it to a file of its own (mode 0600) in /tmp, moved that over
# config.php and gave it to www-data only afterwards: a request in between found
# config.php unreadable, and Nextcloud failed it (Z-Push's login to CardDAV during
# an update, which made a phone's FolderSync get HTTP 401; B124).
TIMEZONE=$(timedatectl show -p Timezone --value)
sudo -u www-data php"$PHP_VER" <<EOF
<?php
\$path = '$STORAGE_ROOT/owncloud/config.php';
if ((include \$path) === false || !isset(\$CONFIG) || !is_array(\$CONFIG)) {
  fwrite(STDERR, "Nextcloud: www-data cannot read \$path.\n");
  exit(1);
}

\$CONFIG['config_is_read_only'] = false;
\$CONFIG['appstoreenabled'] = false; # https://discourse.mailinabox.email/t/problems-with-z-push-and-nextcloud-likely-after-package-updates-today/16460/21

\$CONFIG['trusted_domains'] = array('$PRIMARY_HOSTNAME');

\$proxies = (isset(\$CONFIG['trusted_proxies']) && is_array(\$CONFIG['trusted_proxies'])) ? array_values(\$CONFIG['trusted_proxies']) : array();
if (!in_array('127.0.0.1', \$proxies, true)) { \$proxies[] = '127.0.0.1'; }
\$CONFIG['trusted_proxies'] = \$proxies;
\$CONFIG['forwarded_for_headers'] = array('HTTP_X_FORWARDED_FOR');

\$CONFIG['memcache.local'] = '\OC\Memcache\APCu';
\$CONFIG['overwrite.cli.url'] = 'https://${PRIMARY_HOSTNAME}/cloud';

\$CONFIG['logtimezone'] = '$TIMEZONE';
\$CONFIG['logdateformat'] = 'Y-m-d H:i:s';

\$CONFIG['user_backends'] = array(
  array(
    'class' => '\OCA\UserExternal\IMAP',
    'arguments' => array(
      '127.0.0.1', 143, null, null, false, $NC_GROUP_DOMAIN
    ),
  ),
);

\$CONFIG['mail_domain'] = '$PRIMARY_HOSTNAME';
\$CONFIG['mail_from_address'] = 'administrator'; # just the local part, matches the required administrator alias on mail_domain/$PRIMARY_HOSTNAME
\$CONFIG['mail_smtpmode'] = 'sendmail';
\$CONFIG['mail_smtpauth'] = true; # if smtpmode is smtp
\$CONFIG['mail_smtphost'] = '127.0.0.1'; # if smtpmode is smtp
\$CONFIG['mail_smtpport'] = '587'; # if smtpmode is smtp
\$CONFIG['mail_smtpsecure'] = ''; # if smtpmode is smtp, must be empty string
\$CONFIG['mail_smtpname'] = ''; # if smtpmode is smtp, set this to a mail user
\$CONFIG['mail_smtppassword'] = ''; # if smtpmode is smtp, set this to the user's password

\$tmp = tempnam(dirname(\$path), '.config.php.');
if (\$tmp === false || dirname(\$tmp) !== dirname(\$path)
    || file_put_contents(\$tmp, "<?php\n\\\$CONFIG = " . var_export(\$CONFIG, true) . ";\n") === false
    || !rename(\$tmp, \$path)) {
  if (\$tmp !== false) { @unlink(\$tmp); }
  fwrite(STDERR, "Nextcloud: could not write \$path.\n");
  exit(1);
}
?>
EOF

# Enable/disable apps. Note that this must be done after the Nextcloud setup.
# The firstrunwizard gave Josh all sorts of problems, so disabling that.
# user_external is what allows Nextcloud to use IMAP for login. The contacts
# and calendar apps are the extensions we really care about here.
hide_output sudo -u www-data php"$PHP_VER" /usr/local/lib/owncloud/console.php app:disable firstrunwizard
hide_output sudo -u www-data php"$PHP_VER" /usr/local/lib/owncloud/console.php app:enable user_external
hide_output sudo -u www-data php"$PHP_VER" /usr/local/lib/owncloud/console.php app:enable contacts
hide_output sudo -u www-data php"$PHP_VER" /usr/local/lib/owncloud/console.php app:enable calendar

# When upgrading, run the upgrade script again now that apps are enabled. It seems like
# the first upgrade at the top won't work because apps may be disabled during upgrade?
# This also clears a maintenance mode left over from an earlier failed run (see NextcloudUpgrade).
NextcloudUpgrade php"$PHP_VER"

# Disable default apps that we don't support
sudo -u www-data \
	php"$PHP_VER" /usr/local/lib/owncloud/occ app:disable photos dashboard activity \
	| (grep -v "No such app enabled" || /bin/true)

# Set PHP FPM values to support large file uploads
# (semicolon is the comment character in this file, hashes produce deprecation warnings)
tools/editconf.py /etc/php/"$PHP_VER"/fpm/php.ini -c ';' \
	upload_max_filesize=16G \
	post_max_size=16G \
	output_buffering=16384 \
	memory_limit=512M \
	max_execution_time=600 \
	short_open_tag=On

# Set Nextcloud recommended opcache settings
# PHP 8.5 has opcache built in, so there is no shared mods-available/opcache.ini that both
# SAPIs read (as there was up to 8.4). Set the values in the CLI and the FPM php.ini.
tools/editconf.py /etc/php/"$PHP_VER"/cli/php.ini -c ';' \
	opcache.enable=1 \
	opcache.enable_cli=1 \
	opcache.interned_strings_buffer=8 \
	opcache.max_accelerated_files=10000 \
	opcache.memory_consumption=128 \
	opcache.save_comments=1 \
	opcache.revalidate_freq=1
tools/editconf.py /etc/php/"$PHP_VER"/fpm/php.ini -c ';' \
	opcache.enable=1 \
	opcache.interned_strings_buffer=8 \
	opcache.max_accelerated_files=10000 \
	opcache.memory_consumption=128 \
	opcache.save_comments=1 \
	opcache.revalidate_freq=1

# Migrate users_external data from <0.6.0 to version 3.0.0
# (see https://github.com/nextcloud/user_external).
# This version was probably in use in Mail-in-a-Box v0.41 (February 26, 2019) and earlier.
# We moved to v0.6.3 in 193763f8. Ignore errors - maybe there are duplicated users with the
# correct backend already.
# As www-data, which owns the database and its directory, not as root by path (B147).
# With a busy timeout: Nextcloud's cron job or a CalDAV/CardDAV client may hold
# the write lock, and without one sqlite3 gave up at once ("database is
# locked", B189).
sudo -u www-data sqlite3 -cmd ".timeout 60000" "$STORAGE_ROOT/owncloud/owncloud.db" "UPDATE oc_users_external SET backend='127.0.0.1';" || /bin/true

# Set up a general cron job for Nextcloud.
# Also add another job for Calendar updates, per advice in the Nextcloud docs
# https://docs.nextcloud.com/server/24/admin_manual/groupware/calendar.html#background-jobs
# Output of the jobs goes to root (the administrator, see setup/system.sh), not to
# www-data, which has no mailbox.
cat > /etc/cron.d/mailinabox-nextcloud << EOF;
#!/bin/bash
# Mail-in-a-Box
MAILTO=root
*/5 * * * *	www-data	php$PHP_VER -f /usr/local/lib/owncloud/cron.php
*/5 * * * *	www-data	php$PHP_VER -f /usr/local/lib/owncloud/occ dav:send-event-reminders
EOF
if [ "${NEXTCLOUD_SHARE_SCOPE:-domain}" != all ]; then
	# Puts new users, new domains and new admins into the domain groups (see below).
	# Every 5 minutes, because the admins do not see a new domain until then.
	echo "*/5 * * * *	root	(cd $PWD && PHP_VER=$PHP_VER tools/nextcloud-share-scope.sh --cron)" >> /etc/cron.d/mailinabox-nextcloud
fi
chmod +x /etc/cron.d/mailinabox-nextcloud

# We also need to change the sending mode from background-job to occ.
# Or else the reminders will just be sent as soon as possible when the background jobs run.
hide_output sudo -u www-data php"$PHP_VER" -f /usr/local/lib/owncloud/occ config:app:set dav sendEventRemindersMode --value occ

# No example contact in the address book of new users. Nextcloud stores it
# under the name "default", without the ".vcf" that Z-Push's CardDAV backend
# adds to every contact it fetches, so ActiveSync could not sync the address
# book (the Sync request failed with a PHP error, B99).
hide_output sudo -u www-data php"$PHP_VER" -f /usr/local/lib/owncloud/occ config:app:set dav enableDefaultContact --value false --type boolean

# Nextcloud's brute-force protection must not throttle the box's own services
# (B121). Z-Push syncs every ActiveSync user's calendars and contacts through
# https://127.0.0.1/caldav and /carddav, with the user's password; Nextcloud
# checks each of these logins against Dovecot (user_external). While Dovecot
# restarts, these logins fail, and Nextcloud counted them as failed logins of
# 127.0.0.1: after a dozen it answered every CalDAV request of every user with
# "TooManyRequests" for half an hour, and delayed them by 25 s after that.
#
# So 127.0.0.1/32 goes on the bypass list (the "whitelist_N" keys of the app
# config "bruteForce", which Nextcloud's core reads, the same keys as
# Administration > Security; that app need not be enabled). ::1 does not:
# no service of the box calls Nextcloud over it. Why this is safe:
# * Only processes on the box itself appear as 127.0.0.1. nginx gives PHP the
#   address of the TCP connection (REMOTE_ADDR, no real_ip module). The one
#   path that reaches Nextcloud through a connection of the box itself, the
#   proxy of /caldav, /carddav and /webdav in conf/nginx-primaryonly.conf,
#   passes the client's address in X-Forwarded-For, which Nextcloud takes
#   from 127.0.0.1 only (trusted_proxies, set above), and nginx passes it to
#   PHP only from that proxy (B213): a client on the Internet keeps its own
#   address there, the throttle and the miab-owncloud jail. A proxy of an
#   administrator's own (www/custom.yaml) to the box's own /cloud is seen as
#   127.0.0.1 since B213, and so is neither throttled nor banned, and
#   Dovecot answers its IMAP logins at once (B126; README-fork.md); one that
#   runs on another host and connects to the box's public address is not
#   127.0.0.1 at all.
# * Z-Push checks each password against Dovecot (IMAP) before it calls
#   Nextcloud, so Nextcloud's throttle of 127.0.0.1 never slowed down a
#   password guesser there; it only stopped the sync of everyone. A local
#   account that wanted to guess passwords could ask Dovecot on
#   127.0.0.1:143 directly, and fail2ban ignores 127.0.0.1 anyway.
# Nothing is added when Nextcloud already bypasses 127.0.0.1 (an entry of an
# administrator that covers it); Nextcloud itself answers that ("occ
# security:bruteforce:attempts", which parses the list as the throttle does).
# Entries an administrator made are kept. Before the address is added, its
# old attempts are reset (afterwards Nextcloud ignores them, and a reset of a
# listed address does nothing), so a box that was throttled gets going again.
nextcloud_bruteforce_loopback() {
	local occ=(sudo -u www-data php"$PHP_VER" /usr/local/lib/owncloud/occ) list key
	# 0: bypass-listed, 1: not, 2: no answer
	nc_bypasses_loopback() {
		"${occ[@]}" security:bruteforce:attempts 127.0.0.1 --output=json 2> /dev/null | python3 -I -c '
import json, sys
try:
    j = json.loads(sys.stdin.read().strip().splitlines()[-1])
except (ValueError, IndexError):
    sys.exit(2)
sys.exit(0 if j.get("bypass-listed") is True else 1)'
	}
	local rc=0
	nc_bypasses_loopback || rc=$?
	if [ "$rc" = 0 ]; then
		return 0
	elif [ "$rc" != 1 ]; then
		echo "Nextcloud: could not read the brute-force state of 127.0.0.1 (occ security:bruteforce:attempts)." >&2
		return 0
	fi
	if ! list=$("${occ[@]}" config:list bruteForce 2> /dev/null); then
		echo "Nextcloud: could not read the brute-force bypass list (occ config:list bruteForce)." >&2
		return 0
	fi
	# The key after the highest whitelist_N in use.
	key=$(python3 -I -c '
import json, sys
keys = json.loads(sys.stdin.read() or "{}").get("apps", {}).get("bruteForce") or {}
used = [int(k[10:]) for k in (keys if isinstance(keys, dict) else {}) if k.startswith("whitelist_") and k[10:].isdigit()]
print("whitelist_%d" % (max(used + [0]) + 1))' <<< "$list") || { echo "Nextcloud: could not parse the brute-force bypass list." >&2; return 0; }
	hide_output "${occ[@]}" security:bruteforce:reset 127.0.0.1
	hide_output "${occ[@]}" config:app:set bruteForce "$key" --value 127.0.0.1/32 --type string
	if nc_bypasses_loopback; then
		echo "Nextcloud: 127.0.0.1 is now on the brute-force bypass list (the box's own services)."
	else
		echo "Nextcloud: 127.0.0.1 is still not on the brute-force bypass list ($key); see Administration > Security." >&2
	fi
	return 0
}
nextcloud_bruteforce_loopback

# Sharing within the own mail domain (NEXTCLOUD_SHARE_SCOPE=domain, the default):
# users only see and share with the accounts of their mail domain, members of the
# group "admin" with everyone. The script sets the sharing options and puts all
# existing users into their domain group, not only those who log in from now on.
# With NEXTCLOUD_SHARE_SCOPE=all it removes the options again.
PHP_VER=$PHP_VER tools/nextcloud-share-scope.sh

# The fork's favicon (branding/favicon.ico, see branding/README.md), set through
# the theming app as if uploaded under Administration > Theming. Only the
# favicon: the name, logo, colours and background stay as they are. A favicon
# that the administrator uploaded is kept: setup sets it only when there is
# none, or when it is the fork's (the one setup set before, whose SHA-256 is
# kept in the app setting mailinabox/favicon_sha256, or the current
# branding/favicon.ico). FAVICON=off in /etc/mailinabox.conf removes the fork's
# favicon again. A failure here only gives a warning: setup goes on.
nextcloud_favicon() {
	local occ=(sudo -u www-data php"$PHP_VER" /usr/local/lib/owncloud/occ) mime file have mine ours tmp rc=0
	if [ "$("${occ[@]}" config:app:get theming enabled 2> /dev/null || true)" != yes ]; then return 0; fi
	mime=$("${occ[@]}" config:app:get theming faviconMime 2> /dev/null || true)
	file="$("${occ[@]}" config:system:get datadirectory 2> /dev/null || true)/appdata_$("${occ[@]}" config:system:get instanceid 2> /dev/null || true)/theming/global/images/favicon"
	have=
	if [ -n "$mime" ] && [ -f "$file" ]; then have=$(sha256sum < "$file" | cut -d' ' -f1); fi
	mine=$("${occ[@]}" config:app:get mailinabox favicon_sha256 2> /dev/null || true)
	ours=$(sha256sum < branding/favicon.ico | cut -d' ' -f1)
	if [ -n "$mime" ] && [ "$have" != "$ours" ] && { [ -z "$mine" ] || [ "$have" != "$mine" ]; }; then
		echo "Nextcloud: a favicon was uploaded under Administration > Theming, so it is kept."
		return 0
	fi
	if [ "${FAVICON:-on}" = off ]; then
		if [ -n "$mime" ]; then
			if "${occ[@]}" theming:config favicon --reset > /dev/null 2>&1; then
				echo "Nextcloud: removed the fork's favicon (FAVICON=off)."
			else
				echo "Nextcloud: could not remove the fork's favicon (FAVICON=off)." >&2
				return 0
			fi
		fi
		"${occ[@]}" config:app:delete mailinabox favicon_sha256 > /dev/null 2>&1 || true
		return 0
	fi
	if [ -z "$mime" ] || [ "$have" != "$ours" ]; then
		# occ runs as www-data, which cannot read the setup directory.
		# A directory of root's own (mode 0711: www-data may open the file in it,
		# nobody else may add, replace or list entries), not a file name in /tmp.
		tmp=$(mktemp -d)
		chmod 711 "$tmp"
		install -m 644 branding/favicon.ico "$tmp/favicon.ico"
		"${occ[@]}" theming:config favicon "$tmp/favicon.ico" > /dev/null 2>&1 || rc=$?
		rm -rf "$tmp"
		if [ "$rc" != 0 ]; then
			echo "Nextcloud: could not set the fork's favicon (occ theming:config, exit code $rc)." >&2
			return 0
		fi
	fi
	if [ "$mine" != "$ours" ]; then
		"${occ[@]}" config:app:set mailinabox favicon_sha256 --value "$ours" > /dev/null 2>&1 \
			|| echo "Nextcloud: could not record the fork's favicon (occ config:app:set)." >&2
	fi
	return 0
}
nextcloud_favicon

# Now set the config to read-only.
# Do this only at the very bottom when no further occ commands are needed.
# As www-data, which owns the file and its directory (sed -i replaces it atomically).
sudo -u www-data sed -i'' "s/'config_is_read_only'\s*=>\s*false/'config_is_read_only' => true/" "$STORAGE_ROOT/owncloud/config.php"

# Rotate the nextcloud.log file
cat > /etc/logrotate.d/nextcloud <<EOF
# Nextcloud logs
$STORAGE_ROOT/owncloud/nextcloud.log {
		size 10M
		create 640 www-data www-data
		rotate 30
		copytruncate
		missingok
		compress
}
EOF

# There's nothing much of interest that a user could do as an admin for Nextcloud,
# and there's a lot they could mess up, so we don't make any users admins of Nextcloud.
# But if we wanted to, we would do this:
# ```
# for user in $(management/cli.py user admins); do
#	 sqlite3 $STORAGE_ROOT/owncloud/owncloud.db "INSERT OR IGNORE INTO oc_group_user VALUES ('admin', '$user')"
# done
# ```

# Cleanup Legacy PHP Version, and the libraries that came with it
echo "Cleaning up legacy php version"
apt_get_quiet purge "php${PHP_LEGACY_VER}*"
rm -rf /etc/php/"$PHP_LEGACY_VER"
sury_packages_to_ubuntu

# Enable PHP modules and restart PHP.
restart_php_fpm
