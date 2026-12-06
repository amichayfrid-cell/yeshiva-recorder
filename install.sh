#!/bin/bash
set -e

echo "==================================================="
echo "  התקנת מערכת מיון שיעורי תורה (Ubuntu / Linux)  "
echo "==================================================="

# Determine real user running the script
REAL_USER=${SUDO_USER:-$(whoami)}
CURRENT_DIR=$(pwd)

# 1. Update system & install dependencies
echo ""
echo "[1/3] התקנת חבילות מערכת (ffmpeg, python3, pip, venv, git, curl, cifs-utils)..."
sudo apt update
sudo apt install -y ffmpeg python3-pip python3-venv git curl cifs-utils

# 2. Setup Virtual Environment & install python dependencies
echo ""
echo "[2/3] הגדרת סביבת Python והתקנת ספריות..."
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# Fix permissions if run with sudo
chown -R "${REAL_USER}:${REAL_USER}" venv || true

# 3. Setup Systemd Services (recorder.service & web.service)
echo ""
echo "[3/3] הגדרת שירותי רקע אוטומטיים (recorder.service, web.service)..."

cat << EOF > recorder.service
[Unit]
Description=Yeshiva Audio Recorder Auto USB Ingestion & Watcher Service
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=${REAL_USER}
WorkingDirectory=${CURRENT_DIR}
ExecStart=${CURRENT_DIR}/venv/bin/python main.py
Restart=always
RestartSec=3
TimeoutStopSec=10
StandardOutput=journal
StandardError=journal
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

cat << EOF > web.service
[Unit]
Description=Yeshiva Audio Recorder Web Management Dashboard
After=network.target network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=${REAL_USER}
WorkingDirectory=${CURRENT_DIR}
ExecStart=${CURRENT_DIR}/venv/bin/uvicorn web.server:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=3
TimeoutStopSec=10
StandardOutput=journal
StandardError=journal
Environment=PYTHONUNBUFFERED=1
Environment=ADMIN_PASSWORD=Audio8

[Install]
WantedBy=multi-user.target
EOF

chown "${REAL_USER}:${REAL_USER}" recorder.service web.service || true

sudo cp recorder.service /etc/systemd/system/recorder.service
sudo cp web.service /etc/systemd/system/web.service
sudo systemctl daemon-reload
sudo systemctl enable recorder.service web.service
sudo systemctl restart recorder.service web.service

echo ""
echo "==================================================="
echo "  ✓ ההתקנה הושלמה בהצלחה!"
echo "  - לבדיקת סטטוס השירותים: sudo systemctl status recorder.service web.service"
echo "  - לצפייה בלוגים חיים: journalctl -u recorder.service -u web.service -f"
echo "  - ממשק הניהול זמין בפורט 8000 (http://localhost:8000)"
echo "==================================================="
