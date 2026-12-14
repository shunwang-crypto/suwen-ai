"""SSRF validation and bounded HTTP reading; networking uses only local servers."""

import asyncio
import gzip
import ipaddress
import ssl
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from aiohttp import web
from eduagents_core.parsing import web as fetch


@asynccontextmanager
async def server(ssl_context=None):
    async def content(_request):
        body = "<html><head><title>Textbook</title></head><body><article>" + (
            "<p>A derivative describes how a function changes. The textbook gives definitions, worked examples, and exercises for calculus learners.</p>" * 12) + "</article></body></html>"
        return web.Response(text=body, content_type="text/html")

    async def redirect(_request):
        raise web.HTTPFound("/content")

    async def loop(_request):
        raise web.HTTPFound("/loop")

    async def bomb(_request):
        return web.Response(body=gzip.compress(b"x" * 20000), headers={"Content-Encoding": "gzip", "Content-Type": "text/html"})

    async def unsupported(_request):
        return web.json_response({"data": "not a document"})

    async def slow(_request):
        await asyncio.sleep(0.2)
        return await content(_request)

    app = web.Application()
    for path, handler in (("/content", content), ("/redirect", redirect), ("/loop", loop), ("/bomb", bomb), ("/json", unsupported), ("/slow", slow)):
        app.router.add_get(path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ssl_context)
    await site.start()
    try:
        yield f"{'https' if ssl_context else 'http'}://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("url", ["http://127.0.0.1", "http://[::1]", "http://169.254.169.254", "http://[::ffff:127.0.0.1]", "http://100.64.0.1", "http://192.0.2.1"])
async def test_non_global_addresses_are_rejected_before_connection(url):
    with pytest.raises(fetch.WebFetchError, match="URL_HOST_NOT_ALLOWED"):
        await fetch.fetch_and_extract(url)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "gopher://127.0.0.1", "https://user:password@example.com"])
async def test_protocols_and_embedded_credentials_are_rejected(url):
    with pytest.raises(fetch.WebFetchError):
        await fetch.validate_url(url)


async def test_connection_resolver_revalidates_and_returns_only_checked_addresses(monkeypatch):
    calls = 0

    async def resolve(_host):
        nonlocal calls
        calls += 1
        return [ipaddress.ip_address("8.8.8.8" if calls == 1 else "127.0.0.1")]

    monkeypatch.setattr(fetch, "_resolve_ips", resolve)
    await fetch.validate_url("https://source.test")
    with pytest.raises(fetch.WebFetchError, match="URL_HOST_NOT_ALLOWED"):
        await fetch._SafeResolver(False).resolve("source.test", 443)


async def test_real_local_http_redirect_and_extraction():
    async with server() as base:
        title, body = await fetch.fetch_and_extract(base + "/redirect", allow_private=True)
        assert title == "Textbook" and "derivative" in body and base + "/content" in body


@pytest.mark.parametrize("route,code", [("/loop", "URL_FETCH_FAILED"), ("/bomb", "URL_CONTENT_TOO_LARGE"), ("/json", "URL_CONTENT_UNSUPPORTED")])
async def test_redirect_limit_decoded_size_and_content_type(route, code, monkeypatch):
    if route == "/bomb":
        monkeypatch.setattr(fetch, "_MAX_BYTES", 1024)
    async with server() as base:
        with pytest.raises(fetch.WebFetchError, match=code):
            await fetch.fetch_and_extract(base + route, allow_private=True)


async def test_total_deadline_includes_a_slow_local_response(monkeypatch):
    monkeypatch.setattr(fetch, "_TIMEOUT_SECONDS", 0.03)
    async with server() as base:
        with pytest.raises(fetch.WebFetchError, match="URL_FETCH_FAILED"):
            await fetch.fetch_and_extract(base + "/slow", allow_private=True)


@pytest.mark.parametrize("hostname", ["source.test", "wrong.test"])
async def test_bound_tls_connection_verifies_the_original_hostname(tmp_path, monkeypatch, hostname):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "source.test")])
    now = datetime.now(UTC)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("source.test")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "test-cert.pem", tmp_path / "test-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_path, key_path)
    trusted = ssl.create_default_context(cafile=str(cert_path))
    connector = fetch.aiohttp.TCPConnector
    monkeypatch.setattr(fetch.aiohttp, "TCPConnector", lambda **kwargs: connector(ssl=trusted, **kwargs))

    async def resolve(_host):
        return [ipaddress.ip_address("127.0.0.1")]

    monkeypatch.setattr(fetch, "_resolve_ips", resolve)
    async with server(server_context) as base:
        url = base.replace("127.0.0.1", hostname) + "/content"
        if hostname == "source.test":
            assert (await fetch.fetch_and_extract(url, allow_private=True))[0] == "Textbook"
        else:
            with pytest.raises(fetch.WebFetchError, match="URL_FETCH_FAILED"):
                await fetch.fetch_and_extract(url, allow_private=True)
