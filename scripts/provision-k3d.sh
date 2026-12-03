#!/usr/bin/env bash
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run this provisioner as root." >&2
  exit 1
fi

CLUSTER_NAME="ft-lgtm"
K3D_VERSION="v5.9.0"
K3S_VERSION="v1.37.2-k3s1"
KUBECTL_VERSION="v1.37.2"

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl docker.io
systemctl enable --now docker
usermod -aG docker vagrant

if systemctl cat k3s.service >/dev/null 2>&1; then
  systemctl disable --now k3s.service
fi

if ! command -v k3d >/dev/null 2>&1 || [[ "$(k3d version | awk 'NR == 1 { print $3 }')" != "$K3D_VERSION" ]]; then
  curl -fsSL https://raw.githubusercontent.com/k3d-io/k3d/main/install.sh | TAG="$K3D_VERSION" bash
fi

case "$(dpkg --print-architecture)" in
  amd64|arm64) KUBECTL_ARCH="$(dpkg --print-architecture)" ;;
  *) echo "Unsupported architecture: $(dpkg --print-architecture)" >&2; exit 1 ;;
esac

KUBECTL_TMP="$(mktemp)"
trap 'rm -f "$KUBECTL_TMP"' EXIT
KUBECTL_URL="https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${KUBECTL_ARCH}/kubectl"
curl -fsSL "$KUBECTL_URL" -o "$KUBECTL_TMP"
KUBECTL_SHA="$(curl -fsSL "${KUBECTL_URL}.sha256")"
printf '%s  %s\n' "$KUBECTL_SHA" "$KUBECTL_TMP" | sha256sum --check --status
install -m 0755 "$KUBECTL_TMP" /usr/local/bin/kubectl

if docker container inspect "k3d-${CLUSTER_NAME}-server-0" >/dev/null 2>&1; then
  k3d cluster start "$CLUSTER_NAME"
else
  k3d cluster create "$CLUSTER_NAME" \
    --servers 1 \
    --agents 0 \
    --image "rancher/k3s:${K3S_VERSION}" \
    --api-port 127.0.0.1:6445 \
    --port "80:80@loadbalancer" \
    --wait
fi

install -d -o vagrant -g vagrant -m 0700 /home/vagrant/.kube
k3d kubeconfig get "$CLUSTER_NAME" > /home/vagrant/.kube/config
chown vagrant:vagrant /home/vagrant/.kube/config
chmod 0600 /home/vagrant/.kube/config
