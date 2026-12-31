# Contributing

Bug reports, test reports and pull requests are all welcome. Reports from real LoRa radios or a real Harbor are
especially useful, even when they fail.

Looking for something to work on? The README lists the open parts under
[Where you can help](README.md#where-you-can-help).

## Set up

```bash
git clone https://github.com/saidimohammedamine/rnoci.git
cd rnoci
python3 -m venv .venv
source .venv/bin/activate
pip install -e . pytest
python -m pytest
```

The tests take under a minute and need no network, Docker or radio. To try the whole system, see `lab.sh` in the README.

## Find your way

Start with `gateway.py` and `proxy.py`. The comment at the top of each file says what it is for.

| File in `rnoci/` | What it does |
|---|---|
| `cli.py` | The command line |
| `proxy.py` | The local registry that docker talks to |
| `gateway.py` | Serves the proxies, checks access, announces tag updates |
| `link.py` | The connection between the two: reconnects and retries |
| `store.py` | Files on disk, and resumable transfers of layers |
| `outbox.py` | Pushes that wait for the link |
| `updates.py` | The format of tag updates, and running a command for each one |
| `registry.py` | A small client for the registry behind the gateway |
| `common.py` | Settings and helpers |

A push goes through `proxy.py`, `outbox.py`, `store.py`, `link.py`, `gateway.py` and `registry.py`, in that order.

## Pull requests

- For anything larger than a small fix, open an issue first so that we agree on the approach.
- Add a test that fails without your change.
- Keep requests between proxy and gateway safe to repeat. That is what makes a dropped link harmless.
- Remember LoRa: every extra byte in an announce costs airtime for the whole network.

Contributions are accepted under the Apache 2.0 licence of this project.
