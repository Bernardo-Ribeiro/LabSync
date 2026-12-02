#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Testes TDD da camada de segurança da frota (HMAC-SHA256, anti-replay, anti-SSRF)."""

from __future__ import annotations

import os
import stat
import tempfile
import time
import unittest
from pathlib import Path

from labsync.fleet_security import (
    AdminSessionManager,
    NonceCache,
    ensure_fleet_secret,
    sign_payload,
    validate_agent_port,
    validate_fleet_secret,
    validate_lan_ipv4,
    validate_server_url,
    verify_payload,
)


class TestFleetSecurity(unittest.TestCase):
    def test_ensure_fleet_secret_creates_0600_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sec_path = Path(td) / "fleet.secret"
            s1 = ensure_fleet_secret(sec_path)
            s2 = ensure_fleet_secret(sec_path)
            self.assertEqual(s1, s2)
            self.assertGreaterEqual(len(s1), 64)
            mode = stat.S_IMODE(os.stat(sec_path).st_mode)
            self.assertEqual(mode, 0o600)

    def test_sign_and_verify_payload_roundtrip(self) -> None:
        cache = NonceCache(ttl_seconds=60)
        secret = "a" * 64
        body = b'{"action":"wake","job_id":"abc123"}'
        headers = sign_payload(secret, body)
        ok, err = verify_payload(
            secret,
            body,
            headers["X-LabSync-Timestamp"],
            headers["X-LabSync-Nonce"],
            headers["X-LabSync-Signature"],
            nonce_cache=cache,
        )
        self.assertTrue(ok, err)

    def test_rejects_tampered_body(self) -> None:
        cache = NonceCache(ttl_seconds=60)
        secret = "b" * 64
        body = b'{"action":"wake"}'
        headers = sign_payload(secret, body)
        ok, err = verify_payload(
            secret,
            b'{"action":"evil"}',
            headers["X-LabSync-Timestamp"],
            headers["X-LabSync-Nonce"],
            headers["X-LabSync-Signature"],
            nonce_cache=cache,
        )
        self.assertFalse(ok)
        self.assertIn("assinatura", err.lower())

    def test_rejects_replay_with_same_nonce(self) -> None:
        cache = NonceCache(ttl_seconds=60)
        secret = "c" * 64
        body = b'{"ping":1}'
        headers = sign_payload(secret, body)
        ok1, _ = verify_payload(
            secret,
            body,
            headers["X-LabSync-Timestamp"],
            headers["X-LabSync-Nonce"],
            headers["X-LabSync-Signature"],
            nonce_cache=cache,
        )
        ok2, err2 = verify_payload(
            secret,
            body,
            headers["X-LabSync-Timestamp"],
            headers["X-LabSync-Nonce"],
            headers["X-LabSync-Signature"],
            nonce_cache=cache,
        )
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertIn("replay", err2.lower())

    def test_rejects_expired_timestamp(self) -> None:
        cache = NonceCache(ttl_seconds=60)
        secret = "d" * 64
        body = b'{"ping":1}'
        old_ts = int(time.time()) - 180
        headers = sign_payload(secret, body, timestamp=old_ts)
        ok, err = verify_payload(
            secret,
            body,
            headers["X-LabSync-Timestamp"],
            headers["X-LabSync-Nonce"],
            headers["X-LabSync-Signature"],
            nonce_cache=cache,
            max_skew_seconds=60,
        )
        self.assertFalse(ok)
        self.assertIn("expirad", err.lower())

    def test_ssrf_lan_ipv4_and_port_validation(self) -> None:
        for ok_ip in ("10.0.1.25", "172.16.4.10", "192.168.100.42"):
            self.assertTrue(validate_lan_ipv4(ok_ip)[0], ok_ip)
        for bad_ip in (
            "127.0.0.1",
            "169.254.169.254",
            "192.0.2.1",
            "198.18.0.1",
            "100.64.0.1",
            "8.8.8.8",
            "224.0.0.1",
            "0.0.0.0",
            "http://10.0.0.1",
            "",
        ):
            self.assertFalse(validate_lan_ipv4(bad_ip)[0], bad_ip)

        self.assertTrue(validate_agent_port(8766)[0])
        self.assertFalse(validate_agent_port(80)[0])
        self.assertFalse(validate_agent_port(70000)[0])

    def test_hmac_domain_separation_blocks_cross_endpoint_reflection(self) -> None:
        cache = NonceCache(ttl_seconds=60)
        secret = "e" * 64
        body = b'{"action":"wake","machine_id":"pc_1"}'
        headers = sign_payload(secret, body, context="server->agent:POST:/wake/")
        ok_wrong, err_wrong = verify_payload(
            secret,
            body,
            headers["X-LabSync-Timestamp"],
            headers["X-LabSync-Nonce"],
            headers["X-LabSync-Signature"],
            nonce_cache=cache,
            context="agent->server:POST:/api/fleet/agent/heartbeat",
        )
        self.assertFalse(ok_wrong)
        self.assertIn("assinatura", err_wrong.lower())

    def test_server_url_and_secret_validation_blocks_command_injection(self) -> None:
        self.assertTrue(validate_server_url("http://192.168.10.5:8765")[0])
        self.assertTrue(validate_server_url("https://labsync.campus.local")[0])
        for bad in (
            "http://192.168.10.5:8765$(calc)",
            "http://192.168.10.5:8765' & whoami",
            "http://evil.com/path",
            "ftp://192.168.10.5",
            "http://user:pass@192.168.10.5",
        ):
            self.assertFalse(validate_server_url(bad)[0], bad)

        self.assertTrue(validate_fleet_secret("a" * 64)[0])
        self.assertFalse(validate_fleet_secret("'; calc.exe; #")[0])

        sm = AdminSessionManager(ttl_seconds=600)
        sid = sm.create_session()
        self.assertTrue(sm.is_valid(sid))
        sm.revoke(sid)
        self.assertFalse(sm.is_valid(sid))


if __name__ == "__main__":
    unittest.main()
