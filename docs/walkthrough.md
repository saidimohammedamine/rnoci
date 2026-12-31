# A full example, step by step

This is a complete run of the rnoci lab on a two-node Kubernetes cluster, with the real output of every step. It was
recorded on 31 December 2026 in a free [Killercoda](https://killercoda.com/playgrounds) playground. You can repeat it in
about 15 minutes.

| Node | Plays | Runs |
|---|---|---|
| `controlplane` | the central site | a registry and the rnoci gateway |
| `node01` | the edge site | the rnoci proxy and a web pod |

A small relay stands in for the radio between them, so the link can be cut or slowed down on demand. Kubernetes itself
keeps its normal network, so you can watch everything with `kubectl`.

1. [The cluster](#1-the-cluster)
2. [Connect the two sites](#2-connect-the-two-sites)
3. [Check that there is no other way in](#3-check-that-there-is-no-other-way-in)
4. [Deploy a pod](#4-deploy-a-pod)
5. [Update it from the central site](#5-update-it-from-the-central-site)
6. [Cut the link during a download](#6-cut-the-link-during-a-download)
7. [Work with no link at all](#7-work-with-no-link-at-all)
8. [Update at LoRa speed](#8-update-at-lora-speed)
9. [Try to break in](#9-try-to-break-in)

## 1. The cluster

```bash
git clone https://github.com/saidimohammedamine/rnoci.git && cd rnoci
kubectl get nodes -o wide
```

![Two ready nodes, controlplane and node01](walkthrough/01-nodes.png)

Two ordinary kubeadm nodes with Kubernetes 1.37 and containerd 2.2. Every command below runs on `controlplane`.

## 2. Connect the two sites

```bash
bash lab.sh setup
```

![The five setup steps, all OK](walkthrough/02-setup.png)

The gateway accepts one identity only, the one that belongs to `node01`.

The last step took 64 seconds here. Reticulum asks for a small proof-of-work before the first connection, and its
duration is partly luck: other runs took between 44 seconds and 4 minutes.

## 3. Check that there is no other way in

```bash
. /opt/rnoci-lab/central/ready
ssh node01 "curl -sS -m 3 http://$CENTRAL_IP:5001/v2/"
```

![curl on node01 fails to connect to the registry](walkthrough/03-hidden.png)

This error is the result we want. The registry listens on the localhost of `controlplane`, so `node01` cannot reach it
over the normal network. Every image in the next steps travels over Reticulum.

## 4. Deploy a pod

```bash
bash lab.sh deploy
kubectl describe pod -l app=web | tail -8
```

![The web pod is running on node01 with an image from localhost:5000](walkthrough/04-deploy.png)

Kubernetes pulled `localhost:5000/lab/web:v1` like any other image. That address is the rnoci proxy on `node01`.

The capture shows the command run a second time, which is why it says `unchanged`. On the first run the pod was up after
1 second, because `setup` had already brought the base layer over as a test.

## 5. Update it from the central site

```bash
bash lab.sh update
```

![The new version is live after 6 seconds](walkthrough/05-update.png)

A new version was pushed to the central registry, and the edge site was running it **6 seconds later**. Nobody
typed a `kubectl` command:

1. The gateway noticed that the tag `live` had moved.
2. It announced one signed message: `lab/web:live` now points to `sha256:641d…`.
3. The proxy on `node01` ran its update command, which deployed exactly that digest.
4. containerd asked for the image. Only two small blobs were missing, 606 bytes together.

## 6. Cut the link during a download

```bash
bash lab.sh cut
```

![The download survives an 8 second cut](walkthrough/06-cut.png)

The link went down after 9 MB of a 40 MB layer and came back 8 seconds later. The proxy reconnected and fetched the rest,
and containerd accepted the digest. For Kubernetes the pull only took a little longer.

The log lines from 12:59 belong to the previous step.

## 7. Work with no link at all

```bash
bash lab.sh offline
ssh node01 "tail -6 /opt/rnoci-lab/edge/proxy.log"
```

![A pod restarts and a push is accepted with no link, then the push is delivered](walkthrough/07-offline.png)

- **The pod restarts.** Its image was deleted from the node while the link was down. It was running again after 1 second,
  from the rnoci cache.
- **A push is accepted.** `rnoci queue` shows it waiting, and the central registry does not have it yet.
- **The push delivers itself.** It arrived 22 seconds after the link returned. The log shows that almost all of that time
  went into finding the gateway again. The delivery itself took less than a second.

The line about `StreamImages` is a harmless notice from `crictl`.

## 8. Update at LoRa speed

```bash
bash lab.sh lora
```

![An update at 5470 bit/s is live after 9 seconds](walkthrough/08-lora.png)

The relay now passes 5470 bits per second, about what LoRa offers at SF7 and 125 kHz. The same kind of update as in
step 5 was live after **9 seconds and 3744 bytes**, because the 2.1 MB base layer was already at the edge.

## 9. Try to break in

```bash
bash lab.sh security
```

![An unknown client and a damaged layer are both refused](walkthrough/09-security.png)

- **An unknown client** asked for an image. The gateway answered `DENIED`, because its identity is not on the list.
- **A damaged layer** was planted on the registry's disk. The proxy compared the SHA-256, threw the layer away, and the
  pull failed.

## Clean up

```bash
bash lab.sh clean
```

## What this run does not show

- **A real radio.** The relay limits the speed, but it loses no packets and has no airtime limit. Real LoRa will be slower.
- **A real Harbor.** The lab uses a plain OCI registry without a login.
- **Several edge sites.** There is one gateway and one proxy.

These are open tasks. If you have two RNode boards or a Harbor,
[your test report is welcome](../README.md#where-you-can-help).
