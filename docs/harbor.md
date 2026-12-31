# Use rnoci with Harbor

The gateway logs in to Harbor with a robot account. The password stays on the gateway, and the edge sites never see it.

## Create the robot account

In Harbor, open your project, then **Robot Accounts > New Robot Account**. It needs two permissions on **Repository**:
**Pull** and **Push**. Harbor shows the secret once, so copy it.

```bash
export REGISTRY_USER='robot$edge+rnoci'      # single quotes, because of the $
export REGISTRY_PASSWORD='the secret'
rnoci gateway --registry https://harbor.example.lan --allow <client identity>
```

If Harbor uses a private CA, add `--ca-file /path/to/ca.crt`.

At the edge, put the project name after the proxy address: `docker push localhost:5000/edge/myapp:v1`.

## Test it

`lab/harbor.sh` runs a gateway and a proxy on one machine, against your Harbor. It pushes and pulls a small image, pushes
again while the gateway is off, and checks the digests in Harbor. You need Docker and
[an installed rnoci](../README.md#install).

```bash
bash lab/harbor.sh https://harbor.example.lan edge
```

Please [tell us the result](https://github.com/saidimohammedamine/rnoci/issues/6), with your Harbor version.

## No Harbor yet? Run one on your machine

You need Docker with Compose, about 6 GB of free disk space and 4 GB of memory. The download is 700 MB.

```bash
mkdir -p ~/harbor-test && cd ~/harbor-test
curl -fLO https://github.com/goharbor/harbor/releases/download/v2.15.2/harbor-offline-installer-v2.15.2.tgz
tar xzf harbor-offline-installer-v2.15.2.tgz && cd harbor
sed -e 's/^hostname: .*/hostname: harbor.test/' \
    -e 's/^  port: 80$/  port: 8080/' \
    -e '/^https:/,/^  private_key:/s/^/#/' \
    -e "s#^data_volume: .*#data_volume: $PWD/data#" harbor.yml.tmpl > harbor.yml
echo "127.0.0.1 harbor.test" | sudo tee -a /etc/hosts
sudo ./install.sh
```

Harbor is now at `http://harbor.test:8080`, with the user `admin` and the default password `Harbor12345`. Keep it on
your own machine: it has no HTTPS and a well-known password. These commands create a project and a robot account:

```bash
HARBOR=http://harbor.test:8080
until curl -fs $HARBOR/api/v2.0/ping; do sleep 2; done      # Harbor needs up to a minute to start
curl -f -u admin:Harbor12345 -X POST $HARBOR/api/v2.0/projects -H 'Content-Type: application/json' \
  -d '{"project_name": "edge", "public": false}'
curl -fs -u admin:Harbor12345 -X POST $HARBOR/api/v2.0/robots -H 'Content-Type: application/json' -d '{
  "name": "rnoci", "level": "project", "duration": 30,
  "permissions": [{"kind": "project", "namespace": "edge", "access": [
    {"resource": "repository", "action": "pull"}, {"resource": "repository", "action": "push"}]}]}' > robot.json
export REGISTRY_USER='robot$edge+rnoci'
export REGISTRY_PASSWORD="$(python3 -c 'import json; print(json.load(open("robot.json"))["secret"])')"
```

To remove it all: `sudo docker compose down` in `~/harbor-test/harbor`, delete `~/harbor-test`, and take `harbor.test` out
of `/etc/hosts`.

## When Harbor refuses a push

Docker shows Harbor's own message, for example when a project is full or a tag is immutable. If the message says that the
registry does not allow this for the gateway's account, check the robot's secret, its expiry date and its permissions.
A push that was refused after Docker had already finished shows up in `rnoci queue` as `refused`.
