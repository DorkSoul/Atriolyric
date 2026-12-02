#!/usr/bin/env bash

# Runs inside the new LXC (started by ct/atriolyric.sh): installs Atriolyric
# from the latest release tarball and starts it as the atriolyric service.
# Source: https://github.com/DorkSoul/atriolyric

source /dev/stdin <<<"$FUNCTIONS_FILE_PATH"
color
verb_ip6
catch_errors
setting_up_container
network_check
update_os

msg_info "Installing Dependencies"
$STD apt install -y \
  ffmpeg \
  intel-media-va-driver \
  mesa-va-drivers
msg_ok "Installed Dependencies"

fetch_and_deploy_gh_release "atriolyric" "DorkSoul/atriolyric" "prebuild" "latest" "/opt/atriolyric" "atriolyric-*.tar.gz"
PYTHON_VERSION="3.12" UV_PROJECT_DIR="/opt/atriolyric/server" setup_uv

msg_info "Setting up Python Environment"
cd /opt/atriolyric/server
$STD uv sync --locked --no-dev --no-install-project
msg_ok "Set up Python Environment"

msg_info "Configuring Atriolyric"
mkdir -p /opt/atriolyric_data/tmp
cat <<EOF >/opt/atriolyric.env
ATRIOLYRIC_DATABASE_PATH=/opt/atriolyric_data/atriolyric.db
ATRIOLYRIC_WEB_DIST_PATH=/opt/atriolyric/web/dist
ATRIOLYRIC_ANDROID_APK_PATH=/opt/atriolyric/android/atriolyric.apk
SQLITE_TMPDIR=/opt/atriolyric_data/tmp
PYTHONUNBUFFERED=1
EOF
msg_ok "Configured Atriolyric"

msg_info "Creating Service"
cat <<EOF >/etc/systemd/system/atriolyric.service
[Unit]
Description=Atriolyric
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/atriolyric/server
EnvironmentFile=/opt/atriolyric.env
ExecStart=/opt/atriolyric/server/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --timeout-keep-alive 75 --timeout-graceful-shutdown 20
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl enable -q --now atriolyric
msg_ok "Created Service"

motd_ssh
customize
cleanup_lxc
