#!/bin/sh
# Install or upgrade mailhub as a systemd service on Debian/Ubuntu. Run as root.
# Settings and mail in /var/lib/mailhub are kept.
set -eu
src=$(cd "$(dirname "$0")/.." && pwd)
umask 022

id mailhub >/dev/null 2>&1 || useradd --system --home-dir /var/lib/mailhub --shell /usr/sbin/nologin mailhub
[ -x /opt/mailhub/bin/pip ] || python3 -m venv /opt/mailhub
# Build from a copy: pip leaves root-owned files behind, and old ones would end up in the next upgrade.
build=$(mktemp -d)
trap 'rm -rf "$build"' EXIT
cp -R "$src/pyproject.toml" "$src/mailhub" "$build/"
/opt/mailhub/bin/pip install --quiet --disable-pip-version-check "$build"
# Again without dependencies: the version number does not change with every edit of the source.
/opt/mailhub/bin/pip install --quiet --disable-pip-version-check --force-reinstall --no-deps "$build"

install -d -m 700 -o mailhub -g mailhub /var/lib/mailhub
install -m 755 "$src/deploy/mailhub-cli" /usr/local/bin/mailhub
install -m 644 "$src/deploy/mailhub.service" /etc/systemd/system/mailhub.service
systemctl daemon-reload
systemctl enable --quiet mailhub
systemctl restart mailhub
echo "mailhub is running on http://127.0.0.1:8765/"
echo "First installation: run 'mailhub reset-password' to get the login password."
