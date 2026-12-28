"""以本地 HTTP/1.1 服务验证直链跳转和连接复用边界。"""
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import unittest
from unittest.mock import Mock, patch

from webapp.tasks.datasets.errors import LinkSourceUnavailable, TransferError
from webapp.tasks.datasets.sources import link_connections as pool, links


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, ConnectionAbortedError):
            # 客户端按设计丢弃过大的重定向正文，Windows 可能在服务端读取下一请求时报告断开。
            if getattr(self, 'path', None) != '/go-large':
                raise

    def do_GET(self):
        self.server.calls.append((self.headers['Host'], self.client_address, self.path))
        body = b'file'
        if self.path.startswith('/go'):
            self.send_response(302)
            self.send_header('Location', self.server.destination)
            body = b'x' * (pool.REDIRECT_BODY_LIMIT + 1) if self.path == '/go-large' else b'moved'
        else:
            self.send_response(200)
        if self.path == '/close':
            self.send_header('Connection', 'close')
        if self.path == '/cut':
            self.close_connection = True
            self.send_header('Content-Length', '9')
        else:
            self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        server = self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        server.calls = []
        Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True).start()
        self.port = server.server_port
        self.origin = f'http://one.example:{self.port}'
        server.destination = f'http://two.example:{self.port}/body?key=signed'
        resolver = socket.getaddrinfo

        def resolve(host, port, *args, **kw):
            if host in ('one.example', 'two.example'):
                host = '127.0.0.1'
            return resolver(host, port, *args, **kw)
        self.enterContext(patch.object(socket, 'getaddrinfo', side_effect=resolve))
        self.allowed = self.enterContext(patch.object(links, 'public_address',
                                                       side_effect=lambda ip: str(ip) == '127.0.0.1'))
        self.connections = self.enterContext(pool.link_connections())

    def fetch(self, path):
        item = dict(url=self.origin + path, source_meta='{"line":1}')
        links.LinkSource().download({}, item, {}, None, lambda: None, lambda n: None)
        self.assertEqual(item['verified_size'], 4)

    def test_redirect_reuses_both_origins_and_rechecks_addresses(self):
        for i in range(4):
            self.fetch(f'/go?id={i}')
        calls = self.server.calls
        self.assertEqual(len(calls), 8)
        self.assertEqual(len({addr for _, addr, _ in calls}), 2)
        self.assertEqual({addr for _, addr, _ in calls[::2]}, {calls[0][1]})
        self.assertEqual({addr for _, addr, _ in calls[1::2]}, {calls[1][1]})
        self.assertTrue(all(path == '/body?key=signed' for _, _, path in calls[1::2]))
        self.assertEqual(len(self.connections.idle), 2)
        self.allowed.side_effect = lambda ip: False
        with self.assertRaisesRegex(TransferError, '公网'):
            self.fetch('/go')
        self.assertEqual(len(calls), 8)

    def test_large_redirect_discards_first_connection_and_refreshes_signed_url(self):
        self.fetch('/go-large')
        self.server.destination = f'http://two.example:{self.port}/body?key=new'
        self.fetch('/go-large')
        first, target, again, second = self.server.calls
        self.assertNotEqual(first[1], again[1])
        self.assertEqual(target[1], second[1])
        self.assertEqual([target[2], second[2]], ['/body?key=signed', '/body?key=new'])

    def test_block_private_redirect_and_drop_truncated_and_closed_connections(self):
        self.server.destination = 'http://169.254.169.254/secret'
        with self.assertRaisesRegex(TransferError, '公网'):
            self.fetch('/go')
        self.assertEqual(len(self.server.calls), 1)
        with self.assertRaises(LinkSourceUnavailable):
            self.fetch('/cut')
        self.assertFalse(self.connections.idle)
        self.fetch('/close')
        self.assertFalse(self.connections.idle)
        self.fetch('/normal')
        self.assertEqual(len(self.connections.idle), 1)

    def test_https_reuses_connections_with_original_sni_and_certificate_verification(self):
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        import ssl
        from tempfile import TemporaryDirectory
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        # 仅在测试连接信任临时证书，真实域名校验必须保留。
        tmp = Path(self.enterContext(TemporaryDirectory()))
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.now(timezone.utc)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'one.example')])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName('one.example')]), critical=False)
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        (tmp / 'cert.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (tmp / 'key.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(tmp / 'cert.pem', tmp / 'key.pem')
        names = []
        context.set_servername_callback(lambda sock, host, ctx: names.append(host))
        original = self.server.get_request

        def accept_tls():
            conn, addr = original()
            return context.wrap_socket(conn, server_side=True), addr

        self.server.get_request = accept_tls
        manager = pool.urllib3.PoolManager
        with patch.object(pool.urllib3, 'PoolManager', side_effect=lambda **opts:
                          manager(ca_certs=str(tmp / 'cert.pem'), **opts)):
            self.origin = f'https://one.example:{self.port}'
            self.fetch('/first')
            self.fetch('/second')
            self.assertEqual(names, ['one.example'])
            self.origin = f'https://two.example:{self.port}'
            with self.assertRaisesRegex(LinkSourceUnavailable, 'TLS'):
                self.fetch('/untrusted')
            self.assertEqual(len(self.server.calls), 2)
            self.assertEqual(names, ['one.example', 'two.example'])

    def test_pool_bounds_dns_changes_proxy_isolation_and_expiry(self):
        key = ('https', 'many.example', 443, '')
        first = Mock()
        with patch.object(pool, 'MAX_IDLE', 1):
            self.connections.put(first, key, '1.1.1.1')
            for changed, addresses in [(key, ['8.8.8.8']), ((*key[:3], 'http://proxy.example:90'), ['1.1.1.1']),
                                       (('https', key[1], 444, ''), ['1.1.1.1'])]:
                other, _ = self.connections.take(changed, addresses)
                self.assertIsNot(other, first)
                other.clear()
            self.assertEqual(self.connections.take(key, ['8.8.8.8', '1.1.1.1']), (first, '1.1.1.1'))
            second = Mock()
            self.connections.put(first, key, '1.1.1.1')
            self.connections.put(second, key, '8.8.8.8')
            first.clear.assert_called_once()
            with patch.object(pool, 'IDLE_SECONDS', 0):
                self.connections.expire()
            second.clear.assert_called_once()
            self.assertFalse(self.connections.idle)
