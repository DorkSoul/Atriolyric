#!/usr/bin/env bash
_CS_DEFAULT_URL="https://raw.githubusercontent.com/DorkSoul/atriolyric/master/proxmox"
_cs_boot="${COMMUNITY_SCRIPTS_CORE_DIR:-$(dirname "${BASH_SOURCE[0]}")/../../core}/core/build.func"
source "$_cs_boot" 2>/dev/null || source <(curl -fsSL "${COMMUNITY_SCRIPTS_CORE_URL:-https://raw.githubusercontent.com/community-scripts/core/main}/core/build.func")

# Run on a Proxmox VE host: creates a Debian LXC with Atriolyric in it, using
# the community-scripts engine (https://github.com/community-scripts/core).
# Run `update` inside the container to update Atriolyric.
# Source: https://github.com/DorkSoul/atriolyric

APP="Atriolyric"
var_tags="${var_tags:-music;media}"
var_cpu="${var_cpu:-2}"
var_ram="${var_ram:-2048}"
var_disk="${var_disk:-8}"
var_os="${var_os:-debian}"
var_version="${var_version:-13}"
#var_arm64="${var_arm64:-no}" # unset: arm64 hosts are asked whether to try it
var_unprivileged="${var_unprivileged:-1}"
var_gpu="${var_gpu:-yes}"

header_info "$APP"
variables
color
catch_errors

function update_script() {
  header_info
  check_container_storage
  check_container_resources

  if [[ ! -d /opt/atriolyric ]]; then
    msg_error "No ${APP} Installation Found!"
    # The engine takes this path on any system without pveversion, so a first
    # install run inside a container or VM ends here, not on the create path.
    msg_custom "ℹ️" "${YW}" "To install ${APP}, run this script in the Proxmox host's shell (your node → Shell), not inside a container or VM"
    exit
  fi

  if check_for_gh_release "atriolyric" "DorkSoul/atriolyric"; then
    msg_info "Stopping Atriolyric"
    systemctl stop atriolyric
    msg_ok "Stopped Atriolyric"

    CLEAN_INSTALL=1 fetch_and_deploy_gh_release "atriolyric" "DorkSoul/atriolyric" "prebuild" "latest" "/opt/atriolyric" "atriolyric-*.tar.gz"
    PYTHON_VERSION="3.12" UV_PROJECT_DIR="/opt/atriolyric/server" setup_uv

    msg_info "Updating Python Environment"
    cd /opt/atriolyric/server
    $STD uv sync --locked --no-dev --no-install-project
    msg_ok "Updated Python Environment"

    msg_info "Starting Atriolyric"
    systemctl start atriolyric
    msg_ok "Started Atriolyric"
    msg_ok "Updated successfully!"
  fi
  exit
}

start
# The engine's GPU menu lists every GPU on the host; Atriolyric encodes video
# with VAAPI only, so an NVIDIA card does nothing for it.
if [[ "${var_gpu:-no}" == "yes" ]] && compgen -G "/dev/nvidia[0-9]*" >/dev/null; then
  msg_custom "ℹ️" "${YW}" "GPU: ${APP} uses Intel or AMD graphics for video (VAAPI). NVIDIA is not used, so if asked, pick INTEL or AMD"
fi
build_container
description

# The server logs a one-time setup code at start; show it here so nobody has
# to dig through the log. A new code is issued on every restart until the
# admin account exists.
SETUP_CODE=""
for _ in $(seq 1 30); do
  SETUP_CODE=$(pct exec "$CTID" -- journalctl -u atriolyric --no-pager -o cat 2>/dev/null |
    grep -o 'admin account: [A-Za-z0-9_-]*' | tail -n 1 | sed 's/^admin account: //') || true
  [[ -n "$SETUP_CODE" ]] && break
  sleep 2
done

msg_ok "Completed Successfully!\n"
echo -e "${CREATING}${GN}${APP} setup has been successfully initialized!${CL}"
echo -e "${INFO}${YW}Access it using the following URL:${CL}"
echo -e "${GATEWAY}${BGN}http://${IP}:8000${CL}"
if [[ -n "$SETUP_CODE" ]]; then
  echo -e "${INFO}${YW}Setup code for the admin account:${CL} ${BGN}${SETUP_CODE}${CL}"
  echo -e "${INFO}${YW}A restart makes a new code. Get the current one with:${CL}"
else
  echo -e "${INFO}${YW}Get the setup code for the admin account with:${CL}"
fi
echo -e "${TAB}pct exec ${CTID} -- sh -c 'journalctl -u atriolyric --no-pager | grep \"setup code\" | tail -1'"
