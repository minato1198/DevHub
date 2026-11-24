#!/usr/bin/env bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

# --- user -------------------------------------------------------------------
if ! id dev >/dev/null 2>&1; then
  useradd -m -s /bin/bash dev
fi
usermod -aG sudo dev
echo 'dev ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/dev
chmod 440 /etc/sudoers.d/dev

# --- WSL config -------------------------------------------------------------
cat > /etc/wsl.conf <<'EOF'
[boot]
systemd=true

[user]
default=dev

[automount]
enabled=true
options="metadata,umask=22,fmask=11"
EOF

# --- base packages ----------------------------------------------------------
apt-get update
apt-get install -y ca-certificates curl gnupg git jq unzip make

# --- Docker Engine ----------------------------------------------------------
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" > /etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# --- Docker daemon ----------------------------------------------------------
mkdir -p /etc/docker
cat > /etc/docker/daemon.json <<'EOF'
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "10m",
    "max-file": "3"
  },
  "default-address-pools": [
    { "base": "172.31.0.0/16", "size": 24 }
  ]
}
EOF

systemctl enable --now docker
usermod -aG docker dev
systemctl restart docker

# --- smoke test -------------------------------------------------------------
docker version
docker run --rm hello-world
