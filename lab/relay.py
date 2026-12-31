"""Stand-in for the radio: a TCP relay with a speed limit shared by both directions.
usage: relay.py LISTEN_PORT TARGET_HOST TARGET_PORT BITS_PER_SECOND COUNTER_FILE"""
import socket, sys, threading, time

port, host, target, speed, counter = int(sys.argv[1]), sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), sys.argv[5]
slow = speed < 100_000
air, total = threading.Lock(), 0


def pump(source, sink):
    global total
    try:
        while data := source.recv(64 if slow else 65536):
            with air:
                time.sleep(len(data) * 8 / speed)
                total += len(data)
            sink.sendall(data)
    except OSError:
        pass
    for end in (source, sink):
        try:
            end.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def count():
    while True:
        with open(counter, "w") as handle:
            handle.write(str(total))
        time.sleep(1)


server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", port))
server.listen()
threading.Thread(target=count, daemon=True).start()
while True:
    near, _ = server.accept()
    try:
        far = socket.create_connection((host, target), timeout=10)
        far.settimeout(None)
    except OSError:
        near.close()
        continue
    for end in (near, far):
        end.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if slow:
            end.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2048)
            end.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
    threading.Thread(target=pump, args=(near, far), daemon=True).start()
    threading.Thread(target=pump, args=(far, near), daemon=True).start()
