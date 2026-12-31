#!/bin/bash
# Tests rnoci against a real Harbor, on one machine.
#
#   export REGISTRY_USER='robot$edge+rnoci'
#   export REGISTRY_PASSWORD='the secret of the robot account'
#   bash lab/harbor.sh http://harbor.test:8080 edge
#
# It starts a gateway and a proxy that talk Reticulum over a local TCP link, then pushes and pulls
# a small image. The robot account needs push and pull rights in the project (here: edge).
# docs/harbor.md explains how to create it. For a Harbor with a private CA, also set CA_FILE.

HARBOR=${1%/}
PROJECT=$2
PORT=${PORT:-5000}                           # for the proxy, if something else uses 5000
LINK=${LINK:-4242}                           # for Reticulum
IMAGE=localhost:$PORT/$PROJECT/rnoci-test
FIRST=a$(date +%H%M%S)                       # two tags that Harbor has not seen before
SECOND=b$(date +%H%M%S)
B=$'\e[1m'; G=$'\e[32m'; R=$'\e[31m'; N=$'\e[0m'

title() { echo; echo "${B}== $* ==${N}"; }
say()   { echo "   $*"; }
ok()    { echo "${G} OK  $*${N}"; }
bad()   { echo "${R}FAIL $*${N}"; FAILED=1; }
die()   { echo "${R}STOP $*${N}"; exit 1; }

wait_for() {  # wait_for SECONDS COMMAND...
  local end=$((SECONDS + $1)); shift
  until "$@" >/dev/null 2>&1; do [ $SECONDS -ge $end ] && return 1; sleep 1; done
}

if [ -z "$PROJECT" ] || [ -z "$REGISTRY_USER" ] || [ -z "$REGISTRY_PASSWORD" ]; then
  sed -n '2,10s/^# \{0,1\}//p' "$0"; exit 1
fi
command -v rnoci >/dev/null || die "rnoci is not installed, see Install in the README"
docker info >/dev/null 2>&1 || die "docker is not running, or needs sudo"
curl -s -o /dev/null -m 2 "http://localhost:$PORT/" && die "port $PORT is in use, try: PORT=5055 bash lab/harbor.sh ..."

WORK=$(mktemp -d)
mkdir -p "$WORK/central" "$WORK/edge"
clean_up() {
  kill $GATEWAY $PROXY 2>/dev/null
  docker rmi -f "$IMAGE:$FIRST" "$IMAGE:$SECOND" "$NOT_ALLOWED" >/dev/null 2>&1
  rm -rf "$WORK"
}
trap clean_up EXIT

reticulum_config() {  # reticulum_config FOLDER TYPE HOST_KEY PORT_KEY
  cat > "$1/config" <<EOF
[reticulum]
share_instance = No
enable_transport = No
[interfaces]
[[link]]
type = $2
enabled = Yes
$3 = 127.0.0.1
$4 = $LINK
EOF
}
start_gateway() {
  rnoci gateway --config "$WORK/central" --data "$WORK/central/data" --registry "$HARBOR" --allow "$CLIENT" \
    --announce-gap 3 ${CA_FILE:+--ca-file "$CA_FILE"} >> "$WORK/gateway.log" 2>&1 &
  GATEWAY=$!
}
start_proxy() {
  rnoci proxy --config "$WORK/edge" --data "$WORK/edge/data" --gateway "$ADDRESS" --listen "127.0.0.1:$PORT" \
    >> "$WORK/proxy.log" 2>&1 &
  PROXY=$!
}
harbor() { curl -fs -m 15 ${CA_FILE:+--cacert "$CA_FILE"} "$@"; }
make_image() {  # make_image NAME BYTES
  head -c "$2" /dev/urandom > "$WORK/data"
  tar -C "$WORK" -c data | docker import - "$1" >/dev/null
}
digest_in() { grep -oE 'sha256:[0-9a-f]{64}' | head -1; }
in_harbor() {  # in_harbor TAG
  harbor -I -u "$REGISTRY_USER:$REGISTRY_PASSWORD" "$HARBOR/v2/$PROJECT/rnoci-test/manifests/$1" \
    -H 'Accept: application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json'
}
proxy_ready() {
  curl -s -m 25 -w '%{http_code}' "http://localhost:$PORT/v2/$PROJECT/rnoci-test/tags/list" | grep -qE '(200|404)$'
}

title "1. Connect to $HARBOR"
harbor "$HARBOR/api/v2.0/ping" >/dev/null || die "no Harbor answers at $HARBOR"
harbor -u "$REGISTRY_USER:$REGISTRY_PASSWORD" "$HARBOR/v2/" >/dev/null || die "Harbor refuses this user or password"
reticulum_config "$WORK/central" TCPServerInterface listen_ip listen_port
reticulum_config "$WORK/edge" TCPClientInterface target_host target_port
CLIENT=$(rnoci id --data "$WORK/edge/data" | tail -1)
start_gateway
wait_for 30 grep -q "gateway address" "$WORK/gateway.log" ||
  die "the gateway did not start: $(tail -2 "$WORK/gateway.log")"
ADDRESS=$(grep -oE 'address: [0-9a-f]+' "$WORK/gateway.log" | cut -d' ' -f2)
start_proxy
say "The first connection computes a proof-of-work. This can take a few minutes."
wait_for 400 proxy_ready || die "no answer from Harbor: $(tail -n 3 "$WORK/proxy.log" "$WORK/gateway.log")"
ok "docker -> proxy -> Reticulum -> gateway -> Harbor"

title "2. Push an image through rnoci"
make_image "$IMAGE:$FIRST" 20000000
PUSHED=$(docker push "$IMAGE:$FIRST" 2>&1 | tee "$WORK/push" | digest_in)
[ -n "$PUSHED" ] || die "the push failed: $(tail -1 "$WORK/push")"
wait_for 60 in_harbor "$FIRST" && ok "Harbor has $PROJECT/rnoci-test:$FIRST" || bad "the image is not in Harbor"
[ "$(in_harbor "$FIRST" | digest_in)" = "$PUSHED" ] && ok "same digest: ${PUSHED:0:19}" || bad "wrong digest"

title "3. Pull it back with an empty cache"
docker rmi -f "$IMAGE:$FIRST" >/dev/null 2>&1; kill $PROXY; wait $PROXY 2>/dev/null
rm -rf "$WORK/edge/data/cache"; start_proxy; sleep 2; wait_for 60 proxy_ready
PULLED=$(docker pull "$IMAGE:$FIRST" 2>&1 | digest_in)
[ -n "$PULLED" ] && [ "$PULLED" = "$PUSHED" ] && ok "pulled, same digest" || bad "the pull failed"
say "$(grep received "$WORK/proxy.log" | tail -1)"

title "4. Push while the gateway is off"
kill $GATEWAY; wait $GATEWAY 2>/dev/null
make_image "$IMAGE:$SECOND" 200000
say "Docker waits about 20 seconds before the proxy answers."
docker push "$IMAGE:$SECOND" >/dev/null 2>&1 && ok "docker push succeeded" || bad "docker push failed"
rnoci queue --data "$WORK/edge/data" | sed 's/^/   /'
in_harbor "$SECOND" >/dev/null 2>&1 && bad "Harbor has it, so the gateway was not off" ||
  ok "Harbor does not have it yet"
start_gateway; START=$SECONDS
wait_for 120 in_harbor "$SECOND" && ok "delivered by itself, $((SECONDS - START)) s after the gateway came back" ||
  bad "not delivered"

title "5. Push to a project that the robot may not use"
NOT_ALLOWED=localhost:$PORT/rnoci-not-allowed/test:v1
docker tag "$IMAGE:$SECOND" "$NOT_ALLOWED"
docker push "$NOT_ALLOWED" > "$WORK/push" 2>&1 && bad "Harbor accepted it" || ok "refused: $(tail -1 "$WORK/push")"

echo
harbor -u "$REGISTRY_USER:$REGISTRY_PASSWORD" "$HARBOR/api/v2.0/systeminfo" |
  grep -oE '"harbor_version":"[^"]*"' | sed 's/^/   /'
[ -z "$FAILED" ] && ok "all steps passed" || { bad "something failed, see the logs below"; tail -n 15 "$WORK"/*.log; }
say "The repository $PROJECT/rnoci-test stays in Harbor. Delete it there when you are done."
exit "${FAILED:-0}"
