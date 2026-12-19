#!/usr/bin/env bash
# Turn the `linux` VM (an Ubuntu 26.04 cloud image on Proxmox) into a desktop test VM: GNOME as Ubuntu
# ships it, KDE Plasma beside it, and automatic sign-in. Safe to re-run. From WSL, with the tunnel open:
#   ssh linux 'bash -s' < vm/linux/guest-setup.sh
# Restart the VM afterwards. Choose the desktop with vm/linux/desktop.sh.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

# Phase 1: the desktops. GDM stays the sign-in screen for both, and the tools after it let a test
# drive and photograph the screen. No apt timers, so an update never holds the lock during a test.
sudo systemctl disable --now apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service 2>/dev/null || true
echo 'gdm3 shared/default-x-display-manager select gdm3' | sudo debconf-set-selections
sudo apt-get update -q
sudo apt-get dist-upgrade -y -q
# Leaves out (trailing dash) the KDE part that copies KDE's icons and fonts into GNOME's settings.
sudo apt-get install -y -q ubuntu-desktop-minimal kde-plasma-desktop kde-config-gtk-style- qemu-guest-agent nftables \
    python3-gi python3-dbus python3-pyatspi python3-evdev libnotify-bin jq
sudo systemctl start qemu-guest-agent
sudo systemctl set-default graphical.target

# Phase 2: sign in by itself, without the welcome tour, a screen lock or a dimmed screen.
sudo tee /etc/gdm3/custom.conf >/dev/null <<CONF
[daemon]
AutomaticLoginEnable=true
AutomaticLogin=$USER
CONF
mkdir -p ~/.config
# Files instead of `systemctl --user mask`, which needs a running user session.
mkdir -p ~/.config/autostart ~/.config/systemd/user
for unit in gnome-initial-setup-first-login gnome-initial-setup-upgrade-login; do
    ln -sf /dev/null ~/.config/systemd/user/$unit.service
done
printf '[Desktop Entry]\nType=Application\nHidden=true\n' > ~/.config/autostart/update-notifier.desktop
sudo mkdir -p /etc/dconf/db/local.d /etc/dconf/profile
printf 'user-db:user\nsystem-db:local\n' | sudo tee /etc/dconf/profile/user >/dev/null
sudo tee /etc/dconf/db/local.d/00-test-vm >/dev/null <<'CONF'
[org/gnome/desktop/session]
idle-delay=uint32 0
[org/gnome/desktop/screensaver]
lock-enabled=false
[org/gnome/settings-daemon/plugins/power]
sleep-inactive-ac-type='nothing'
CONF
sudo dconf update
printf '[Daemon]\nAutolock=false\nLockOnResume=false\n' > ~/.config/kscreenlockerrc
printf '[AC][Display]\nDimDisplayWhenIdle=false\nTurnOffDisplayWhenIdle=false\n[AC][SuspendAndShutdown]\nAutoSuspendAction=0\n' > ~/.config/powerdevilrc
sudo timedatectl set-timezone America/Toronto

# Phase 3: NetworkManager alone runs the network, as on a normal Ubuntu desktop. With the server
# image's systemd-networkd also claiming the card, name lookups stop after a restart.
sudo tee /etc/netplan/90-desktop.yaml >/dev/null <<'CONF'
network:
  version: 2
  renderer: NetworkManager
CONF
sudo chmod 600 /etc/netplan/90-desktop.yaml
sudo systemctl disable systemd-networkd.service systemd-networkd.socket systemd-networkd-wait-online.service
sudo netplan generate

# Phase 4: only the Proxmox host (where the SSH tunnel comes out) may open SSH.
sudo tee /etc/nftables.conf >/dev/null <<'RULES'
#!/usr/sbin/nft -f
table inet tunnel_only
delete table inet tunnel_only
table inet tunnel_only {
    chain input {
        type filter hook input priority filter; policy accept;
        iifname "lo" accept
        meta nfproto ipv4 ip saddr != 10.77.0.1 tcp dport 22 drop
        meta nfproto ipv6 tcp dport 22 drop
    }
}
RULES
sudo systemctl enable nftables
sudo systemctl restart nftables

ls /usr/share/wayland-sessions
