#!/usr/bin/env bash
# The air-gap install test under Podman (CRL-215): install the bundle as Quadlet units with
# CORELATA_ENGINE=podman, seal its network, run doctor and a full report against the synthetic
# model, check the worker's stop timeout, back up, lose the data, restore it. Rootless when the
# host allows it (linger, a systemd user instance, subordinate uids, a container that starts, and a
# seal: an internal network that resolves names, else a firewall rule in the rootless network
# namespace), else as root; the last line says which mode and which seal ran. Needs Podman 4.9+ with netavark and
# aardvark-dns, systemd and sudo; it starts real units, so it runs in CI's airgap job, not in
# deploy-check. It stops before touching anything when the host already has Corelata's volumes or
# units, and removes only what it created. About 10 minutes with a bundle.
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
mode_note=""     # why a run is not rootless, for the last line
ours=false       # true once the guard found no Corelata on the host: cleanup may remove units, volumes
new_images=()    # the images this run loaded in $mode that were not there before; cleanup removes them
added_linger=false
version=""
site=""
seal=""          # internal network, or a firewall rule on the host or in the rootless network namespace
seal_args=""     # the firewall rule's words, for cleanup to delete
netavark_conf=/etc/containers/containers.conf.d/50-corelata-airgap-netavark.conf
added_conf=false # whether step 2 wrote $netavark_conf, which cleanup removes
UNITS=(corelata-api corelata-worker corelata-migrate corelata-postgres corelata-fake-openai)
IMAGES=() # set in step 1: the app image of this bundle and its database image

# root COMMAND...: COMMAND as root without the user's runtime directory. crun keeps its state in
# $XDG_RUNTIME_DIR/crun whoever runs it, so a root podman that inherits XDG_RUNTIME_DIR=/run/user/UID
# (a sudo that keeps it) makes /run/user/UID/crun as root, and every rootless container then fails
# with "cannot open run directory": the first CI run of this test (CRL-215). It would also put root's
# container state where root's systemd units do not look.
root() { sudo env -u XDG_RUNTIME_DIR -u DBUS_SESSION_BUS_ADDRESS "$@"; }
# The service user's view: rootless runs as this user, root through sudo.
pm() { if [ "$mode" = rootless ]; then podman "$@"; else root podman "$@"; fi; }
sc() { if [ "$mode" = rootless ]; then systemctl --user "$@"; else root systemctl "$@"; fi; }
as_svc() { if [ "$mode" = rootless ]; then "$@"; else root "$@"; fi; }
unit_dir() {
  if [ "$mode" = rootless ]; then echo "${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd"; else echo /etc/containers/systemd; fi
}
# The firewall where the seal goes: the host's for root; for rootless, the rootless network
# namespace's, where netavark routes the containers' traffic out. The mangle table, so netavark's
# own ACCEPT rules in the filter table cannot come before it.
ipt() {
  if [ "$mode" = rootless ]; then podman unshare --rootless-netns iptables "$@"; else sudo iptables "$@"; fi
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
  $ours || return 0
  echo "---- unit status" >&2
  sc --no-pager status "${UNITS[@]}" >&2 2>&1 || true
  echo "---- journal (last 150 lines of Corelata's units)" >&2
  sudo journalctl --no-pager -n 150 -t corelata-postgres -t corelata-migrate -t corelata-api \
    -t corelata-worker -t corelata-fake-openai >&2 2>&1 || true
}
# Any failure, a die or a command that stops the script under set -e, ends in cleanup, which
# prints the diagnostics first.
die() { echo "airgap-podman: error: $*" >&2; exit 1; }

drop_new_images() { # the images this run loaded in the current mode, and only those
  local img
  for img in ${new_images[@]+"${new_images[@]}"}; do pm image rm -f "$img" >/dev/null 2>&1 || true; done
  new_images=()
}

cleanup() {
  local rc=$? f dir
  set +e
  if [ "$rc" -ne 0 ]; then
    echo "airgap-podman: failed (exit $rc) in mode ${mode:-not chosen yet}" >&2
    diagnose
  fi
  if [ -n "$seal_args" ]; then
    # shellcheck disable=SC2086  # the rule is words
    ipt -t mangle -D FORWARD $seal_args
  fi
  if $ours; then
    pm rm -f -i corelata-spike-a >/dev/null 2>&1
    pm network rm -f corelata-spike >/dev/null 2>&1
    sc stop "${UNITS[@]}" corelata-network corelata-pgdata-volume corelata-files-volume >/dev/null 2>&1
    dir=$(unit_dir)
    for f in corelata.network corelata-pgdata.volume corelata-files.volume corelata-postgres.container \
      corelata-migrate.container corelata-worker.container corelata-api.container corelata-fake-openai.container; do
      as_svc rm -f "$dir/$f"
    done
    sc daemon-reload >/dev/null 2>&1
    pm volume rm -f corelata_pgdata corelata_files >/dev/null 2>&1
    pm network rm -f corelata >/dev/null 2>&1
  fi
  if [ -n "$mode" ]; then drop_new_images; fi
  if $added_linger; then sudo loginctl disable-linger "$(id -un)"; fi
  if $added_conf; then sudo rm -f "$netavark_conf"; fi
  sudo rm -rf "$tmp"
}
trap cleanup EXIT

# guard: the host holds no Corelata of its own in this mode, which the cleanup would remove; only
# then may the cleanup remove Corelata's units, volumes and network.
guard() {
  local v dir
  ours=false
  for v in corelata_pgdata corelata_files; do
    if pm volume exists "$v"; then
      die "this host already has the volume $v ($mode): it runs Corelata, which this test would destroy; run it on a host without Corelata"
    fi
  done
  if pm network exists corelata; then
    die "this host already has the Podman network corelata ($mode), which this test would remove; run it on a host without Corelata"
  fi
  dir=$(unit_dir)
  if as_svc test -e "$dir/corelata-api.container"; then
    die "this host already has $dir/corelata-api.container ($mode): it runs Corelata, which this test would destroy; run it on a host without Corelata"
  fi
  ours=true
}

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
IMAGES=("docker.io/corelata/app:$version" docker.io/library/postgres:16-alpine)
mkdir "$tmp/site"
tar -C "$tmp/site" -xf "$bundle"
site=$tmp/site/$name
chmod 755 "$tmp/site"
note "bundle $bundle (version $version)"

step "2. rootless or root"
choose_rootless() {
  local uid user map
  uid=$(id -u)
  user=$(id -un)
  [ "$uid" != 0 ] || { mode_note="running as root already"; return 1; }
  if [ "$(loginctl show-user -p Linger "$user" 2>/dev/null)" != Linger=yes ]; then
    sudo loginctl enable-linger "$user" || { mode_note="enable-linger failed"; return 1; }
    added_linger=true
  fi
  export XDG_RUNTIME_DIR=/run/user/$uid DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus
  until_ok 60 test -S "/run/user/$uid/bus" || { mode_note="no user bus at /run/user/$uid/bus"; return 1; }
  until_ok 60 systemctl --user show-environment || { mode_note="systemctl --user does not answer"; return 1; }
  map=$(podman unshare cat /proc/self/uid_map) || { mode_note="podman unshare failed"; return 1; }
  awk '$1 <= 10001 && 10001 < $1 + $3 { ok = 1 } END { exit !ok }' <<<"$map" \
    || { mode_note="the subordinate uids do not reach 10001: $map"; return 1; }
}
if [ "${AIRGAP_PODMAN_MODE:-}" = root ]; then
  mode=root
  mode_note="AIRGAP_PODMAN_MODE=root"
elif choose_rootless; then
  mode=rootless
else
  mode=root
fi
note "mode: $mode${mode_note:+ ($mode_note)} (podman $(pm --version | awk '{print $NF}'))"

# netavark and aardvark-dns let the containers find each other by name; install them if the
# runner lacks them (dropping Microsoft's apt source first, as ci.yml's jobs do: CRL-244). The
# first podman call without netavark records CNI as the default in the store, so installing it
# is not enough: a containers.conf drop-in (read by root and rootless Podman) names netavark.
# Both root and the user are checked, since step 3 may move a rootless run to root.
backend_ok() { # backend_ok PODMAN...: that podman uses netavark with aardvark-dns
  [ "$("$@" info --format '{{.Host.NetworkBackend}}' 2>/dev/null)" = netavark ] \
    && [ -n "$("$@" info --format '{{.Host.NetworkBackendInfo.DNS.Path}}' 2>/dev/null)" ]
}
backends_ok() { backend_ok root podman && { [ "$mode" != rootless ] || backend_ok podman; }; }
if ! backends_ok; then
  note "installing netavark and aardvark-dns, and naming netavark in $netavark_conf"
  sudo find /etc/apt/sources.list.d -type f -exec grep -q packages.microsoft.com {} ';' -print -delete
  sudo apt-get update -q && sudo apt-get install -y -q netavark aardvark-dns
  sudo mkdir -p "$(dirname "$netavark_conf")"
  printf '%s\n' '[network]' 'network_backend = "netavark"' | sudo tee "$netavark_conf" >/dev/null
  added_conf=true
  backends_ok || die "Podman still does not use netavark with aardvark-dns: $(pm info --format '{{.Host.NetworkBackend}}')"
fi
guard

step "3. spike: what podman load names the images, names on an internal network, the seal"
load_images() { # loads the bundle's images in $mode; new_images lists those that were not there
  local img
  new_images=()
  for img in "${IMAGES[@]}"; do pm image exists "$img" || new_images+=("$img"); done
  pm load -i "$site/images/app.tar" >/dev/null
  pm load -i "$site/images/postgres.tar" >/dev/null
  for img in "${IMAGES[@]}"; do
    pm image exists "$img" \
      || die "podman load did not name $img: $(pm images --format '{{.Repository}}:{{.Tag}}' | tr '\n' ' ')"
  done
}
to_root() { # to_root REASON: a rootless run moves to root, with the user's images and linger gone
  mode_note=$1
  note "$mode_note; the install runs as root"
  drop_new_images # the user's copies, loaded above
  if $added_linger; then sudo loginctl disable-linger "$(id -un)"; added_linger=false; fi
  mode=root
  guard
  load_images
}
crun_dir_ours() { # rootless: $XDG_RUNTIME_DIR/crun is the user's, or absent; an empty one root made goes
  local d=$XDG_RUNTIME_DIR/crun
  [ -e "$d" ] || return 0
  [ "$(stat -c %u "$d")" != "$(id -u)" ] || return 0
  sudo rmdir "$d" 2>/dev/null || { echo "$d belongs to $(stat -c %U "$d") and is not empty"; return 1; }
  note "removed $d, which $(id -un) did not own (a root podman or crun saw this XDG_RUNTIME_DIR)" >&2
}
starts() { # a throwaway container starts and exits 0 in $mode; its error otherwise
  pm run --rm --network none --pull never "docker.io/corelata/app:$version" true 2>&1
}
# dns_spike: two containers on an internal network; 0 when the second finds the first by its alias,
# 1 when the lookup itself fails (and only then). A container that does not start, or fails for any
# other reason, stops the test: it says nothing about names.
dns_spike() {
  local out rc=0
  pm network rm -f corelata-spike >/dev/null 2>&1 || true
  out=$(pm network create --internal corelata-spike 2>&1) || die "could not create an internal network ($mode): $out"
  out=$(pm run -d --name corelata-spike-a --network corelata-spike --network-alias alpha --pull never \
    "docker.io/corelata/app:$version" sleep 300 2>&1) || die "the spike's first container did not start ($mode): $out"
  out=$(pm run --rm --network corelata-spike --pull never "docker.io/corelata/app:$version" python3 -c "
import socket, sys
try:
    print('alpha is', socket.gethostbyname('alpha'))
except socket.gaierror as e:
    print('alpha does not resolve:', e)
    sys.exit(3)
" 2>&1) || rc=$?
  pm rm -f corelata-spike-a >/dev/null
  pm network rm -f corelata-spike >/dev/null
  case $rc in
    0) note "$mode: $out"; return 0 ;;
    3) note "$mode: $out"; return 1 ;;
    *) die "the spike's lookup container failed ($mode, exit $rc), which says nothing about names: $out" ;;
  esac
}
load_images
# preflight: one container must run before the spike reads anything from containers, so a broken
# runtime never reaches the units or passes for a DNS result
if [ "$mode" = rootless ] && ! why=$(crun_dir_ours); then
  to_root "rootless: $why"
fi
if ! out=$(starts); then
  [ "$mode" = rootless ] || die "a container does not start as root: $out"
  to_root "rootless: a container does not start: $(tr '\n' ' ' <<<"$out")"
  out=$(starts) || die "a container does not start as root either: $out"
fi
note "$mode: a container starts"
if dns_spike; then
  seal="internal network"
elif [ "$mode" = rootless ] && ipt -t mangle -S FORWARD >/dev/null; then
  note "rootless: an internal network does not resolve aliases; the seal is a firewall rule in the rootless network namespace"
  seal="firewall rule in the rootless network namespace"
else
  if [ "$mode" = rootless ]; then
    to_root "rootless: an internal network does not resolve aliases, and the rootless network namespace takes no firewall rule"
    out=$(starts) || die "a container does not start as root: $out"
    if dns_spike; then seal="internal network"; fi
  fi
  if [ -z "$seal" ]; then seal="firewall rule on the host"; fi
fi
note "mode: $mode; seal: $seal"

step "4. install with CORELATA_ENGINE=podman"
cd "$site"
cp config/corelata.demo.yaml config/corelata.yaml # the operator's config: the synthetic model
# a TLS client key as the operator guide installs it (CRL-300): mode 400, owned by the containers'
# uid 10001, which rootless Podman maps to one of the service user's subordinate uids
# shellcheck disable=SC2016  # $1 expands in the inner shell
as_svc sh -c 'umask 077 && echo "not a real key" >"$1"' _ config/corelata.key
as_svc chmod 400 config/corelata.key
if [ "$mode" = rootless ]; then podman unshare chown 10001:10001 config/corelata.key; else root chown 10001:10001 config/corelata.key; fi
key_before=$(stat -c '%a %u:%g' config/corelata.key)
case $key_before in "400 $(id -u):"*) die "the key still belongs to the service user: $key_before" ;; esac
as_svc env CORELATA_ENGINE=podman ./install.sh
[ "$(stat -c '%a %u:%g' config/corelata.key)" = "$key_before" ] || die "install.sh changed the key: $key_before, now $(stat -c '%a %u:%g' config/corelata.key)"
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
if [ "$seal" = "internal network" ]; then
  as_svc sed -i 's/^NetworkName=corelata$/NetworkName=corelata\nInternal=true/' "$dir/corelata.network"
  as_svc grep -qx "Internal=true" "$dir/corelata.network" || die "could not seal corelata.network"
  note "seal: corelata.network is Internal=true"
fi
sc daemon-reload

step "5. start it"
sc start corelata-fake-openai
until_ok 120 pm healthcheck run corelata-fake-openai || die "the synthetic model did not become healthy"
if [ "$seal" != "internal network" ]; then
  # after the first container, so the network and (rootless) its namespace exist; corelata-fake-openai
  # keeps running until the end, so the rootless namespace and the rule stay
  subnet=$(pm network inspect corelata --format '{{range .Subnets}}{{.Subnet}}{{end}}')
  [ -n "$subnet" ] || die "no subnet for the corelata network"
  seal_args="-s $subnet ! -d $subnet -j DROP"
  # shellcheck disable=SC2086  # the rule is words
  ipt -t mangle -I FORWARD $seal_args || { seal_args=""; die "could not add the firewall rule ($seal)"; }
  note "seal: $seal drops $subnet's traffic to anywhere else"
fi
sc start corelata-api corelata-worker || die "the units did not start"
until_ok 300 pm healthcheck run corelata-api || die "the API did not become healthy within 300 s"

step "6. no route out"
api_py() { pm exec -i corelata-api python3 -c "$1"; }
no_route_out() {
  local probe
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
}
no_route_out

step "7. doctor and a full report"
pm exec corelata-api corelata doctor
health=$(api_py "import json, urllib.request
print(json.load(urllib.request.urlopen('http://127.0.0.1:8080/api/health'))['version'])")
[ "$health" = "$version" ] || die "/api/health reports '$health'; the bundle is '$version'"
smoke() { pm exec -i corelata-worker python3 - "http://api:8080" "$@" <"$tests/smoke.py"; }
smoke run airgap
for unit in corelata-api corelata-worker; do
  [ "$(pm exec "$unit" cat /etc/corelata/corelata.key)" = "not a real key" ] || die "$unit cannot read the TLS key"
done
if pm exec --user 12345:12345 corelata-api cat /etc/corelata/corelata.key >/dev/null 2>&1; then die "another user can read the TLS key"; fi
pm exec --user 12345:12345 corelata-api cat /etc/corelata/corelata.yaml >/dev/null || die "the config is not readable: the key's check above proves nothing"
note "the TLS key: uid 10001 reads it, uid 12345 does not"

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
$ours || die "the guard did not run" # the volumes below are this run's own
sc stop corelata-api corelata-worker corelata-migrate corelata-postgres
pm volume rm corelata_pgdata corelata_files
sc start corelata-api corelata-worker || die "the units did not start on empty volumes"
until_ok 300 pm healthcheck run corelata-api || die "the API did not become healthy on empty volumes"
if smoke check airgap >/dev/null 2>&1; then die "the data survived the volumes' removal; the restore test proves nothing"; fi
as_svc ./restore.sh --yes "$db" "$files"
smoke check airgap
no_route_out # still sealed after every unit but the synthetic model restarted

echo
note "ok ($version, $mode${mode_note:+ [$mode_note]}, $seal)"
