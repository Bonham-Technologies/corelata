#!/usr/bin/env bash
# The air-gap install test under Podman (CRL-215): install the bundle as Quadlet units with
# CORELATA_ENGINE=podman, seal its network, run doctor and a full report against the synthetic
# model, check the worker's stop timeout, back up, lose the data, restore it. Rootless when the
# host allows it (linger, a systemd user instance, subordinate uids), else as root; the log says
# which ran. Needs Podman 4.9+ with netavark and aardvark-dns, systemd and sudo; it starts real
# units, so it runs in CI's airgap job, not in deploy-check. About 10 minutes with a bundle.
# Usage: deploy/tests/airgap-podman-test.sh [--bundle corelata-V-linux-amd64.tar]
#   (without --bundle it builds one with deploy/bundle.sh, which needs Docker)
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd)
tests=$repo/deploy/tests
step() { echo; echo "== $*"; }
note() { echo "airgap-podman: $*"; }

bundle=""
while [ $# -gt 0 ]; do
  case $1 in
    --bundle) bundle=${2:?--bundle needs a tar}; shift ;;
    *) echo "usage: airgap-podman-test.sh [--bundle corelata-V-linux-amd64.tar]" >&2; exit 2 ;;
  esac
  shift
done

tmp=$(mktemp -d /tmp/corelata-airgap-podman.XXXXXX)
chmod 755 "$tmp"
mode=""          # rootless or root, chosen in step 2
version=""
site=""
sealed_rule=""   # the iptables rule to remove, when the seal is a firewall rule
netavark_conf=/etc/containers/containers.conf.d/50-corelata-airgap-netavark.conf
added_conf=false # whether step 2 wrote $netavark_conf, which cleanup removes
UNITS=(corelata-api corelata-worker corelata-migrate corelata-postgres corelata-fake-openai)

# The service user's view: rootless runs as this user, root through sudo.
pm() { if [ "$mode" = rootless ]; then podman "$@"; else sudo podman "$@"; fi; }
sc() { if [ "$mode" = rootless ]; then systemctl --user "$@"; else sudo systemctl "$@"; fi; }
as_svc() { if [ "$mode" = rootless ]; then "$@"; else sudo "$@"; fi; }
unit_dir() {
  if [ "$mode" = rootless ]; then echo "${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd"; else echo /etc/containers/systemd; fi
}
# until_ok SECONDS COMMAND...: COMMAND succeeds within SECONDS (tried every 3 s)
until_ok() {
  local deadline=$((SECONDS + $1))
  shift
  until "$@" >/dev/null 2>&1; do
    [ "$SECONDS" -lt "$deadline" ] || return 1
    sleep 3
  done
}

diagnose() {
  [ -n "$mode" ] || return 0
  echo "---- unit status" >&2
  sc --no-pager status "${UNITS[@]}" >&2 2>&1 || true
  echo "---- journal (last 150 lines of Corelata's units)" >&2
  sudo journalctl --no-pager -n 150 -t corelata-postgres -t corelata-migrate -t corelata-api \
    -t corelata-worker -t corelata-fake-openai >&2 2>&1 || true
}
die() { echo "airgap-podman: error: $*" >&2; diagnose; exit 1; }

cleanup() {
  set +e
  if [ -n "$mode" ]; then
    sc stop "${UNITS[@]}" corelata-network corelata-pgdata-volume corelata-files-volume >/dev/null 2>&1
    dir=$(unit_dir)
    for f in corelata.network corelata-pgdata.volume corelata-files.volume corelata-postgres.container \
      corelata-migrate.container corelata-worker.container corelata-api.container corelata-fake-openai.container; do
      as_svc rm -f "$dir/$f"
    done
    sc daemon-reload >/dev/null 2>&1
    pm rm -f -i corelata-spike-a >/dev/null 2>&1
    pm volume rm -f corelata_pgdata corelata_files >/dev/null 2>&1
    pm network rm -f corelata corelata-spike >/dev/null 2>&1
    [ -z "$version" ] || pm image rm -f "docker.io/corelata/app:$version" >/dev/null 2>&1
    pm image rm -f docker.io/library/postgres:16-alpine >/dev/null 2>&1
  fi
  if [ -n "$sealed_rule" ]; then
    # shellcheck disable=SC2086  # the rule is words
    sudo iptables -D FORWARD $sealed_rule
  fi
  if $added_conf; then sudo rm -f "$netavark_conf"; fi
  sudo rm -rf "$tmp"
}
trap cleanup EXIT

step "1. the bundle"
if [ -z "$bundle" ]; then
  sha=$(git -C "$repo" rev-parse --short HEAD)
  "$repo/deploy/bundle.sh" --version "airgap-podman-$sha" --out "$tmp/dist" --allow-dirty
  bundle=$tmp/dist/corelata-airgap-podman-$sha-linux-amd64.tar
fi
bundle=$(cd "$(dirname "$bundle")" && pwd)/$(basename "$bundle")
(cd "$(dirname "$bundle")" && sha256sum -c "$(basename "$bundle").sha256") || die "the bundle's .sha256 does not match"
name=$(basename "$bundle" -linux-amd64.tar)
version=${name#corelata-}
mkdir "$tmp/site"
tar -C "$tmp/site" -xf "$bundle"
site=$tmp/site/$name
chmod 755 "$tmp/site"
note "bundle $bundle (version $version)"

step "2. rootless or root"
choose_rootless() {
  local uid map
  uid=$(id -u)
  [ "$uid" != 0 ] || { note "running as root already"; return 1; }
  sudo loginctl enable-linger "$(id -un)" || { note "enable-linger failed"; return 1; }
  export XDG_RUNTIME_DIR=/run/user/$uid DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus
  until_ok 60 test -S "/run/user/$uid/bus" || { note "no user bus at /run/user/$uid/bus"; return 1; }
  until_ok 60 systemctl --user show-environment || { note "systemctl --user does not answer"; return 1; }
  map=$(podman unshare cat /proc/self/uid_map) || { note "podman unshare failed"; return 1; }
  awk '$1 <= 10001 && 10001 < $1 + $3 { ok = 1 } END { exit !ok }' <<<"$map" \
    || { note "the subordinate uids do not reach 10001: $map"; return 1; }
}
if [ "${AIRGAP_PODMAN_MODE:-}" != root ] && choose_rootless; then
  mode=rootless
else
  mode=root
fi
note "mode: $mode (podman $(pm --version | awk '{print $NF}'))"

# netavark and aardvark-dns let the containers find each other by name; install them if the
# runner lacks them (dropping Microsoft's apt source first, as ci.yml's jobs do: CRL-244). The
# first podman call without netavark records CNI as the default in the store, so installing it
# is not enough: a containers.conf drop-in (read by root and rootless Podman) names netavark.
# Both root and the user are checked, since step 3 may move a rootless run to root.
backend_ok() { # backend_ok PODMAN...: that podman uses netavark with aardvark-dns
  [ "$("$@" info --format '{{.Host.NetworkBackend}}' 2>/dev/null)" = netavark ] \
    && [ -n "$("$@" info --format '{{.Host.NetworkBackendInfo.DNS.Path}}' 2>/dev/null)" ]
}
backends_ok() { backend_ok sudo podman && { [ "$mode" != rootless ] || backend_ok podman; }; }
if ! backends_ok; then
  note "installing netavark and aardvark-dns, and naming netavark in $netavark_conf"
  sudo find /etc/apt/sources.list.d -type f -exec grep -q packages.microsoft.com {} ';' -print -delete
  sudo apt-get update -q && sudo apt-get install -y -q netavark aardvark-dns
  sudo mkdir -p "$(dirname "$netavark_conf")"
  printf '%s\n' '[network]' 'network_backend = "netavark"' | sudo tee "$netavark_conf" >/dev/null
  added_conf=true
  backends_ok || die "Podman still does not use netavark with aardvark-dns: $(pm info --format '{{.Host.NetworkBackend}}')"
fi

step "3. spike: what podman load names the images, and names on an internal network"
spike() {
  pm load -i "$site/images/app.tar" >/dev/null
  pm load -i "$site/images/postgres.tar" >/dev/null
  pm image exists "docker.io/corelata/app:$version" \
    || die "podman load did not name the app image docker.io/corelata/app:$version: $(pm images --format '{{.Repository}}:{{.Tag}}' | tr '\n' ' ')"
  pm image exists docker.io/library/postgres:16-alpine \
    || die "podman load did not name docker.io/library/postgres:16-alpine: $(pm images --format '{{.Repository}}:{{.Tag}}' | tr '\n' ' ')"
  pm network rm -f corelata-spike >/dev/null 2>&1 || true
  pm network create --internal corelata-spike >/dev/null
  pm run -d --name corelata-spike-a --network corelata-spike --network-alias alpha \
    "docker.io/corelata/app:$version" sleep 300 >/dev/null
  local ok=0
  pm run --rm --network corelata-spike "docker.io/corelata/app:$version" \
    python3 -c "import socket; print('alpha is', socket.gethostbyname('alpha'))" || ok=$?
  pm rm -f corelata-spike-a >/dev/null
  pm network rm -f corelata-spike >/dev/null
  return "$ok"
}
if spike; then
  internal_dns=true
elif [ "$mode" = rootless ]; then
  note "rootless: an internal network does not resolve aliases; the sealed install runs as root"
  mode=root
  if spike; then internal_dns=true; else internal_dns=false; fi
else
  internal_dns=false
fi
note "an internal network resolves aliases: $internal_dns"

step "4. install with CORELATA_ENGINE=podman"
cd "$site"
cp config/corelata.demo.yaml config/corelata.yaml # the operator's config: the synthetic model
as_svc env CORELATA_ENGINE=podman ./install.sh
[ "$(cat .engine)" = podman ] || die ".engine is $(cat .engine)"
dir=$(unit_dir)
for f in corelata.network corelata-postgres.container corelata-migrate.container corelata-worker.container corelata-api.container; do
  as_svc test -f "$dir/$f" || die "install.sh did not write $dir/$f"
done

# The synthetic model as a unit of its own, test-only (the demo's fake-openai service).
as_svc tee "$dir/corelata-fake-openai.container" >/dev/null <<EOF
[Unit]
Description=Corelata air-gap test: the synthetic model server

[Container]
ContainerName=corelata-fake-openai
Image=docker.io/corelata/app:$version
Pull=never
Network=corelata.network
PodmanArgs=--network-alias fake-openai
Exec=corelata fake-openai --host 0.0.0.0 --port 8000 --model fake-model
HealthCmd=python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/v1/models', timeout=5)"
HealthInterval=5s
HealthTimeout=5s
HealthRetries=12

[Service]
Restart=always
EOF
# as compose.airgap.yaml: the API publishes no port on a sealed network
as_svc sed -i '/^PublishPort=/d' "$dir/corelata-api.container"
if $internal_dns; then
  as_svc sed -i 's/^NetworkName=corelata$/NetworkName=corelata\nInternal=true/' "$dir/corelata.network"
  as_svc grep -qx "Internal=true" "$dir/corelata.network" || die "could not seal corelata.network"
  note "seal: corelata.network is Internal=true"
fi
sc daemon-reload

step "5. start it"
if ! $internal_dns; then
  sc start corelata-network
  subnet=$(pm network inspect corelata --format '{{range .Subnets}}{{.Subnet}}{{end}}')
  [ -n "$subnet" ] || die "no subnet for the corelata network"
  sealed_rule="-s $subnet ! -d $subnet -j DROP"
  # shellcheck disable=SC2086  # the rule is words
  sudo iptables -I FORWARD $sealed_rule
  note "seal: iptables FORWARD drops $subnet's traffic to anywhere else"
fi
sc start corelata-fake-openai
until_ok 120 pm healthcheck run corelata-fake-openai || die "the synthetic model did not become healthy"
sc start corelata-api corelata-worker || die "the units did not start"
until_ok 300 pm healthcheck run corelata-api || die "the API did not become healthy within 300 s"

step "6. no route out"
api_py() { pm exec -i corelata-api python3 -c "$1"; }
probe=$(api_py "
import socket
try:
    socket.create_connection(('1.1.1.1', 443), timeout=5)
except OSError as e:
    print(type(e).__name__, e)
else:
    raise SystemExit('connected')
" 2>&1) || die "the api container reached the internet, or the probe failed: $probe"
note "no route out: $probe"

step "7. doctor and a full report"
pm exec corelata-api corelata doctor
health=$(api_py "import json, urllib.request
print(json.load(urllib.request.urlopen('http://127.0.0.1:8080/api/health'))['version'])")
[ "$health" = "$version" ] || die "/api/health reports '$health'; the bundle is '$version'"
smoke() { pm exec -i corelata-worker python3 - "http://api:8080" "$@" <"$tests/smoke.py"; }
smoke run airgap

step "8. the worker gets 5 minutes to stop"
timeout=$(pm inspect --format '{{.Config.StopTimeout}}' corelata-worker)
[ "$timeout" = 300 ] || die "corelata-worker's StopTimeout is '$timeout', not 300"

step "9. back up"
as_svc ./backup.sh "$tmp/backups"
# shellcheck disable=SC2016  # $1 expands in the inner shell, which can read the root-owned directory
db=$(as_svc sh -c 'ls "$1"/corelata-db-*.dump' _ "$tmp/backups")
# shellcheck disable=SC2016
files=$(as_svc sh -c 'ls "$1"/corelata-files-*.tar.gz' _ "$tmp/backups")

step "10. lose the data, then restore it"
sc stop corelata-api corelata-worker corelata-migrate corelata-postgres
pm volume rm corelata_pgdata corelata_files
sc start corelata-api corelata-worker || die "the units did not start on empty volumes"
until_ok 300 pm healthcheck run corelata-api || die "the API did not become healthy on empty volumes"
if smoke check airgap >/dev/null 2>&1; then die "the data survived the volumes' removal; the restore test proves nothing"; fi
as_svc ./restore.sh --yes "$db" "$files"
smoke check airgap

echo
note "ok ($version, $mode, $(if $internal_dns; then echo internal network; else echo firewall rule; fi))"
