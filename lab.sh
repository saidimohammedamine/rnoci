#!/bin/bash
# rnoci lab for a two-node Kubernetes playground (Killercoda: controlplane + node01).
#
#   controlplane = central site: registry + rnoci gateway
#   node01       = edge site:    rnoci proxy + the Kubernetes workload
#
# The registry listens on controlplane's localhost only, so the Reticulum link is the only way
# from node01 to the images. A small relay plays the radio: it can be cut or slowed to LoRa speed.
# Kubernetes keeps its normal network, so you can watch everything with kubectl.
#
# For a throwaway playground only. Run it as root on controlplane:  bash lab.sh help

EDGE=${EDGE:-node01}
ROOT=$(cd "$(dirname "$0")" && pwd)
LAB=/opt/rnoci-lab
C=/opt/rnoci-lab/central
E=/opt/rnoci-lab/edge
RNS_VERSION=1.6.2
WEB=18080
B=$'\e[1m'; G=$'\e[32m'; R=$'\e[31m'; D=$'\e[2m'; N=$'\e[0m'

title() { echo; echo "${B}== $* ==${N}"; }
say()   { echo "   $*"; }
ok()    { echo "${G} OK  $*${N}"; }
bad()   { echo "${R}FAIL $*${N}"; FAILED=1; }
die()   { echo "${R}STOP $*${N}"; exit 1; }
show()  { echo "${D}\$ $*${N}"; "$@"; }
edge()  { ssh -n -o ConnectTimeout=10 -o LogLevel=ERROR "$EDGE" "$@"; }
on()    { edge "bash $E/lab.sh _$*"; }
now()   { date +%s.%N; }
since() { python3 -c "import sys,time; print(f'{time.time()-float(sys.argv[1]):.0f}')" "$1"; }

# wait_for SECONDS COMMAND...   true as soon as the command succeeds
wait_for() {
  local end=$((SECONDS + $1)); shift
  until "$@" >/dev/null 2>&1; do [ $SECONDS -ge $end ] && return 1; sleep 1; done
}

spawn() {  # spawn SITE_DIR NAME COMMAND...  start in the background, log to NAME.log
  local dir=$1 name=$2; shift 2
  setsid nohup "$@" >> "$dir/$name.log" 2>&1 < /dev/null &
  echo $! > "$dir/$name.pid"
}
halt() {   # halt SITE_DIR NAME
  local pid; pid=$(cat "$1/$2.pid" 2>/dev/null)
  [ -n "$pid" ] && kill "$pid" 2>/dev/null
  : 2>/dev/null > "$1/$2.pid"
}
socket() {
  local s; for s in /run/containerd/containerd.sock /run/k3s/containerd/containerd.sock; do
    [ -S $s ] && echo "unix://$s" && return; done
}
page()        { curl -fs -m 3 "http://$EDGE_IP:$WEB/"; }
page_is()     { page | grep -q "version $1\$"; }
gateway_log() { grep -q "$1" $C/gateway.log; }
central_has() { $C/crane ls 127.0.0.1:5001/"$1" 2>/dev/null | grep -qx "$2"; }
ready()       { [ -f $C/ready ] || die "run this first: bash lab.sh setup"; . $C/ready; }

# ------------------------------------------------------------------ runs on node01 (called over ssh)
edge_config() {  # edge_config DIR EXTRA
  mkdir -p "$1"
  cat > "$1/config" <<EOF
[reticulum]
share_instance = No
enable_transport = No
[interfaces]
[[radio]]
type = TCPClientInterface
enabled = Yes
target_host = 127.0.0.1
target_port = 4343
$2
EOF
}
_venv() {
  export DEBIAN_FRONTEND=noninteractive
  mkdir -p $LAB
  if ! [ -x $LAB/venv/bin/pip ]; then
    apt-get -o DPkg::Lock::Timeout=180 update -qq >/dev/null 2>&1
    apt-get -o DPkg::Lock::Timeout=180 install -y -qq python3-venv >/dev/null 2>&1
    python3 -m venv $LAB/venv || return 1
  fi
  $LAB/venv/bin/pip install -q --disable-pip-version-check rns==$RNS_VERSION
}
edge_rnoci() { PYTHONPATH=$E $LAB/venv/bin/python -m rnoci "$@"; }
_id()    { edge_config $E/fast; edge_rnoci id --data $E/data; }
_trust() {  # tell containerd that localhost:5000 speaks HTTP (kubeadm nodes try HTTPS first)
  [ -d /etc/containerd/certs.d ] || return 0
  mkdir -p /etc/containerd/certs.d/localhost:5000
  printf 'server = "http://localhost:5000"\n\n[host."http://localhost:5000"]\n  capabilities = ["pull", "resolve"]\n' > /etc/containerd/certs.d/localhost:5000/hosts.toml
}
_radio() {  # _radio off | BITS_PER_SECOND
  halt $E radio
  [ "$1" = off ] || spawn $E radio python3 $E/relay.py 4343 "$(cat $E/central_ip)" 4242 "$1" $E/radio.bytes
}
_proxy() {  # _proxy fast | lora
  halt $E proxy; sleep 1
  edge_config $E/fast
  edge_config $E/lora $'fixed_mtu = 500\nbitrate = 5470'
  spawn $E proxy env PYTHONPATH=$E $LAB/venv/bin/python -u -m rnoci proxy --config $E/"$1" --data $E/data \
    --gateway "$(cat $E/gateway)" --listen 127.0.0.1:5000 --exec "$E/on-update.sh"
}
_pull()  { crictl --runtime-endpoint "$(socket)" --timeout 600s pull "$1"; }
_forget() {  # remove every lab image from containerd (the rnoci cache stays)
  crictl --runtime-endpoint "$(socket)" images -o json | python3 -c '
import json, sys
for i in json.load(sys.stdin)["images"]:
    if any("localhost:5000/" in r for r in (i.get("repoTags") or []) + (i.get("repoDigests") or [])): print(i["id"])' |
  while read -r id; do crictl --runtime-endpoint "$(socket)" rmi "$id" >/dev/null 2>&1; done
}
_queue() { edge_rnoci queue --data $E/data; }
_field_push() {
  mkdir -p $E/field/data; echo "sensor report $(date)" > $E/field/data/report.txt
  tar -C $E/field -cf $E/field.tar data
  $E/crane append -f $E/field.tar -t localhost:5000/field/report:"$1" 2>&1 | tail -1
}
_stranger() {
  spawn $E stranger env PYTHONPATH=$E $LAB/venv/bin/python -u -m rnoci proxy --config $E/fast --data $E/stranger \
    --gateway "$(cat $E/gateway)" --listen 127.0.0.1:5009
  local answer; for _ in $(seq 40); do
    sleep 2; answer=$(curl -s -m 25 http://localhost:5009/v2/lab/web/manifests/live)
    case $answer in *DENIED*|*schemaVersion*) break;; esac; done
  halt $E stranger; echo "$answer"
}
_stop()  { halt $E proxy; halt $E radio; halt $E stranger; }

# ------------------------------------------------------------------ images, built without docker
make_image() {  # make_image VERSION   base layer (busybox) + one tiny layer (the web page)
  mkdir -p $C/build/www
  echo "rnoci lab, version $1" > $C/build/www/index.html
  tar -C $C/build -cf $C/www.tar www
  $C/crane append -b 127.0.0.1:5001/lab/base:v1 -f $C/www.tar -t 127.0.0.1:5001/lab/web:"$1" >/dev/null 2>&1 &&
  $C/crane tag 127.0.0.1:5001/lab/web:"$1" live >/dev/null 2>&1
}
make_base() {
  mkdir -p $C/base/bin; cp "$(command -v busybox)" $C/base/bin/busybox
  ln -sf busybox $C/base/bin/sh; tar -C $C/base -cf $C/base.tar bin
  $C/crane append -f $C/base.tar -t 127.0.0.1:5001/lab/base:v0 >/dev/null 2>&1 &&
  $C/crane mutate 127.0.0.1:5001/lab/base:v0 --set-platform linux/$ARCH \
    --entrypoint /bin/busybox,httpd,-f,-p,$WEB,-h,/www -t 127.0.0.1:5001/lab/base:v1 >/dev/null 2>&1
}
make_blob() {  # make_blob NAME TAG BYTES   an image with one layer of random data
  mkdir -p $C/blob; head -c "$3" /dev/urandom > $C/blob/data; tar -C $C/blob -cf $C/blob.tar data
  $C/crane append -f $C/blob.tar -t 127.0.0.1:5001/lab/"$1":"$2" >/dev/null 2>&1 &&
  $C/crane mutate 127.0.0.1:5001/lab/"$1":"$2" --set-platform linux/$ARCH -t 127.0.0.1:5001/lab/"$1":"$2" >/dev/null 2>&1
}

# ------------------------------------------------------------------ the scenario
setup() {
  [ "$(id -u)" = 0 ] || die "run as root on controlplane"
  edge true || die "cannot ssh to $EDGE"
  command -v kubectl >/dev/null || die "kubectl not found"
  [ -d "$ROOT/rnoci" ] && [ -f "$ROOT/lab/relay.py" ] || die "run lab.sh from a full copy of the repository"
  clean quiet
  mkdir -p $C
  case $(uname -m) in x86_64) ARCH=amd64; A=x86_64;; aarch64) ARCH=arm64; A=arm64;; *) die "unsupported CPU";; esac

  title "1/5 Install Reticulum on both nodes (about a minute)"
  edge "mkdir -p $E" && scp -q "$0" "$EDGE:$E/lab.sh" || die "cannot copy files to $EDGE"
  on venv > $C/edge-install.log 2>&1 & local job=$!
  _venv > $C/install.log 2>&1 || die "install failed here, see $C/install.log"
  wait $job || die "install failed on $EDGE, see $C/edge-install.log"
  dpkg -s busybox-static >/dev/null 2>&1 || {
    apt-get -o DPkg::Lock::Timeout=180 update -qq >/dev/null 2>&1
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=180 install -y -qq busybox-static >> $C/install.log 2>&1
  } || die "could not install busybox-static, see $C/install.log"
  ok "rns $RNS_VERSION on both nodes"

  title "2/5 Start the central registry (stand-in for Harbor)"
  curl -fsSL "https://github.com/distribution/distribution/releases/download/v2.8.3/registry_2.8.3_linux_$ARCH.tar.gz" | tar xz -C $C registry || die "registry download failed"
  curl -fsSL "https://github.com/google/go-containerregistry/releases/download/v0.20.2/go-containerregistry_Linux_$A.tar.gz" | tar xz -C $C crane || die "crane download failed"
  printf 'version: 0.1\nlog: {level: warn}\nstorage: {filesystem: {rootdirectory: %s/registry-data}}\nhttp: {addr: 127.0.0.1:5001}\n' $C > $C/registry.yml
  spawn $C registry $C/registry serve $C/registry.yml
  wait_for 20 curl -fs http://127.0.0.1:5001/v2/ || die "registry did not start, see $C/registry.log"
  make_base && make_image v1 || die "could not build the test image"
  ok "registry on 127.0.0.1:5001, not reachable from $EDGE"

  title "3/5 Start the rnoci gateway"
  cp -r "$ROOT/rnoci" "$ROOT/lab/relay.py" $C/
  mkdir -p $C/rns; printf '[reticulum]\nshare_instance = No\nenable_transport = No\n[interfaces]\n[[radio]]\ntype = TCPServerInterface\nenabled = Yes\nlisten_ip = 0.0.0.0\nlisten_port = 4242\n' > $C/rns/config
  scp -qr $C/rnoci $C/relay.py $C/crane "$EDGE:$E/"
  local host; host=$(ssh -G "$EDGE" | awk '$1=="hostname"{print $2}')
  CENTRAL_IP=$(python3 -c "import socket,sys; print(socket.create_connection((sys.argv[1],22)).getsockname()[0])" "$host")
  EDGE_IP=$(python3 -c "import socket,sys; print(socket.gethostbyname(sys.argv[1]))" "$host")
  local id; id=$(on id | tail -1); [ ${#id} = 32 ] || die "no identity from $EDGE: $id"
  spawn $C gateway env PYTHONPATH=$C $LAB/venv/bin/python -u -m rnoci gateway --config $C/rns --data $C/data \
    --registry http://127.0.0.1:5001 --allow "$id" --track lab/web:live --poll 3 --announce-gap 3
  wait_for 60 gateway_log "gateway address" || die "gateway did not start, see $C/gateway.log"
  local gw; gw=$(grep -o 'address: [0-9a-f]*' $C/gateway.log | head -1 | cut -d' ' -f2)
  ok "gateway $gw allows only the identity of $EDGE"

  title "4/5 Give the edge site a small Kubernetes role: update one deployment"
  kubectl apply -f - >/dev/null <<EOF || die "kubectl apply failed"
apiVersion: v1
kind: ServiceAccount
metadata: {name: rnoci-edge, namespace: default}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {name: rnoci-edge, namespace: default}
rules:
- {apiGroups: [apps], resources: [deployments], resourceNames: [web], verbs: [get, patch]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {name: rnoci-edge, namespace: default}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: Role, name: rnoci-edge}
subjects: [{kind: ServiceAccount, name: rnoci-edge, namespace: default}]
EOF
  local server ca token
  server=$(kubectl config view --minify --raw -o jsonpath='{.clusters[0].cluster.server}')
  ca=$(kubectl config view --minify --raw --flatten -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
  token=$(kubectl create token rnoci-edge --duration=8h) || die "no token"
  (umask 077; printf 'apiVersion: v1\nkind: Config\ncurrent-context: edge\nclusters: [{name: c, cluster: {server: "%s", certificate-authority-data: "%s"}}]\nusers: [{name: u, user: {token: "%s"}}]\ncontexts: [{name: edge, context: {cluster: c, user: u, namespace: default}}]\n' "$server" "$ca" "$token" > $C/edge.kubeconfig)
  cat > $C/on-update.sh <<EOF
#!/bin/bash
# Called by the rnoci proxy for every signed update. Deploys the exact digest that was announced.
[ "\$RNOCI_REPO:\$RNOCI_TAG" = lab/web:live ] || exit 0
PATH=\$PATH:$E:/usr/local/bin kubectl --kubeconfig $E/edge.kubeconfig set image deployment/web web=localhost:5000/lab/web@\$RNOCI_DIGEST
EOF
  chmod 700 $C/on-update.sh
  echo "$gw" > $C/gateway.id; echo "$CENTRAL_IP" > $C/central_ip
  scp -pq $C/on-update.sh $C/edge.kubeconfig $C/central_ip "$EDGE:$E/" && scp -q $C/gateway.id "$EDGE:$E/gateway"
  edge "command -v kubectl >/dev/null" || scp -pq "$(readlink -f "$(command -v kubectl)")" "$EDGE:$E/kubectl"
  edge "command -v crictl >/dev/null" || die "crictl not found on $EDGE"
  ok "role ready"

  title "5/5 Open the link between the two sites"
  on trust; on radio 20000000; on proxy fast
  say "The first start computes a proof-of-work stamp. On a small VM this can take a few minutes."
  local t; t=$(now)
  for _ in $(seq 60); do edge "curl -fs -m 25 http://localhost:5000/v2/_catalog" 2>/dev/null | grep -q lab/web && break; sleep 3; done
  edge "curl -fs -m 25 http://localhost:5000/v2/_catalog" | grep -q lab/web || die "no link yet. See: tail $C/gateway.log, and on $EDGE: tail $E/proxy.log"
  printf 'CENTRAL_IP=%s\nEDGE_IP=%s\nARCH=%s\n' "$CENTRAL_IP" "$EDGE_IP" "$ARCH" > $C/ready
  ok "$EDGE sees the registry through Reticulum (waited $(since "$t") s)"
  on pull localhost:5000/lab/base:v1 > $C/pull.out 2>&1 && ok "containerd on $EDGE can pull from the proxy" || bad "containerd cannot pull: $(tail -1 $C/pull.out)"
  echo; say "Next: ${B}bash lab.sh deploy${N}"
}

deploy() {
  ready; title "Deploy: Kubernetes on $EDGE pulls through Reticulum"
  say "The image name is localhost:5000/..., which is the rnoci proxy on $EDGE."
  local t; t=$(now)
  kubectl apply -f - <<EOF || die "kubectl apply failed"
apiVersion: apps/v1
kind: Deployment
metadata: {name: web, namespace: default}
spec:
  replicas: 1
  strategy: {type: Recreate}
  selector: {matchLabels: {app: web}}
  template:
    metadata: {labels: {app: web}}
    spec:
      nodeSelector: {kubernetes.io/hostname: $EDGE}
      hostNetwork: true
      terminationGracePeriodSeconds: 1
      containers:
      - {name: web, image: "localhost:5000/lab/web:v1", imagePullPolicy: IfNotPresent}
EOF
  wait_for 180 page_is v1 && ok "running after $(since "$t") s: $(page)" || bad "not running, try: kubectl describe pod -l app=web"
  show kubectl get pods -l app=web -o wide
  echo; say "Next: ${B}bash lab.sh update${N}"
}

update() {
  ready; title "Update: push at the central site, the edge site deploys it by itself"
  local v t; v=v$(date +%H%M%S); t=$(now)
  make_image "$v" || die "push failed"
  say "Pushed $v to the central registry. Nobody runs kubectl from here on."
  if wait_for 120 page_is "$v"; then ok "live after $(since "$t") s: $(page)"; else bad "the edge site did not update"; fi
  edge "grep UPDATE $E/proxy.log | tail -1"
  show kubectl get deployment web -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}'
  echo; say "Next: ${B}bash lab.sh cut${N}"
}

cut_link() {
  ready; title "Cut: the link drops in the middle of a 40 MB download"
  local tag t job; tag=v$(date +%H%M%S); make_blob big "$tag" 40000000 || die "push failed"
  t=$(now); on pull localhost:5000/lab/big:"$tag" > $C/pull.out 2>&1 & job=$!
  sleep 6; on radio off; say "$(date +%T)  link cut, $(edge "cat $E/data/cache/partial/* 2>/dev/null | wc -c") bytes received so far"
  sleep 8; on radio 20000000; say "$(date +%T)  link back"
  if wait $job; then ok "download finished, containerd accepted the digest"; else bad "$(tail -2 $C/pull.out)"; fi
  edge "tail -8 $E/proxy.log"
  echo; say "Next: ${B}bash lab.sh offline${N}"
}

offline() {
  ready; title "Offline: no link at all"
  on radio off; sleep 2; say "Link is down."
  say "${B}a) The pod dies and its image is gone from the node${N}"
  kubectl scale deployment web --replicas=0 >/dev/null; kubectl wait --for=delete pod -l app=web --timeout=60s >/dev/null 2>&1
  on forget
  local t tag; tag=v$(date +%H%M%S); t=$(now); kubectl scale deployment web --replicas=1 >/dev/null
  wait_for 120 page && ok "running again after $(since "$t") s from the edge cache: $(page)" || bad "the pod did not come back"
  say "${B}b) The edge site pushes its own image${N}"
  on field_push "$tag"; say "rnoci queue on $EDGE:"; on queue
  central_has field/report "$tag" && bad "the central registry already has it, the link was not down" || ok "accepted on $EDGE, central registry does not have it yet"
  say "${B}c) The link returns${N}"
  t=$(now); on radio 20000000
  wait_for 120 central_has field/report "$tag" && ok "delivered by itself after $(since "$t") s" || bad "not delivered"
  echo; say "Next: ${B}bash lab.sh lora${N}"
}

lora() {
  ready; title "LoRa speed: the same update at 5470 bit/s"
  on radio 5470; on proxy lora
  say "Opening the link at LoRa speed..."
  for _ in $(seq 20); do edge "curl -fs -m 25 http://localhost:5000/v2/lab/web/tags/list" >/dev/null 2>&1 && break; sleep 3; done
  sleep 3; local before after v t; before=$(edge "cat $E/radio.bytes")
  v=v$(date +%H%M%S); t=$(now); make_image "$v" || die "push failed"
  if wait_for 240 page_is "$v"; then ok "live after $(since "$t") s: $(page)"; else bad "the edge site did not update"; fi
  sleep 2; after=$(edge "cat $E/radio.bytes")
  say "Sent over the air: $((after - before)) bytes. The $(( $(stat -c %s $C/base.tar) / 1000 )) KB base layer was not sent again."
  on radio 20000000; on proxy fast
  echo; say "Next: ${B}bash lab.sh security${N}"
}

security() {
  ready; title "Security: a stranger, then a damaged image"
  wait_for 90 edge "curl -fs -m 25 http://localhost:5000/v2/_catalog" || die "no link, see: bash lab.sh logs"
  say "${B}a) A client that is not on the access list asks for the image${N}"
  local answer tag digest file; answer=$(on stranger); echo "   $answer" | cut -c1-200
  case $answer in *DENIED*) ok "refused";; *) bad "expected DENIED";; esac
  say "${B}b) Someone changes a layer on the central disk${N}"
  tag=v$(date +%H%M%S); make_blob evil "$tag" 300000 || die "push failed"
  digest=$($C/crane manifest 127.0.0.1:5001/lab/evil:"$tag" | python3 -c 'import json,sys; print(json.load(sys.stdin)["layers"][-1]["digest"][7:])')
  file=$C/registry-data/docker/registry/v2/blobs/sha256/${digest:0:2}/$digest/data
  printf 'HACKED' | dd of="$file" bs=1 seek=1000 conv=notrunc 2>/dev/null
  if on pull localhost:5000/lab/evil:"$tag" > $C/pull.out 2>&1; then bad "the damaged image was accepted"
  else ok "refused"; edge "grep damaged $E/proxy.log | tail -1"; fi
  echo; say "Done. Look around with ${B}bash lab.sh logs${N}, remove everything with ${B}bash lab.sh clean${N}"
}

logs() {
  title "gateway (controlplane)"; tail -n 25 $C/gateway.log 2>/dev/null
  title "proxy ($EDGE)"; edge "tail -n 40 $E/proxy.log 2>/dev/null"
  title "pushes waiting on $EDGE"; on queue
}

clean() {
  halt $C gateway; halt $C registry
  edge "[ -f /opt/rnoci-lab/edge/lab.sh ] && { bash /opt/rnoci-lab/edge/lab.sh _stop; bash /opt/rnoci-lab/edge/lab.sh _forget; rm -rf /opt/rnoci-lab/edge; }" 2>/dev/null
  kubectl delete deployment/web role/rnoci-edge rolebinding/rnoci-edge serviceaccount/rnoci-edge --ignore-not-found >/dev/null 2>&1
  rm -rf /opt/rnoci-lab/central
  [ "$1" = quiet ] || ok "removed (the Python environment in $LAB/venv stays)"
}

all() {
  local step; for step in setup deploy update cut offline lora security; do
    bash "$0" $step || { echo; die "step '$step' failed"; }; done
}

usage() {
  cat <<EOF
${B}rnoci lab${N}, run on controlplane:

  bash lab.sh setup      install and connect the two sites
  bash lab.sh deploy     Kubernetes on $EDGE pulls an image through Reticulum
  bash lab.sh update     push at the central site, the edge deploys it by itself
  bash lab.sh cut        cut the link in the middle of a download
  bash lab.sh offline    restart a pod and push an image with no link
  bash lab.sh lora       send an update at LoRa speed
  bash lab.sh security   a stranger and a damaged image are refused

  bash lab.sh all        everything above in one go
  bash lab.sh logs       show what both sides did
  bash lab.sh clean      remove the lab
EOF
}

FAILED=0
case ${1:-help} in
  setup|deploy|update|offline|lora|security|logs|clean|all) "$1" ;;
  cut) cut_link ;;
  _venv|_id|_radio|_proxy|_pull|_forget|_queue|_trust|_field_push|_stranger|_stop) f=$1; shift; "$f" "$@"; exit $? ;;
  *) usage ;;
esac
exit $FAILED
