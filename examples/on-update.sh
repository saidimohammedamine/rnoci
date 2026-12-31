#!/bin/bash
# Deploys the exact image that was announced. Use it with:
#   rnoci proxy --gateway <address> --exec ./examples/on-update.sh
#
# rnoci sets RNOCI_REPO, RNOCI_TAG and RNOCI_DIGEST. Change the three names below to match yours.
set -eu

WATCHED=library/myapp:live
DEPLOYMENT=myapp
CONTAINER=myapp

[ "$RNOCI_REPO:$RNOCI_TAG" = "$WATCHED" ] || exit 0
kubectl set image "deployment/$DEPLOYMENT" "$CONTAINER=localhost:5000/$RNOCI_REPO@$RNOCI_DIGEST"
