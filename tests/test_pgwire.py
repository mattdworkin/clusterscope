"""Mock PostgreSQL server: verifies pgwire + YsqlEngine without a live database."""

import base64
import hashlib
import hmac
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
from helpers import spec  # noqa: E402

from clusterscope.pgwire import PgConnection, PgConnectionError, PgError, tls_context  # noqa: E402
from clusterscope.workload import YsqlEngine  # noqa: E402

PASSWORD = "s3cret-pw"


def msg(kind, payload=b""):
    return kind + struct.pack("!I", len(payload) + 4) + payload


def cstr(text):
    return text.encode() + b"\0"


class MockPg:
    """Speaks enough protocol: one auth method, simple queries, canned rows."""

    def __init__(self, auth="cleartext", tls=None):
        self.auth, self.tls = auth, tls  # tls: a server SSLContext, or None to decline
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.queries = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def close(self):
        self.server.close()

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    @staticmethod
    def _read(conn, size):
        data = b""
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    def _message(self, conn):
        kind = self._read(conn, 1)
        length = struct.unpack("!I", self._read(conn, 4))[0]
        return kind, self._read(conn, length - 4)

    def _handle(self, conn):
        try:
            length = struct.unpack("!I", self._read(conn, 4))[0]
            body = self._read(conn, length - 4)
            if struct.unpack("!I", body[:4])[0] == 80877103:  # SSLRequest
                conn.sendall(b"S" if self.tls else b"N")
                if self.tls:
                    conn = self.tls.wrap_socket(conn, server_side=True)
                length = struct.unpack("!I", self._read(conn, 4))[0]
                self._read(conn, length - 4)
            if not self._auth(conn):
                return
            conn.sendall(msg(b"S", cstr("server_version") + cstr("16.0")))
            conn.sendall(msg(b"K", struct.pack("!II", 1, 2)))
            conn.sendall(msg(b"Z", b"I"))
            while True:
                kind, payload = self._message(conn)
                if kind == b"X":
                    return
                sql = payload.rstrip(b"\0").decode()
                self.queries.append(sql)
                conn.sendall(self._reply(sql))
        except (EOFError, OSError):  # ssl.SSLError included: the client refused us
            pass
        finally:
            conn.close()

    def _auth(self, conn):
        if self.auth == "trust":
            conn.sendall(msg(b"R", struct.pack("!I", 0)))
            return True
        if self.auth == "cleartext":
            conn.sendall(msg(b"R", struct.pack("!I", 3)))
            _, payload = self._message(conn)
            ok = payload.rstrip(b"\0").decode() == PASSWORD
        elif self.auth == "md5":
            salt = b"\x01\x02\x03\x04"
            conn.sendall(msg(b"R", struct.pack("!I", 5) + salt))
            _, payload = self._message(conn)
            inner = hashlib.md5((PASSWORD + "alice").encode()).hexdigest()
            expect = "md5" + hashlib.md5(inner.encode() + salt).hexdigest()
            ok = payload.rstrip(b"\0").decode() == expect
        else:  # SCRAM-SHA-256
            conn.sendall(msg(b"R", struct.pack("!I", 10) + cstr("SCRAM-SHA-256") + b"\0"))
            _, payload = self._message(conn)
            first = payload.split(b"\0", 1)[1][4:].decode()  # skip mechanism + length
            bare = first[3:]  # strip "n,,"
            client_nonce = dict(p.split("=", 1) for p in bare.split(","))["r"]
            nonce = client_nonce + "serverNonce123"
            salt, iterations = b"0123456789abcdef", 4096
            server_first = f"r={nonce},s={base64.b64encode(salt).decode()},i={iterations}"
            conn.sendall(msg(b"R", struct.pack("!I", 11) + server_first.encode()))
            _, payload = self._message(conn)
            final = payload.decode()
            without_proof, proof = final.rsplit(",p=", 1)
            salted = hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), salt, iterations)
            message = f"{bare},{server_first},{without_proof}".encode()
            client_key = hmac.digest(salted, b"Client Key", "sha256")
            signature = hmac.digest(hashlib.sha256(client_key).digest(), message, "sha256")
            expect = bytes(a ^ b for a, b in zip(client_key, signature))
            ok = hmac.compare_digest(base64.b64decode(proof), expect)
            if ok:
                server_sig = hmac.digest(hmac.digest(salted, b"Server Key", "sha256"),
                                         message, "sha256")
                conn.sendall(msg(b"R", struct.pack("!I", 12)
                                 + f"v={base64.b64encode(server_sig).decode()}".encode()))
        if not ok:
            conn.sendall(msg(b"E", b"S" + cstr("FATAL") + b"C" + cstr("28P01")
                             + b"M" + cstr("password authentication failed") + b"\0"))
            return False
        conn.sendall(msg(b"R", struct.pack("!I", 0)))
        return True

    def _reply(self, sql):
        upper = sql.upper()
        if "BOOM" in upper:
            return (msg(b"E", b"S" + cstr("ERROR") + b"C" + cstr("42601")
                        + b"M" + cstr("syntax error") + b"\0") + msg(b"Z", b"I"))
        if "TO_REGCLASS" in upper:
            rows, cols, tag = [(None,)], ["to_regclass"], "SELECT 1"
        elif upper.startswith("SELECT"):
            rows, cols, tag = [("1",)], ["?column?"], "SELECT 1"
        elif upper.startswith("INSERT"):
            rows, cols, tag = [], [], "INSERT 0 1"
        elif upper.startswith("UPDATE"):
            rows, cols, tag = [], [], "UPDATE 1"
        elif upper.startswith("CREATE"):
            rows, cols, tag = [], [], "CREATE TABLE"
        else:
            rows, cols, tag = [], [], "OK"
        out = b""
        if cols:
            desc = struct.pack("!H", len(cols))
            for col in cols:
                desc += cstr(col) + struct.pack("!Ihihih", 0, 0, 25, -1, -1, 0)
            out += msg(b"T", desc)
            for row in rows:
                body = struct.pack("!H", len(row))
                for value in row:
                    body += struct.pack("!i", -1) if value is None else \
                        struct.pack("!I", len(value)) + value.encode()
                out += msg(b"D", body)
        return out + msg(b"C", cstr(tag)) + msg(b"Z", b"I")


class PgWireTests(unittest.TestCase):
    def connect(self, auth, password=PASSWORD):
        mock = MockPg(auth)
        self.addCleanup(mock.close)
        return mock, PgConnection("127.0.0.1", mock.port, "alice", "db",
                                  password=password, sslmode="prefer")

    def test_cleartext_query_and_error(self):
        _, conn = self.connect("cleartext")
        self.assertEqual(conn.query("SELECT 1").rows, [("1",)])
        with self.assertRaises(PgError) as caught:
            conn.query("BOOM")
        self.assertEqual(caught.exception.sqlstate, "42601")
        self.assertEqual(conn.query("SELECT 1").rows, [("1",)])  # session survives
        conn.close()

    def test_md5_auth(self):
        _, conn = self.connect("md5")
        self.assertEqual(conn.parameters["server_version"], "16.0")
        conn.close()

    def test_scram_auth(self):
        _, conn = self.connect("scram")
        self.assertEqual(conn.query("SELECT 1").tag, "SELECT 1")
        conn.close()

    def test_wrong_password_is_refused(self):
        mock = MockPg("cleartext")
        self.addCleanup(mock.close)
        with self.assertRaises(PgError) as caught:
            PgConnection("127.0.0.1", mock.port, "alice", password="wrong")
        self.assertEqual(caught.exception.sqlstate, "28P01")

    def test_ysql_engine_runs_real_queries_against_mock(self):
        mock = MockPg("scram")
        self.addCleanup(mock.close)
        scenario = spec(cluster={"mode": "attach", "hosts": [f"127.0.0.1:{mock.port}"],
                                 "user": "alice", "allow_writes": True},
                        workload={"type": "ysql-insert", "connections": 2,
                                  "duration": "3s", "ramp": 0}, fault=None)
        engine = YsqlEngine(scenario, environ={"CLUSTERSCOPE_PG_PASSWORD": PASSWORD})
        engine.prepare()
        sample = engine.sample(0, "baseline", False)
        engine.close()
        self.assertEqual(sample["source"], "ysql")
        self.assertGreater(sample["attempts"], 0)
        self.assertEqual(sample["errors"], 0)
        self.assertTrue(any(q.startswith("INSERT INTO clusterscope_probe")
                            for q in mock.queries))

    def test_write_workload_refused_without_allow_writes(self):
        scenario = spec(cluster={"mode": "attach", "hosts": ["127.0.0.1:5433"],
                                 "user": "alice"},
                        workload={"type": "ysql-update"}, fault=None)
        with self.assertRaisesRegex(ValueError, "allow_writes"):
            YsqlEngine(scenario, environ={})


def _openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True, timeout=30)


def make_certs(directory):
    """A CA, a server certificate for DNS:localhost signed by it, and an unrelated CA."""
    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    for name in ("ca", "other-ca"):
        _openssl("req", "-x509", *ec, "-keyout", f"{name}.key", "-out", f"{name}.pem",
                 "-days", "2", "-subj", f"/CN=ClusterScope test {name}", cwd=directory)
    _openssl("req", *ec, "-keyout", "server.key", "-out", "server.csr",
             "-subj", "/CN=localhost", cwd=directory)
    Path(directory, "ext.cnf").write_text("subjectAltName=DNS:localhost\n")
    _openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
             "-CAcreateserial", "-out", "server.pem", "-days", "2", "-extfile", "ext.cnf",
             cwd=directory)


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command to make test certificates")
class TlsVerificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        make_certs(cls.dir)
        cls.ca, cls.other_ca = str(cls.dir / "ca.pem"), str(cls.dir / "other-ca.pem")
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(cls.dir / "server.pem", cls.dir / "server.key")
        cls.server = server

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def mock(self, tls=True):
        mock = MockPg("scram", tls=self.server if tls else None)
        self.addCleanup(mock.close)
        return mock

    def connect(self, mock, host="127.0.0.1", **options):
        conn = PgConnection(host, mock.port, "alice", password=PASSWORD, **options)
        self.addCleanup(conn.close)
        return conn

    def test_verify_full_accepts_matching_name_and_ca(self):
        mock = self.mock()
        conn = self.connect(mock, sslmode="verify-full", sslrootcert=self.ca,
                            server_hostname="localhost")
        self.assertTrue(conn.encrypted)
        self.assertTrue(conn.verified)
        self.assertEqual(conn.query("SELECT 1").rows, [("1",)])

    def test_verify_full_refuses_a_name_mismatch(self):
        mock = self.mock()
        with self.assertRaisesRegex(PgConnectionError, "verify-full.*failed verification"):
            self.connect(mock, sslmode="verify-full", sslrootcert=self.ca)  # 127.0.0.1

    def test_verify_ca_ignores_the_name(self):
        mock = self.mock()
        conn = self.connect(mock, sslmode="verify-ca", sslrootcert=self.ca)
        self.assertTrue(conn.verified)

    def test_unknown_ca_is_refused_before_the_password_is_sent(self):
        mock = self.mock()
        for mode in ("verify-ca", "verify-full"):
            with self.assertRaisesRegex(PgConnectionError, "failed verification"):
                self.connect(mock, sslmode=mode, sslrootcert=self.other_ca,
                             server_hostname="localhost")
        self.assertEqual(mock.queries, [])

    def test_require_encrypts_without_verifying(self):
        conn = self.connect(self.mock(), sslmode="require")
        self.assertTrue(conn.encrypted)
        self.assertFalse(conn.verified)

    def test_verify_modes_refuse_a_server_without_tls(self):
        mock = self.mock(tls=False)
        with self.assertRaisesRegex(PgConnectionError, "verify-ca, but the server does not"):
            self.connect(mock, sslmode="verify-ca", sslrootcert=self.ca)
        self.assertFalse(self.connect(mock, sslmode="prefer").encrypted)

    def test_unusable_ca_file_is_a_clear_error(self):
        with self.assertRaisesRegex(ValueError, "does not exist"):
            tls_context("verify-full", str(self.dir / "missing.pem"))
        with self.assertRaisesRegex(ValueError, "not a readable PEM"):
            tls_context("verify-full", str(self.dir / "ext.cnf"))
        with self.assertRaisesRegex(ValueError, "needs sslmode verify"):
            tls_context("require", self.ca)

    def test_engine_verifies_the_declared_name_after_resolving_it(self):
        mock = self.mock()
        scenario = spec(cluster={"mode": "attach", "hosts": [f"localhost:{mock.port}"],
                                 "user": "alice", "sslmode": "verify-full",
                                 "sslrootcert": self.ca},
                        workload={"type": "ysql-point-select", "connections": 2,
                                  "duration": "3s", "ramp": 0}, fault=None)
        engine = YsqlEngine(scenario, environ={"CLUSTERSCOPE_PG_PASSWORD": PASSWORD})
        engine.prepare()
        sample = engine.sample(0, "baseline", False)
        engine.close()
        # Workers connect to the resolved address but still check "localhost".
        self.assertNotEqual(engine.targets[0][0], "localhost")
        self.assertGreater(sample["attempts"], 0)
        self.assertEqual(sample["errors"], 0)
        summary = engine.target_summary
        self.assertEqual((summary["sslmode"], summary["tls"], summary["tls_verified"]),
                         ("verify-full", True, True))

    def test_engine_refuses_an_unusable_ca_file_before_connecting(self):
        scenario = spec(cluster={"mode": "attach", "hosts": ["127.0.0.1:1"], "user": "alice",
                                 "sslmode": "verify-ca",
                                 "sslrootcert": str(self.dir / "ext.cnf")},
                        workload={"type": "ysql-point-select"}, fault=None)
        with self.assertRaisesRegex(ValueError, "not a readable PEM"):
            YsqlEngine(scenario, environ={})


if __name__ == "__main__":
    unittest.main()
