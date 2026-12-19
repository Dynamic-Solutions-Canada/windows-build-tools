#!/usr/bin/env bash
# Choose which desktop the `linux` VM signs in to, and restart its sign-in screen so it takes effect.
# Open apps in the VM close. From the repo root, with the tunnel open:
#   vm/linux/desktop.sh gnome|kde
set -euo pipefail

case "${1:-}" in
    gnome) session=ubuntu ;;
    kde) session=plasma ;;
    *) echo "usage: vm/linux/desktop.sh gnome|kde" >&2; exit 2 ;;
esac

# AccountsService holds each user's last chosen session, which automatic sign-in follows.
ssh linux "set -e
test -e /usr/share/wayland-sessions/$session.desktop
printf '[User]\nSession=$session\nSystemAccount=false\n' | sudo tee /var/lib/AccountsService/users/\$USER >/dev/null
sudo systemctl restart accounts-daemon
sudo systemctl restart gdm3"
echo "desktop.sh: linux is signing in to $1"
