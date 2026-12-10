# SPDX-License-Identifier: MIT
import unittest

from scripts.operations.adapters.private_wsgi_server import (
    QuietRequestHandler, serve_private_wsgi, validate_private_bind,
)


class _Server:
    def __init__(self):
        self.served = False
        self.closed = False

    def serve_forever(self):
        self.served = True

    def server_close(self):
        self.closed = True


class PrivateWsgiServerTest(unittest.TestCase):
    def test_only_rfc1918_ipv4_and_valid_ports_are_accepted(self):
        for address in ("10.20.1.20", "172.16.0.1", "192.168.1.1"):
            self.assertEqual(validate_private_bind(address, 9811), (address, 9811))
        for address in ("127.0.0.1", "8.8.8.8", "169.254.0.1", "::1", "fd00::1", "bad"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                validate_private_bind(address, 9811)
        for port in (0, -1, 65536, True):
            with self.subTest(port=port), self.assertRaises(ValueError):
                validate_private_bind("10.20.1.20", port)

    def test_private_server_closes_after_serve_returns(self):
        calls = []
        server = _Server()

        def factory(address, port, application, **kwargs):
            calls.append((address, port, application, kwargs))
            return server

        app = lambda *_args: []
        serve_private_wsgi(app, "10.20.1.20", 9811, server_factory=factory)
        self.assertTrue(server.served)
        self.assertTrue(server.closed)
        self.assertEqual(calls[0][:3], ("10.20.1.20", 9811, app))
        self.assertIs(calls[0][3]["handler_class"], QuietRequestHandler)

    def test_public_address_is_rejected_before_server_creation(self):
        calls = []
        with self.assertRaises(ValueError):
            serve_private_wsgi(lambda *_args: [], "0.0.0.0", 9811,
                               server_factory=lambda *args, **kwargs: calls.append(args))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
