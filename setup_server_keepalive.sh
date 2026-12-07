#!/bin/bash
# ==============================================================================
# Prevent Ubuntu server from sleeping/suspending and keep network/services active
# ==============================================================================

echo "==> [KeepAlive] Masking sleep & suspend targets..."
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target 2>/dev/null || true

echo "==> [KeepAlive] Configuring logind to ignore lid close and idle..."
sudo sed -i 's/#\?HandleLidSwitch=.*/HandleLidSwitch=ignore/' /etc/systemd/logind.conf 2>/dev/null || true
sudo sed -i 's/#\?HandleLidSwitchExternalPower=.*/HandleLidSwitchExternalPower=ignore/' /etc/systemd/logind.conf 2>/dev/null || true
sudo sed -i 's/#\?HandleLidSwitchDocked=.*/HandleLidSwitchDocked=ignore/' /etc/systemd/logind.conf 2>/dev/null || true
sudo sed -i 's/#\?IdleAction=.*/IdleAction=ignore/' /etc/systemd/logind.conf 2>/dev/null || true
sudo systemctl restart systemd-logind 2>/dev/null || true

echo "==> [KeepAlive] Disabling GNOME desktop sleep..."
gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type 'nothing' 2>/dev/null || true
gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-battery-type 'nothing' 2>/dev/null || true
gsettings set org.gnome.desktop.session idle-delay 0 2>/dev/null || true

echo "==> [KeepAlive] Disabling WiFi power savings..."
sudo sed -i 's/wifi.powersave = 3/wifi.powersave = 2/' /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf 2>/dev/null || true

echo "==> [KeepAlive] Updating systemd service definitions (unlimited auto-restart & boot startup)..."
CURRENT_DIR=$(pwd)
CURRENT_USER=$(whoami)
if [ -f "web.service" ]; then
    sed -e "s|/home/lessons/yeshiva-recorder|${CURRENT_DIR}|g" -e "s|User=lessons|User=${CURRENT_USER}|g" web.service | sudo tee /etc/systemd/system/web.service >/dev/null 2>&1 || true
fi
if [ -f "recorder.service" ]; then
    sed -e "s|/home/lessons/yeshiva-recorder|${CURRENT_DIR}|g" -e "s|User=lessons|User=${CURRENT_USER}|g" recorder.service | sudo tee /etc/systemd/system/recorder.service >/dev/null 2>&1 || true
fi
sudo systemctl daemon-reload 2>/dev/null || true

echo "==> [KeepAlive] Allowing passwordless USB mount/umount for ${CURRENT_USER} (headless USB auto-ingest)..."
SUDOERS_TMP="/tmp/yeshiva-usb-mount.tmp"
cat <<EOF > "$SUDOERS_TMP"
${CURRENT_USER} ALL=(ALL) NOPASSWD: /usr/bin/mount, /bin/mount, /usr/bin/umount, /bin/umount, /usr/bin/mkdir, /bin/mkdir, /usr/bin/rmdir, /bin/rmdir
EOF
if sudo visudo -cf "$SUDOERS_TMP" >/dev/null 2>&1; then
    sudo mv "$SUDOERS_TMP" /etc/sudoers.d/yeshiva-usb-mount
    sudo chown root:root /etc/sudoers.d/yeshiva-usb-mount
    sudo chmod 440 /etc/sudoers.d/yeshiva-usb-mount
else
    rm -f "$SUDOERS_TMP"
fi

echo "==> [KeepAlive] Ensuring 2GB swap file exists to prevent OOM crashes..."
if [ -z "$(swapon --show 2>/dev/null)" ] && [ ! -f /swapfile ]; then
    sudo fallocate -l 2G /swapfile 2>/dev/null || sudo dd if=/dev/zero of=/swapfile bs=1M count=2048 2>/dev/null || true
    sudo chmod 600 /swapfile 2>/dev/null || true
    sudo mkswap /swapfile 2>/dev/null || true
    sudo swapon /swapfile 2>/dev/null || true
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null 2>&1 || true
fi

echo "==> [KeepAlive] Enabling and starting services on startup..."
sudo systemctl enable web.service 2>/dev/null || true
sudo systemctl enable recorder.service 2>/dev/null || true
sudo systemctl start recorder.service 2>/dev/null || true

echo "==> [KeepAlive] Ensuring Python dependencies (psutil, mammoth) are installed..."
if [ -d "venv" ]; then
    venv/bin/pip install -q psutil mammoth 2>/dev/null || true
elif command -v pip &>/dev/null; then
    pip install -q psutil mammoth 2>/dev/null || true
fi

echo "==> [KeepAlive] Ensuring ffmpeg is installed for audio transcoding..."
if ! command -v ffmpeg &>/dev/null; then
    sudo apt-get update -qq && sudo apt-get install -y -qq ffmpeg 2>/dev/null || true
fi

echo "==> [KeepAlive] Ensuring //mdserver/העלאת שיעורים is mounted..."
if [ -f "/etc/yeshiva_smb.cred" ]; then
    sudo mkdir -p /mnt/yeshiva_upload 2>/dev/null || true
    
    # 1. Detect SMB Server host from existing yeshiva_share or fstab
    SMB_SERVER=$(grep -i "yeshiva_share" /etc/fstab /proc/mounts 2>/dev/null | grep -o '//[^/]*' | head -n 1 | tr -d '/')
    if [ -z "$SMB_SERVER" ]; then
        SMB_SERVER="mdserver"
    fi
    echo "==> [KeepAlive] Detected SMB Server host: $SMB_SERVER"
    
    # 2. Update /etc/fstab with valid CIFS soft mount & echo_interval (NEVER NFS-only timeo=)
    CIFS_BASE_OPTS="credentials=/etc/yeshiva_smb.cred,iocharset=utf8,file_mode=0777,dir_mode=0777,vers=3.0,soft,echo_interval=10,noperm,_netdev,nofail,x-systemd.automount,x-systemd.mount-timeout=10"
    sudo sed -i '/yeshiva_upload/d' /etc/fstab 2>/dev/null || true
    echo "//$SMB_SERVER/העלאת\040שיעורים /mnt/yeshiva_upload cifs ${CIFS_BASE_OPTS} 0 0" | sudo tee -a /etc/fstab >/dev/null 2>&1 || true

    # Repair existing yeshiva_share entry: strip invalid CIFS 'timeo=...' and ensure soft,echo_interval=10
    if grep -q "yeshiva_share" /etc/fstab 2>/dev/null; then
        sudo sed -i -E '/yeshiva_share/ s/,timeo=[0-9]+//g' /etc/fstab 2>/dev/null || true
        sudo sed -i -E '/yeshiva_share/ s/,soft(,echo_interval=[0-9]+)?//g' /etc/fstab 2>/dev/null || true
        sudo sed -i '/yeshiva_share/ s/,vers=3.0,/,vers=3.0,soft,echo_interval=10,/' /etc/fstab 2>/dev/null || true
    fi
    sudo systemctl daemon-reload 2>/dev/null || true
    sudo systemctl reset-failed mnt-yeshiva_share.mount mnt-yeshiva_upload.mount 2>/dev/null || true

    # 3. Ensure both CIFS shares are actually mounted (findmnt -t cifs ignores autofs wrappers)
    for MNT in /mnt/yeshiva_share /mnt/yeshiva_upload; do
        if ! findmnt -n -t cifs "$MNT" >/dev/null 2>&1; then
            echo "==> [KeepAlive] Mounting $MNT..."
            sudo mount "$MNT" 2>/dev/null || timeout 10 ls "$MNT" >/dev/null 2>&1 || true
        fi
    done

    if findmnt -n -t cifs /mnt/yeshiva_share >/dev/null 2>&1; then
        echo "==> [KeepAlive] SUCCESS: /mnt/yeshiva_share is mounted via CIFS!"
    else
        echo "==> [KeepAlive] WARNING: /mnt/yeshiva_share CIFS mount is not active yet."
    fi

    if findmnt -n -t cifs /mnt/yeshiva_upload >/dev/null 2>&1; then
        FILE_COUNT=$(ls -1 "/mnt/yeshiva_upload" 2>/dev/null | wc -l)
        echo "==> [KeepAlive] SUCCESS: /mnt/yeshiva_upload is mounted via CIFS! Found $FILE_COUNT items."
    else
        echo "==> [KeepAlive] Note: /mnt/yeshiva_upload direct CIFS mount not active yet, checking subfolder fallback..."
    fi
fi

echo "==> [KeepAlive] Keep-alive setup complete!"
