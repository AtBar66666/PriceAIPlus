from __future__ import annotations

import struct
import threading
import time
import unittest
from unittest.mock import patch

from app.direct_route import (
    PhysicalRoute,
    _dns_cache,
    _discover_windows_route,
    _read_dns_name,
    direct_target_for_url,
    is_direct_host,
    resolve_physical_ipv4,
)


class DirectRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        _dns_cache.clear()

    def test_only_known_source_domains_may_use_local_proxy(self) -> None:
        for host in (
            "pay.ldxp.cn",
            "www.ldxp.cn",
            "pickai.cc",
            "catfk.com",
            "o.alicdn.com",
        ):
            self.assertTrue(is_direct_host(host), host)
        for host in ("evil-ldxp.cn", "example.com", "ldxp.cn.example.com", ""):
            self.assertFalse(is_direct_host(host), host)

    def test_route_discovery_rejects_fake_ip_tun_adapter(self) -> None:
        rows = [
            {
                "alias": "fcclient",
                "description": "fcclient Tunnel",
                "index": 41,
                "addresses": ["198.18.0.1"],
                "gateways": ["198.18.0.2"],
                "dns": ["198.18.0.2"],
            },
            {
                "alias": "Ethernet",
                "description": "Realtek PCIe GbE Family Controller",
                "index": 2,
                "addresses": ["192.168.0.10"],
                "gateways": ["192.168.0.1"],
                "dns": ["192.168.0.1"],
            },
        ]
        with patch("app.direct_route._powershell_json", return_value=rows):
            route = _discover_windows_route()
        self.assertEqual(route, PhysicalRoute("Ethernet", 2, "192.168.0.10", "192.168.0.1", ("192.168.0.1",)))

    def test_dns_parser_handles_compressed_answer_name(self) -> None:
        payload = b"\0" * 12 + b"\x03www\x07example\x03com\0"
        answer_offset = len(payload)
        payload += b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + b"\x01\x02\x03\x04"
        name, next_offset = _read_dns_name(payload, answer_offset)
        self.assertEqual(name, "www.example.com")
        self.assertEqual(next_offset, answer_offset + 2)

    def test_unrelated_url_never_discovers_or_forces_route(self) -> None:
        with patch("app.direct_route.get_physical_route") as discover:
            result = direct_target_for_url("https://example.com/path")
        self.assertIsNone(result)
        discover.assert_not_called()

    def test_real_system_dns_avoids_slow_physical_dns_probe(self) -> None:
        route = PhysicalRoute(
            "WLAN",
            5,
            "192.168.2.102",
            "192.168.2.1",
            ("192.168.1.1", "192.168.2.1"),
        )
        system_answers = [
            (2, 1, 6, "", ("104.21.29.245", 443)),
            (2, 1, 6, "", ("172.67.150.4", 443)),
        ]
        with (
            patch("app.direct_route.socket.getaddrinfo", return_value=system_answers),
            patch("app.direct_route._query_dns_a") as physical_dns,
        ):
            addresses = resolve_physical_ipv4("pickai.cc", route)

        self.assertEqual(addresses, ("104.21.29.245", "172.67.150.4"))
        physical_dns.assert_not_called()

    def test_fake_ip_system_dns_falls_back_to_physical_dns(self) -> None:
        route = PhysicalRoute(
            "WLAN",
            5,
            "192.168.2.102",
            "192.168.2.1",
            ("192.168.2.1",),
        )
        fake_answer = [(2, 1, 6, "", ("198.18.0.8", 443))]
        with (
            patch("app.direct_route.socket.getaddrinfo", return_value=fake_answer),
            patch(
                "app.direct_route._query_dns_a",
                return_value=("14.215.57.198",),
            ) as physical_dns,
        ):
            addresses = resolve_physical_ipv4("pay.ldxp.cn", route)

        self.assertEqual(addresses, ("14.215.57.198",))
        physical_dns.assert_called_once_with("pay.ldxp.cn", "192.168.2.1", route)

    def test_system_dns_keeps_only_real_global_ipv4(self) -> None:
        route = PhysicalRoute(
            "WLAN",
            5,
            "192.168.2.102",
            "192.168.2.1",
            ("192.168.2.1",),
        )
        mixed_answers = [
            (2, 1, 6, "", ("198.18.0.8", 443)),
            (2, 1, 6, "", ("100.64.0.8", 443)),
            (2, 1, 6, "", ("224.0.0.8", 443)),
            (2, 1, 6, "", ("14.215.57.198", 443)),
        ]
        with (
            patch("app.direct_route.socket.getaddrinfo", return_value=mixed_answers),
            patch("app.direct_route._query_dns_a") as physical_dns,
        ):
            addresses = resolve_physical_ipv4("pay.ldxp.cn", route)

        self.assertEqual(addresses, ("14.215.57.198",))
        physical_dns.assert_not_called()

    def test_duplicate_gateway_dns_is_only_probed_once(self) -> None:
        route = PhysicalRoute(
            "WLAN",
            5,
            "192.168.2.102",
            "192.168.2.1",
            ("192.168.2.1",),
        )
        fake_answer = [(2, 1, 6, "", ("198.18.0.8", 443))]
        with (
            patch("app.direct_route.socket.getaddrinfo", return_value=fake_answer),
            patch("app.direct_route._query_dns_a", return_value=()) as physical_dns,
        ):
            addresses = resolve_physical_ipv4("pay.ldxp.cn", route)

        self.assertEqual(addresses, ())
        physical_dns.assert_called_once_with("pay.ldxp.cn", "192.168.2.1", route)

    def test_slow_system_dns_is_bounded_before_physical_fallback(self) -> None:
        route = PhysicalRoute(
            "WLAN",
            5,
            "192.168.2.102",
            "192.168.2.1",
            ("192.168.2.1",),
        )
        release_lookup = threading.Event()

        def slow_lookup(*_args, **_kwargs):
            release_lookup.wait(5)
            return []

        started = time.monotonic()
        try:
            with (
                patch("app.direct_route.socket.getaddrinfo", side_effect=slow_lookup),
                patch(
                    "app.direct_route._query_dns_a",
                    return_value=("14.215.57.198",),
                ) as physical_dns,
            ):
                addresses = resolve_physical_ipv4("pay.ldxp.cn", route)
        finally:
            release_lookup.set()

        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(addresses, ("14.215.57.198",))
        physical_dns.assert_called_once_with("pay.ldxp.cn", "192.168.2.1", route)

    def test_system_dns_result_finishing_during_physical_timeout_is_reused(self) -> None:
        route = PhysicalRoute(
            "WLAN",
            5,
            "192.168.2.102",
            "192.168.2.1",
            ("192.168.2.1", "192.168.1.1"),
        )

        def delayed_system_lookup(*_args, **_kwargs):
            time.sleep(0.55)
            return [(2, 1, 6, "", ("211.154.31.104", 443))]

        def timed_out_physical_lookup(*_args, **_kwargs):
            time.sleep(0.4)
            return ()

        started = time.monotonic()
        with (
            patch(
                "app.direct_route.socket.getaddrinfo",
                side_effect=delayed_system_lookup,
            ),
            patch(
                "app.direct_route._query_dns_a",
                side_effect=timed_out_physical_lookup,
            ) as physical_dns,
        ):
            addresses = resolve_physical_ipv4("catfk.com", route)

        self.assertLess(time.monotonic() - started, 1.2)
        self.assertEqual(addresses, ("211.154.31.104",))
        physical_dns.assert_called_once_with("catfk.com", "192.168.2.1", route)

    def test_system_dns_result_finishing_after_fast_empty_physical_dns_is_reused(self) -> None:
        route = PhysicalRoute(
            "WLAN",
            5,
            "192.168.2.102",
            "192.168.2.1",
            ("192.168.2.1",),
        )

        def delayed_system_lookup(*_args, **_kwargs):
            time.sleep(0.55)
            return [(2, 1, 6, "", ("211.154.31.104", 443))]

        started = time.monotonic()
        with (
            patch(
                "app.direct_route.socket.getaddrinfo",
                side_effect=delayed_system_lookup,
            ),
            patch(
                "app.direct_route._query_dns_a",
                return_value=(),
            ) as physical_dns,
        ):
            addresses = resolve_physical_ipv4("catfk.com", route)

        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(addresses, ("211.154.31.104",))
        physical_dns.assert_called_once_with("catfk.com", "192.168.2.1", route)


if __name__ == "__main__":
    unittest.main()
