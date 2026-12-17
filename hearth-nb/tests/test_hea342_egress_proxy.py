"""An approved CONNECT tunnel is closed on both ends when its span exits."""

import base64
import socket
import threading
from urllib.parse import urlsplit

from hearth_nb import egress_proxy, egress_proxy_client
from hearth_nb.egress_proxy_tls import build_tls_client_hello


def test_action_span_revokes_active_tunnel_and_refuses_new_connections(monkeypatch):
    host = "approved.example"
    registry = egress_proxy.PermitRegistry()
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", "18443")
    monkeypatch.delenv("HEARTH_EGRESS_EVAL_MODE", raising=False)
    monkeypatch.setattr(egress_proxy, "_registry", registry)
    monkeypatch.setattr(egress_proxy_client, "_send", lambda request: egress_proxy._handle_permit_request(
        request, authenticated=True,
    )["ok"])
    monkeypatch.setattr(egress_proxy, "log_egress_connect", lambda **_: None)
    monkeypatch.setattr(egress_proxy, "log_egress_blocked", lambda **_: None)

    def connect(peer, target, token):
        auth = base64.b64encode(f"hearth:{token}".encode())
        peer.sendall(f"CONNECT {target}:443 HTTP/1.1\r\n".encode() + b"Proxy-Authorization: Basic " + auth + b"\r\n\r\n")
        return peer.recv(4096).split(b"\r\n", 1)[0]

    def tunnel():
        client, proxy = socket.socketpair()
        client.settimeout(2)
        worker = threading.Thread(target=egress_proxy._ConnectProxyHandler, args=(proxy, None, None), daemon=True)
        worker.start()
        return client, proxy, worker

    remote, endpoint = socket.socketpair()
    endpoint.settimeout(2)
    monkeypatch.setattr(egress_proxy, "_upstream_connect", lambda hostname, port: remote)
    with remote, endpoint:
        client, proxy, worker = tunnel()
        with client, proxy:
            with egress_proxy_client.browser_action_proxy(host) as grant:
                token = urlsplit(grant).password
                wrong_client, wrong_proxy, wrong_worker = tunnel()
                with wrong_client, wrong_proxy:
                    assert b"403" in connect(wrong_client, "another.example", token)
                    wrong_worker.join(2)
                assert not egress_proxy.proxy_destination_allowed(host, 443)
                assert b"200" in connect(client, host, token)
                hello = build_tls_client_hello(host)
                client.sendall(hello)
                assert endpoint.recv(len(hello), socket.MSG_WAITALL) == hello
                endpoint.sendall(b"active")
                assert client.recv(6, socket.MSG_WAITALL) == b"active"
            assert client.recv(1) == b""
            assert endpoint.recv(1) == b""
            worker.join(2)
            assert not worker.is_alive()
        rejected, proxy, worker = tunnel()
        with rejected, proxy:
            assert b"403" in connect(rejected, host, token)
            worker.join(2)
