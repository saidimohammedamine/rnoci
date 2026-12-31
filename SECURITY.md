# Security

rnoci is a proof of concept. It has had no independent security review, so do not rely on it in production.

## Report a vulnerability

Please do not open a public issue. Use GitHub's private form instead: open the **Security** tab of this repository and
choose **Report a vulnerability**. Include the version, the steps to reproduce, and what an attacker would gain.

This is maintained by one person in spare time. You can expect a first answer within two weeks.

## What rnoci protects

- Only identities added with `--allow` can push or pull, unless `--public-read` is set.
- The SHA-256 of every layer is checked by the gateway and by the proxy.
- Tag updates are signed with the gateway's Reticulum identity.
- The link between proxy and gateway is encrypted by Reticulum.
- The registry password stays on the gateway.

## Known gaps

These are not secrets, so please do not report them as vulnerabilities. Help is welcome.

- A compromised gateway can announce a bad image. Publisher signatures are planned.
- After a restart, the proxy no longer remembers which updates it has seen, so an old one could be replayed.
- An allowed client can push to every repository that the gateway's registry account can write to.
- An allowed client can fill the gateway's disk. There are no quotas.
- Repository and tag names in updates are signed but not encrypted. Use `--private` to leave them out.
- Identities are stored as plain files, readable by their owner only.
- The proxy has no login. Keep it on localhost.
