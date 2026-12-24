"""Web addresses written into the code. `hosts=["https://pay.example.com"]` sends what the code sends there to mockkit's
server, for a test of code nobody wants to change yet; `mysql://db.internal` leads to its MySQL server. The name is
redirected where Python looks it up."""

from __future__ import annotations

import os
import socket
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from .spec import MockError

PORTS = {"http": 80, "https": 443, "mysql": 3306}
CA_VARIABLES = ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE")  # requests, urllib3, httpx, urllib
NO_PROXY = ("NO_PROXY", "no_proxy")  # a proxy of the developer's machine would look the name up itself


def check(hosts: Any) -> dict[str, tuple[str, int]]:
    """name -> (scheme, port) of `hosts=[...]`."""
    if isinstance(hosts, str) or not all(isinstance(h, str) for h in hosts):
        raise MockError(f'hosts= takes a list of addresses, e.g. ["https://pay.example.com"]; got {hosts!r}')
    out: dict[str, tuple[str, int]] = {}
    for text in hosts:
        try:
            u = urlsplit(text)
            port = u.port or PORTS.get(u.scheme, 0)
        except ValueError:
            u, port = urlsplit(""), 0
        if not port or not u.hostname or u.path not in ("", "/") or u.query or u.username:
            raise MockError(f"hosts=: write scheme and name only, e.g. 'https://pay.example.com'; got {text!r}")
        if out.get(u.hostname, (u.scheme, port)) != (u.scheme, port):
            raise MockError(f"hosts=: {u.hostname} is there twice, with another scheme or port")
        out[u.hostname] = (u.scheme, port)
    if {"http", "https"} <= {scheme for scheme, _ in out.values()}:
        raise MockError("hosts=: http and https addresses in one test need two servers, and mockkit has one")
    return out


def _install(opener: Any) -> None:
    urllib.request.install_opener(opener)


class Redirect:
    """While it is on, the names in `hosts` lead to local ports, one for each scheme. Clients trust the test's CA."""

    def __init__(self, hosts: dict[str, tuple[str, int]], ports: dict[str, int], ca_file: str | None) -> None:
        self.hosts, self.ports = hosts, ports
        self._before: dict[str, str | None] = {}
        self._original: Any = socket.getaddrinfo
        self._opener: Any = None
        env = dict.fromkeys(CA_VARIABLES, ca_file) if ca_file else {}
        for name in NO_PROXY:
            env[name] = ",".join([*filter(None, [os.environ.get(name)]), *hosts])
        for key, value in env.items():
            self._before[key] = os.environ.get(key)
            os.environ[key] = str(value)
        opener = getattr(urllib.request, "_opener", None)  # urlopen keeps one, with the CA of its first call
        default: Any = urllib.request.build_opener()
        plain = {type(h) for h in default.handlers}
        if opener is None or {type(h) for h in opener.handlers} <= plain:
            self._opener = (opener,)
            _install(None)
        self._mine = self._look_up
        socket.getaddrinfo = self._mine

    def _look_up(self, host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        name = (host.decode() if isinstance(host, bytes) else str(host)).lower().rstrip(".")
        if name not in self.hosts:
            return self._original(host, port, *args, **kwargs)
        scheme, wanted = self.hosts[name]
        if port not in (None, scheme) and int(port) != wanted:
            raise MockError(f"the code calls {name} on port {port}, but hosts= names {scheme}://{name} (port {wanted})")
        return self._original("127.0.0.1", self.ports[scheme], *args, **kwargs)

    def stop(self) -> None:
        if socket.getaddrinfo is self._mine:  # somebody who patched it later puts it back on their own
            socket.getaddrinfo = self._original
        self.hosts = {}
        for key, value in self._before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if self._opener is not None:
            _install(self._opener[0])
