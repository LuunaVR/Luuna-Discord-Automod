#!/bin/sh
# Installs Luuna Discord AutoMod for the current user. Nothing here needs root.
#
# Usage: install.sh RELEASE.tar.gz RELEASE.tar.gz.sig SIGNING_PUBLIC_KEY
#
# It creates ~/luuna-discord-automod, installs the updater and launcher, trusts the
# given public key (from outside the archive, never from inside it), prepares the release
# in its own virtual environment, and installs the systemd user units. It does NOT start
# the service. Create config/env first, then start it deliberately.
set -eu

archive="$1"; signature="$2"; pubkey="$3"
root="$HOME/luuna-discord-automod"
here="$(cd "$(dirname "$0")" && pwd)"

umask 077
mkdir -p "$root"/bin "$root"/config "$root"/data "$root"/releases "$root"/state "$root"/updater "$root"/venvs
mkdir -p "$HOME/.config/systemd/user"

# The updater and launcher live outside the releases they manage.
install -m 0755 "$here/updater/automod_updater.py" "$root/updater/automod_updater.py"
install -m 0755 "$here/bin/run.sh" "$root/bin/run.sh"

# Trust only the key supplied here. The identity and namespace must match what releases are signed with.
printf 'release namespaces="luuna-discord-automod" %s\n' "$(cat "$pubkey")" > "$root/config/allowed_signers"
chmod 600 "$root/config/allowed_signers"

cat > "$root/config/updater.json" <<EOF
{
  "root": "$root",
  "repo": "owner/repository",
  "token_file": "$root/config/github-token",
  "allowed_signers": "$root/config/allowed_signers",
  "signer_identity": "release",
  "service": "luuna-discord-automod.service"
}
EOF
chmod 600 "$root/config/updater.json"

python3 "$root/updater/automod_updater.py" --bootstrap "$archive" "$signature" "$root/config/updater.json"

for unit in luuna-discord-automod.service luuna-discord-automod-update.service luuna-discord-automod-update.timer; do
    install -m 0644 "$here/systemd/$unit" "$HOME/.config/systemd/user/$unit"
done
systemctl --user daemon-reload

echo "Installed. Next: create $root/config/env (see deploy/config/env.example), then:"
echo "  systemctl --user enable --now luuna-discord-automod.service"
echo "Automatic updates also need $root/config/github-token and the repository name in updater.json,"
echo "then: systemctl --user enable --now luuna-discord-automod-update.timer"
