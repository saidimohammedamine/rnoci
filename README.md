# rnoci

**Push and pull container images without the internet, over [Reticulum](https://reticulum.network).**

[![tests](https://github.com/saidimohammedamine/rnoci/actions/workflows/tests.yml/badge.svg)](https://github.com/saidimohammedamine/rnoci/actions/workflows/tests.yml)

`docker push` and Kubernetes image pulls keep working at a remote site when the connection drops. rnoci stores what it
cannot send, resumes what was cut, and deploys updates announced in messages small enough for a LoRa radio.

> **Status: experimental proof of concept.** Tested on a two-node Kubernetes cluster with a simulated radio. Not yet
> tested with real LoRa hardware or a real Harbor, and not security reviewed. Please don't use it in production.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/architecture-dark.svg">
    <img src="docs/architecture-light.svg" width="960" alt="Docker or Kubernetes at the edge site talks to the rnoci proxy. The proxy reaches the rnoci gateway at the central site over Reticulum, and the gateway talks to Harbor or any OCI registry.">
  </picture>
</p>

Solid parts work today and dashed parts are planned. Each number is open work: pick one in
[Where you can help](#where-you-can-help).

rnoci does not replace Harbor or any other registry. It connects one to places without a dependable network.

## Try it in a browser

You need a free [Killercoda](https://killercoda.com/playgrounds) Kubernetes playground, which has two nodes. On
`controlplane`:

```bash
git clone https://github.com/saidimohammedamine/rnoci.git && cd rnoci
bash lab.sh setup       # a few minutes, mostly a proof-of-work that Reticulum asks for
bash lab.sh deploy      # Kubernetes pulls an image through Reticulum
bash lab.sh offline     # cut the link, then restart a pod and push an image anyway
bash lab.sh lora        # send an update at LoRa speed
```

`bash lab.sh help` lists the other steps. The **[full example](docs/walkthrough.md)** shows all of them with their real
output. This is `bash lab.sh offline`:

[![With no link, a pod restarts and a push is accepted. When the link returns, the push delivers itself.](docs/walkthrough/07-offline.png)](docs/walkthrough.md#7-work-with-no-link-at-all)

## What works today

- **Push while offline.** The proxy stores the image and delivers it when the link returns.
- **Resumable transfers.** A dropped link costs one small part, not the whole layer.
- **Local cache.** A pod can restart from cached layers with no link at all.
- **Only missing layers travel.** An update that changed one small layer sends only that layer.
- **Signed updates.** `repo:tag -> digest` changes are announced to the mesh and can trigger a command.
- **Access list.** Clients are known by their Reticulum identity, and the default is to refuse.
- **Integrity.** The SHA-256 of every layer is checked at both ends.

## Install

You need Python 3.10 or later on both machines.

```bash
git clone https://github.com/saidimohammedamine/rnoci.git && cd rnoci
python3 -m venv .venv                  # on Ubuntu, first: apt install python3-venv
source .venv/bin/activate
pip install .
```

Use the same `rns` version on both sides. Versions that are far apart cannot talk to each other.

With Reticulum's default configuration, machines on the same Wi-Fi or Ethernet find each other. For LoRa (RNode boards)
or TCP, add an [interface](https://reticulum.network/manual/interfaces.html) to `~/.reticulum/config`.

**1. At the edge**, print this machine's identity:

```bash
rnoci id
```

**2. Next to the registry**, start the gateway and allow that identity. It prints its own address:

```bash
export REGISTRY_USER='robot$edge+rnoci'     # only if the registry needs a login
export REGISTRY_PASSWORD='...'
rnoci gateway --registry https://harbor.example.lan --allow <client identity>
```

[Use rnoci with Harbor](docs/harbor.md) explains the robot account and has a one-command test.

**3. Back at the edge**, start the proxy and use it like any registry:

```bash
rnoci proxy --gateway <gateway address>

docker push localhost:5000/library/myapp:v1
docker pull localhost:5000/library/myapp:v1
```

### "Pushed" does not always mean "delivered"

Docker gives up when a registry stays silent for 30 seconds, so the proxy cannot keep it waiting on a slow link. It
answers once the image is safe on the local disk, writes `QUEUED` to its log, and delivers in the background. To see
what is still waiting, or was refused:

```bash
rnoci queue
```

### Kubernetes

Run the proxy on the node and use `localhost:5000/...` as the image name. If pulls fail with `first record does not look
like a TLS handshake`, containerd is trying HTTPS. Create `/etc/containerd/certs.d/localhost:5000/hosts.toml` on that
node, no restart needed:

```toml
server = "http://localhost:5000"

[host."http://localhost:5000"]
  capabilities = ["pull", "resolve"]
```

This needs `config_path = "/etc/containerd/certs.d"` in the containerd configuration.

### Deploy updates by themselves

Tell the gateway which tag to watch, and give the proxy a command to run:

```bash
rnoci gateway ... --track library/myapp:live
rnoci proxy ... --exec ./examples/on-update.sh
```

The command receives `RNOCI_REPO`, `RNOCI_TAG` and `RNOCI_DIGEST`. See [`examples/on-update.sh`](examples/on-update.sh).

## Test results

Killercoda playground, kubeadm, containerd 2.2.1, 31 December 2026. A TCP relay stood in for the radio. The
[full example](docs/walkthrough.md) has the output behind each number.

| Test | Result |
|---|---|
| Push a new version at the central site | live at the edge after 6 s, without `kubectl` |
| Cut the link for 8 s during a 40 MB pull | resumed at 9 MB, digest correct |
| Restart a pod with the link down and its image deleted | running after 1 s, from the cache |
| Push from the edge with the link down | delivered 22 s after the link returned |
| Update at 5470 bit/s, base layer already there | live after 9 s, 3744 bytes sent |
| Client that is not on the access list | refused |
| Layer altered on the registry's disk | refused |

5470 bit/s is about what LoRa offers at SF7 and 125 kHz. The relay had no packet loss and no airtime limit, so real
radios will be slower. At that speed a 12 KB image takes 26 seconds and a 60 KB layer takes about 2 minutes, so LoRa suits
updates and small layers, not base images.

## Limits

- Today everything travels over Reticulum, large layers included.
- An allowed client can push to every repository that the gateway's registry account can write to.
- With the link down, pulling a tag returns the last version the proxy knows. Pull by digest when it matters.
- Repository and tag names in updates are visible to the whole mesh, unless you start the gateway with `--private`.
- The proxy has no login. Keep it on localhost.
- The cache is never cleaned.

[SECURITY.md](SECURITY.md) lists the known security gaps and how to report a new one.

## Why I built this

I spent some time with [Harbor Satellite](https://satellite.container-registry.com/) and ran it locally. One question
stayed with me: when the connection is gone, how does the edge site know that a new version exists?

Then I saw a post about Columba, an app that sends messages over Reticulum without the internet. If a message can travel
over a radio, so can the news that an image has changed. That news is tiny: "this tag now points to this digest".

So I built a proxy, a gateway, and one small signed message between them.

## Vision: infrastructure without internet

Ships, research stations and towns with frequent outages can run containers, but the images still come from a registry
somewhere else. I want to find out how far container infrastructure can go without the global internet.

| | |
|---|---|
| **Today** | One edge site pushes and pulls through one gateway, and keeps working while the link is down |
| **Next** | Neighbouring sites share layers, and large layers take the fastest road available |
| **Long term** | Groups of disconnected sites build, exchange and run workloads on their own |

The hard parts are still open: very little bandwidth, trust without a central authority, and agreeing on the latest
version when sites rarely meet. If those problems interest you, [come and work on them](CONTRIBUTING.md).

## Where you can help

The numbers match the picture at the top.

| | Part | What is missing | Start in |
|---|---|---|---|
| **[1](https://github.com/saidimohammedamine/rnoci/issues/1)** | Update listener | Remember which updates it has seen after a restart | `updates.py` |
| **[2](https://github.com/saidimohammedamine/rnoci/issues/2)** | Outbox | Send refused pushes again with `rnoci queue --retry` | `outbox.py` |
| **[3](https://github.com/saidimohammedamine/rnoci/issues/3)** | Access list | Add or remove a client without restarting the gateway | `gateway.py` |
| **[4](https://github.com/saidimohammedamine/rnoci/issues/4)** | Layer cache | Delete layers that nothing needs any more | `store.py` |
| **[5](https://github.com/saidimohammedamine/rnoci/issues/5)** | Reticulum | Test with two real LoRa radios (RNode boards) | no code needed |
| **[6](https://github.com/saidimohammedamine/rnoci/issues/6)** | Registry | Test with a real Harbor | no code needed |
| **7** | Image policy | Cosign signatures, rollback and freeze protection, an emergency block that works offline | `updates.py`, `proxy.py` |
| **8** | Roles and quotas | Limit what each client can push, and how much | `gateway.py` |
| **9** | Fast road | Separate the core from Reticulum, and send large layers directly over Wi-Fi or LAN | `link.py` |
| **10** | Neighbour sites | Let nearby sites share the layers they already have | `store.py` |

**New here?** 1, 2 and 3 are small changes with one test each. 5 and 6 need hardware or a Harbor instead of code, and a
report of a failure is as useful as a success. For 7 to 10, open an issue first so that we agree on the design.

[CONTRIBUTING.md](CONTRIBUTING.md) gets you from a clone to running tests in a few minutes. The
[technical guide](docs/rnoci-technical-guide.pdf) explains the architecture, the protocol and the security model.

## Author and licence

Created and maintained by **Saidi Mohammed Amine**.

rnoci is licensed under [Apache 2.0](LICENSE). It depends on Reticulum, which is installed separately and has
[its own licence](https://github.com/markqvist/Reticulum/blob/master/LICENSE) with conditions of its own. Read it before
you deploy or redistribute the two together.
