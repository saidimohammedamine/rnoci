"""The command line: rnoci id | gateway | proxy | watch | queue"""

import argparse
import os
import re
import time

import RNS

from rnoci import __version__
from rnoci.common import load_identity, log
from rnoci.gateway import run_gateway
from rnoci.outbox import list_queue
from rnoci.proxy import run_proxy
from rnoci.updates import UpdateListener


def reticulum_address(text):
    if not re.fullmatch(r"[0-9a-f]{32}", text):
        raise argparse.ArgumentTypeError("expected 32 hexadecimal characters")
    return text


def run_id(args):
    print(load_identity(os.path.join(args.data, "client.identity")).hash.hex())


def run_queue(args):
    list_queue(args.data)


def run_watch(args):
    RNS.Reticulum(args.config, loglevel=args.loglevel)
    RNS.Transport.register_announce_handler(UpdateListener(args.gateway, args.exec))
    log("waiting for updates")
    while True:
        time.sleep(3600)


def build_parser():
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--config", help="Reticulum config folder (default: ~/.reticulum)")
    shared.add_argument("--data", default=os.path.expanduser("~/.rnoci"), help="where rnoci keeps its files")
    shared.add_argument("--loglevel", type=int, default=2, help="Reticulum log level, 0 to 7")

    parser = argparse.ArgumentParser(prog="rnoci", description="docker push and pull over Reticulum")
    parser.add_argument("--version", action="version", version=f"rnoci {__version__}")
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    def add_command(name, function, help):
        command = commands.add_parser(name, parents=[shared], help=help, description=help)
        command.set_defaults(function=function)
        return command

    add_command("id", run_id, "print the identity of this machine")
    add_command("queue", run_queue, "list pushes that are waiting or were refused")

    gateway = add_command("gateway", run_gateway, "run next to the registry")
    gateway.add_argument("--registry", default="http://127.0.0.1:5001", help="registry or Harbor URL")
    gateway.add_argument("--allow", action="append", default=[], type=reticulum_address, metavar="IDENTITY",
                         help="client that may push and pull (repeat for more)")
    gateway.add_argument("--public-read", action="store_true", help="let anyone on the mesh pull")
    gateway.add_argument("--private", action="store_true", help="leave tag updates out of announces")
    gateway.add_argument("--track", action="append", default=[], metavar="REPO:TAG",
                         help="also announce this tag when it changes in the registry itself")
    gateway.add_argument("--poll", type=int, default=30, help="seconds between checks of tracked tags")
    gateway.add_argument("--announce-every", type=int, default=1800, help="seconds between routine announces")
    gateway.add_argument("--announce-gap", type=int, default=5, help="minimum seconds between announces")
    gateway.add_argument("--ca-file", help="CA certificate, for a registry with a private CA")

    proxy = add_command("proxy", run_proxy, "run next to docker")
    proxy.add_argument("--listen", default="127.0.0.1:5000")
    proxy.add_argument("--patience", type=int, default=3600,
                       help="seconds to keep trying when the link drops in the middle of a pull")

    watch = add_command("watch", run_watch, "print tag updates as they arrive")

    for command in (proxy, watch):
        command.add_argument("--gateway", required=True, type=reticulum_address, help="gateway address")
        command.add_argument("--exec", metavar="COMMAND",
                             help="run on each update, with RNOCI_REPO, RNOCI_TAG and RNOCI_DIGEST set")
    return parser


def main():
    args = build_parser().parse_args()
    try:
        args.function(args)
    except KeyboardInterrupt:
        pass
