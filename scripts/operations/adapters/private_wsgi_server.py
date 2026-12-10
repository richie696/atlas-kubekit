# SPDX-License-Identifier: MIT
"""Private IPv4 WSGI server adapter for internal monitoring endpoints."""
import ipaddress
from wsgiref.simple_server import WSGIServer, WSGIRequestHandler, make_server


_RFC1918 = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))


class QuietRequestHandler(WSGIRequestHandler):
    """Do not write request paths or other scrape details to service logs."""

    def log_message(self, _format, *args):
        return


def validate_private_bind(address, port):
    try:
        parsed = ipaddress.ip_address(address)
    except (TypeError, ValueError):
        raise ValueError("metrics bind address must be an RFC1918 IPv4 address") from None
    if (parsed.version != 4 or not any(parsed in network for network in _RFC1918)
            or type(port) is not int or not 1 <= port <= 65535):
        raise ValueError("metrics listener must use an RFC1918 IPv4 address and valid port")
    return str(parsed), port


def serve_private_wsgi(application, address, port, *, server_factory=make_server):
    """Serve an application only on an RFC1918 interface and close cleanly."""
    address, port = validate_private_bind(address, port)
    server = server_factory(address, port, application, server_class=WSGIServer,
                            handler_class=QuietRequestHandler)
    try:
        server.serve_forever()
    finally:
        server.server_close()
