import unittest

from xian.utils.config import normalize_rpc_url


class RpcUrlTests(unittest.TestCase):
    def test_normalize_rpc_url_accepts_http_and_host_port(self) -> None:
        self.assertEqual(
            normalize_rpc_url("http://127.0.0.1:26657/"),
            "http://127.0.0.1:26657",
        )
        self.assertEqual(
            normalize_rpc_url("127.0.0.1:26657"),
            "http://127.0.0.1:26657",
        )

    def test_normalize_rpc_url_brackets_ipv6_hosts(self) -> None:
        self.assertEqual(
            normalize_rpc_url("http://[::1]:26657/"),
            "http://[::1]:26657",
        )
        self.assertEqual(
            normalize_rpc_url("[::1]:26657"),
            "http://[::1]:26657",
        )
        self.assertEqual(
            normalize_rpc_url("::1:26657"),
            "http://[::1]:26657",
        )
        self.assertEqual(
            normalize_rpc_url("http://::1:8080"),
            "http://[::1]:8080",
        )
