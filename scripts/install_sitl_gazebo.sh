#!/usr/bin/env bash
# Installs ArduPilot SITL + Gazebo Jetty (gz-sim10) + ardupilot_gazebo plugin
# Tested target: Ubuntu 26.04 LTS (resolute)
set -euo pipefail

ARDUPILOT_DIR="${HOME}/ardupilot"
ARDUPILOT_GAZEBO_DIR="${HOME}/ardupilot_gazebo"
BASHRC="${HOME}/.bashrc"

if [[ "$(lsb_release -cs)" != "resolute" ]]; then
  echo "Warning: This script targets Ubuntu 26.04 (resolute), detected $(lsb_release -cs)."
fi

echo "==> [1/6] Installing base tools (git, curl, wget, build-essential, cmake)"
sudo apt-get update
sudo apt-get install -y \
  git curl wget lsb-release gnupg ca-certificates \
  build-essential cmake

echo "==> [2/6] Adding OSRF Gazebo repository and installing Gazebo Jetty"
sudo curl -fsSL https://packages.osrfoundation.org/gazebo.gpg \
  --output /usr/share/keyrings/pkgs-osrf-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/pkgs-osrf-archive-keyring.gpg] https://packages.osrfoundation.org/gazebo/ubuntu-stable $(lsb_release -cs) main" \
  | sudo tee /etc/apt/sources.list.d/gazebo-stable.list > /dev/null
sudo apt-get update
sudo apt-get install -y gz-jetty libgz-sim10-dev

echo "==> [3/6] Installing ardupilot_gazebo dependencies"
sudo apt-get install -y \
  rapidjson-dev libopencv-dev \
  libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev \
  gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly \
  gstreamer1.0-libav gstreamer1.0-gl

echo "==> [4/6] Cloning ArduPilot and installing SITL prerequisites"
if [[ ! -d "${ARDUPILOT_DIR}" ]]; then
  git clone --recurse-submodules https://github.com/ArduPilot/ardupilot.git "${ARDUPILOT_DIR}"
else
  echo "    ${ARDUPILOT_DIR} already exists, skipping clone."
fi
cd "${ARDUPILOT_DIR}"
# ArduPilot's installer sets up a Python venv (PEP 668 compliant on Ubuntu 26.04)
Tools/environment_install/install-prereqs-ubuntu.sh -y

echo "==> [5/6] Cloning and building ardupilot_gazebo (GZ_VERSION=jetty)"
if [[ ! -d "${ARDUPILOT_GAZEBO_DIR}" ]]; then
  git clone https://github.com/ArduPilot/ardupilot_gazebo.git "${ARDUPILOT_GAZEBO_DIR}"
else
  echo "    ${ARDUPILOT_GAZEBO_DIR} already exists, skipping clone."
fi
export GZ_VERSION=jetty
mkdir -p "${ARDUPILOT_GAZEBO_DIR}/build"
cd "${ARDUPILOT_GAZEBO_DIR}/build"
cmake .. -DCMAKE_BUILD_TYPE=RelWithDebInfo -DGZ_VERSION=jetty
make -j"$(nproc)"

echo "==> [6/6] Configuring Gazebo environment variables in ${BASHRC}"
add_line() {
  local line="$1"
  grep -qxF "${line}" "${BASHRC}" 2>/dev/null || echo "${line}" >> "${BASHRC}"
}
add_line 'export GZ_VERSION=jetty'
add_line 'export GZ_SIM_SYSTEM_PLUGIN_PATH="$HOME/ardupilot_gazebo/build${GZ_SIM_SYSTEM_PLUGIN_PATH:+:$GZ_SIM_SYSTEM_PLUGIN_PATH}"'
add_line 'export GZ_SIM_RESOURCE_PATH="$HOME/ardupilot_gazebo/models:$HOME/ardupilot_gazebo/worlds${GZ_SIM_RESOURCE_PATH:+:$GZ_SIM_RESOURCE_PATH}"'

# Also load ArduPilot venv and PATH in non-login interactive shells (new terminal tabs)
if ! grep -q 'ArduPilot SITL environment' "${BASHRC}" 2>/dev/null; then
  cat >> "${BASHRC}" <<'EOF'

# ArduPilot SITL environment (available in non-login terminal tabs)
if [[ -f "$HOME/venv-ardupilot/bin/activate" && -z "${VIRTUAL_ENV:-}" ]]; then
  source "$HOME/venv-ardupilot/bin/activate"
fi
for _ap_dir in /opt/gcc-arm-none-eabi-10-2020-q4-major/bin "$HOME/ardupilot/Tools/autotest" /usr/lib/ccache; do
  [[ -d "$_ap_dir" && ":$PATH:" != *":$_ap_dir:"* ]] && PATH="$_ap_dir:$PATH"
done
unset _ap_dir
EOF
fi

echo ""
echo "Done! Next steps:"
echo "  1. Open a new terminal (or run: source ~/.bashrc && source ~/.profile)"
echo "  2. Terminal 1 (Gazebo physics + world):"
echo "       gz sim -v4 -r iris_runway.sdf"
echo "  3. Terminal 2 (ArduPilot SITL):"
echo "       sim_vehicle.py -v ArduCopter -f gazebo-iris --model JSON --map --console"
echo ""
echo "Tip (Wayland / Intel HD 5500): if the Gazebo GUI has display issues, try:"
echo "       QT_QPA_PLATFORM=xcb gz sim -v4 -r iris_runway.sdf"
