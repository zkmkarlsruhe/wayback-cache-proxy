"""Per-CONNECT cert profile hint (X-WBC-Cert-Profile) + https reload.

The hint is honoured only from https.profile_hint_trusted peers; anyone else gets
the configured default. A config reload with a changed https section re-mints.
Run: cd proxy && python -m pytest tests/
"""

import socket
import ssl

from cryptography import x509

from test_connect_mitm import _run, _server
from wayback_proxy.config import Config

HOST = "example.com"


def _leaf_hash(port, header=None):
    """CONNECT (optionally with the hint), handshake, return the leaf's signature hash."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    extra = f"X-WBC-Cert-Profile: {header}\r\n" if header else ""
    sock.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n{extra}\r\n".encode())
    head = b""
    while b"\r\n\r\n" not in head:
        head += sock.recv(1)
    assert head.startswith(b"HTTP/1.1 200"), head
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # only the presented leaf matters here
    ctx.set_ciphers("ALL:@SECLEVEL=0")
    tls = ctx.wrap_socket(sock, server_hostname=HOST)
    der = tls.getpeercert(binary_form=True)
    tls.close()
    return x509.load_der_x509_certificate(der).signature_hash_algorithm.name


def _srv(tmp_path, trusted=None):
    srv = _server(tmp_path)  # CA default leaf_hash sha256
    srv.config = Config()
    if trusted is not None:
        srv.config.https.profile_hint_trusted = trusted
    return srv


def test_trusted_hint_picks_leaf_hash_per_connection(tmp_path):
    srv = _srv(tmp_path)  # default trust: loopback
    assert _run(srv, _leaf_hash, "legacy_nosha2") == "sha1"
    assert _run(srv, _leaf_hash, "modern") == "sha256"
    assert _run(srv, _leaf_hash) == "sha256"  # no hint -> config default
    keys = {k[:2] for k in srv.ca._ctx_cache}
    assert keys == {(HOST, "sha1"), (HOST, "sha256")}  # one host, cached per profile


def test_untrusted_peer_hint_ignored(tmp_path):
    srv = _srv(tmp_path, trusted=["10.177.2.1"])  # loopback client is not trusted
    assert _run(srv, _leaf_hash, "legacy_nosha2") == "sha256"


def test_unknown_profile_ignored(tmp_path):
    srv = _srv(tmp_path)
    assert _run(srv, _leaf_hash, "bogus") == "sha256"


def test_reload_rebuilds_ca_with_new_profile(tmp_path):
    srv = _srv(tmp_path)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "https:\n"
        f"  ca_cert_path: '{tmp_path / 'ca.crt'}'\n"
        f"  ca_key_path: '{tmp_path / 'ca.key'}'\n"
        "  leaf_hash: sha256\n  cipher_profile: modern\n  tls_min: TLSv1_2\n"
    )
    srv.config = Config.from_yaml(str(cfg))

    class Backend:
        def update_date_config(self, *a):
            pass

    srv.backend = Backend()
    srv._header_bar_template = "x"
    assert _run(srv, _leaf_hash) == "sha256"
    cfg.write_text(cfg.read_text().replace("sha256", "sha1").replace("modern", "legacy")
                   .replace("TLSv1_2", "TLSv1"))
    old_ca = srv.ca
    srv._apply_config_reload()
    assert srv.ca is not old_ca and srv.ca.default_leaf_hash == "sha1"
    assert _run(srv, _leaf_hash) == "sha1"  # same host, no restart: re-minted leaf
