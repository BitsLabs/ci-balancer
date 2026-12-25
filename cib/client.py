"""Sends one request to the service and returns its answer."""
import json
import os
import select
import socket
import time
import unicodedata

from . import config

VERSION = 1


class ServiceError(Exception):
    pass


def ask(op, patience=0, **request):
    """patience: seconds to keep trying while the service restarts. Only for requests that are safe to repeat."""
    end = time.monotonic() + patience
    while True:
        try:
            return ask_once(op, request)
        except ServiceError as e:
            if not getattr(e, "gone", False) or time.monotonic() >= end:
                raise
            time.sleep(0.5)


def ask_once(op, request):
    path = os.path.join(config.home(), "socket")
    try:
        s = socket.socket(socket.AF_UNIX)
    except PermissionError:
        raise blocked(path)
    with s:
        try:
            s.connect(path)
        except PermissionError:
            raise blocked(path)
        except (FileNotFoundError, ConnectionRefusedError):
            e = ServiceError("the balancer is not running. Start it with: systemctl --user start cib")
            e.gone = True
            raise e
        try:
            s.sendall(json.dumps(dict(request, v=VERSION, op=op)).encode() + b"\n")
            line = b""
            while not line.endswith(b"\n"):
                # Look up every second: a signal that comes just before a wait is only noticed after it.
                if select.select([s], [], [], 1)[0]:
                    piece = s.recv(1 << 16)
                    if not piece:
                        break
                    line += piece
        except OSError:
            line = b""
    if not line.endswith(b"\n"):
        e = ServiceError("the balancer went away before it answered; look with: cib list --here")
        e.gone = e.sent = True
        raise e
    reply = json.loads(line)
    if "error" in reply:
        raise ServiceError(reply["error"])
    return reply["ok"]


def here():
    """The current folder."""
    try:
        return os.getcwd()
    except FileNotFoundError:
        raise ServiceError("this folder no longer exists")


def plain(text, keep="", kinds=("Cc", "Cf", "Cs", "Zl", "Zp")):
    """Without anything that controls a terminal, hides, or starts a line unseen."""
    return "".join("?" if c not in keep and unicodedata.category(c) in kinds else c for c in text)


def blocked(path):
    return ServiceError("this agent's sandbox does not allow the balancer's socket (%s). "
                        "Allow it, or run cib outside the sandbox. This is not a CI result" % path)
