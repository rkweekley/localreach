"""SSRF guard tests. No real network: every resolver and connection is injected."""
from __future__ import annotations

import pytest

from app import audit, enrich, net, research, signals


class FakeResponse:
    def __init__(self, status=200, body=b"<html>ok</html>", headers=None):
        self.status = status
        self._body = body
        self._headers = headers or [("Content-Type", "text/html; charset=utf-8"),
                                    ("Content-Length", str(len(body)))]

    def getheaders(self):
        return list(self._headers)

    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]


class FakeConnection:
    def __init__(self, recorder, response):
        self.recorder = recorder
        self.response = response
        self.closed = False

    def request(self, method, path, headers=None, **kw):
        self.recorder.append({"method": method, "path": path, "headers": headers or {}})

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


def factory_for(recorder, response=None):
    def factory(ip, port, is_https, host, timeout):
        recorder.append({"ip": ip, "port": port, "is_https": is_https, "host": host})
        return FakeConnection(recorder, response or FakeResponse())

    return factory


@pytest.mark.parametrize("url,addr", [
    ("http://127.0.0.1/", "127.0.0.1"),
    ("http://10.0.0.5/admin", "10.0.0.5"),
    ("http://192.168.0.1/", "192.168.0.1"),
    ("http://169.254.169.254/latest/meta-data", "169.254.169.254"),
    ("http://[::1]/", "::1"),
    ("http://[fe80::1]/", "fe80::1"),
])
def test_private_literal_is_refused_before_connecting(url, addr):
    connected = []
    with pytest.raises(net.UnsafeAddressError) as exc:
        net.safe_fetch(url, resolver=lambda host: [addr], connection_factory=factory_for(connected))
    assert "private address" in str(exc.value)
    assert connected == []


@pytest.mark.parametrize("addr", [
    "127.0.0.1", "10.1.2.3", "192.168.1.10", "169.254.169.254",
    "0.0.0.0", "172.16.0.1", "100.64.0.1", "::1", "fe80::1",
])
def test_resolve_refuses_private_dns_answers(addr):
    connected = []
    with pytest.raises(net.UnsafeAddressError):
        net.safe_fetch("http://internal.example/",
                       resolver=lambda host: [addr],
                       connection_factory=factory_for(connected))
    assert connected == []


def test_mixed_public_and_private_dns_answer_is_refused():
    """A hostname returning one public and one private address must not pass."""
    connected = []
    answers = lambda host: ["93.184.216.34", "192.168.0.44"]
    with pytest.raises(net.UnsafeAddressError):
        net.safe_fetch("http://mixed.example/", resolver=answers,
                       connection_factory=factory_for(connected))
    assert connected == []


def test_public_hostname_fetches_and_pins_the_resolved_ip():
    connected = []
    resp = net.safe_fetch(
        "https://example.com/about?x=1",
        resolver=lambda host: ["93.184.216.34"],
        connection_factory=factory_for(connected, FakeResponse(
            body=b"<html><body>hello</body></html>",
            headers=[("Content-Type", "text/html; charset=utf-8")],
        )),
    )
    assert resp.status == 200
    assert resp.url == "https://example.com/about?x=1"
    assert "hello" in resp.text
    ip_calls = [c for c in connected if "ip" in c]
    assert len(ip_calls) == 1
    call = ip_calls[0]
    assert call["ip"] == "93.184.216.34"          # connected to validated IP, not re-resolved name
    assert call["is_https"] is True and call["port"] == 443
    assert call["host"] == "example.com"


def test_redirect_to_private_address_is_refused():
    connected = []

    def factory(ip, port, is_https, host, timeout):
        connected.append({"ip": ip, "port": port, "is_https": is_https, "host": host})
        if len(connected) == 1:
            return FakeConnection(connected, FakeResponse(
                status=302,
                headers=[("Location", "http://10.0.0.7/secret")],
            ))
        raise AssertionError("safe_fetch connected to a private redirect target")

    with pytest.raises(net.UnsafeAddressError):
        net.safe_fetch(
            "https://public.example/",
            resolver=lambda host: ["93.184.216.34"] if host == "public.example" else ["10.0.0.7"],
            connection_factory=factory,
        )
    assert len([c for c in connected if "ip" in c]) == 1


def _block_network(monkeypatch, addrs):
    """Patch default resolver + connection so nothing leaves the process."""
    connected = []
    monkeypatch.setattr(net, "_default_resolver", lambda host: list(addrs))

    def boom(ip, port, is_https, host, timeout):
        connected.append((ip, port, is_https, host))
        raise AssertionError("a socket was opened despite the guard")

    monkeypatch.setattr(net, "_default_connection", boom)
    return connected


def test_audit_fetch_reports_private_target_as_error_and_never_connects(monkeypatch):
    connected = _block_network(monkeypatch, ["127.0.0.1"])
    page = audit.fetch("https://internal.example/")
    assert page.status == 0
    assert not page.ok
    assert "private address" in (page.error or "")
    assert connected == []


def test_enrich_find_email_on_site_reports_private_target_as_not_found(monkeypatch):
    connected = _block_network(monkeypatch, ["192.168.0.9"])
    out = enrich.find_email_on_site("https://intranet.example/")
    assert out["emails"] == []
    assert out["reason"] == "not_found"
    assert "private address" in out["detail"]
    assert connected == []


def test_signals_fetch_refuses_private_target_and_never_connects(monkeypatch):
    connected = _block_network(monkeypatch, ["169.254.169.254"])
    status, url, body, ctype = signals._fetch("http://metadata.example/")
    assert status == -1
    assert body == b""
    assert connected == []


def test_research_fetch_refuses_private_target_and_never_connects(monkeypatch):
    connected = _block_network(monkeypatch, ["10.0.0.5"])
    with pytest.raises(research.ResearchError) as exc:
        research.fetch("http://internal.example/")
    assert "private" in str(exc.value).lower()
    assert connected == []


def test_public_hostname_still_fetches_through_audit_enrich_and_signals(monkeypatch):
    monkeypatch.setattr(net, "_default_resolver", lambda host: ["93.184.216.34"])
    calls = []
    html = b"<html><body>Contact us at owner@buckeyeridge.com</body></html>"

    def make_conn(ip, port, is_https, host, timeout):
        calls.append({"ip": ip, "port": port, "is_https": is_https, "host": host})
        return FakeConnection(calls, FakeResponse(
            body=html,
            headers=[("Content-Type", "text/html; charset=utf-8")],
        ))

    monkeypatch.setattr(net, "_default_connection", make_conn)

    page = audit.fetch("https://buckeyeridge.com/")
    assert page.ok and page.status == 200
    assert "owner@buckeyeridge.com" in page.text
    assert calls[0]["ip"] == "93.184.216.34"

    out = enrich.find_email_on_site("https://buckeyeridge.com/")
    assert out["reason"] == "found"
    assert [e["email"] if isinstance(e, dict) else e for e in out["emails"]] == ["owner@buckeyeridge.com"]

    status, final_url, body, ctype = signals._fetch("https://buckeyeridge.com/")
    assert status == 200
    assert b"owner@buckeyeridge.com" in body
    assert "text/html" in ctype
