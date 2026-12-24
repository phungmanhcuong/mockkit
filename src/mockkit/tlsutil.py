"""Throwaway TLS for the local servers: a CA made now, a server certificate for 127.0.0.1 and localhost signed by it,
and the CA as a PEM file the client can trust (so it keeps checking certificates)."""

from __future__ import annotations

import os
import ssl
import tempfile


class TlsMaterial:
    """One CA and one server certificate. Share one between an HTTP and a MySQL server so a client trusts one file."""

    def __init__(self, *names: str) -> None:
        import trustme

        ca = trustme.CA()
        leaf = ca.issue_cert("127.0.0.1", "localhost", *names)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        leaf.configure_cert(self.context)
        with tempfile.NamedTemporaryFile("wb", suffix=".pem", prefix="mockkit-ca-", delete=False) as f:
            f.write(ca.cert_pem.bytes())
        self.ca_file: str | None = f.name

    def close(self) -> None:
        if self.ca_file is not None:
            os.unlink(self.ca_file)
            self.ca_file = None
