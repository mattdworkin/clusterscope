"""Minimal PostgreSQL wire protocol (v3) client, standard library only.

Supported: trust, cleartext, MD5 and SCRAM-SHA-256 authentication, TLS with
optional certificate verification, and the simple query protocol with text
results. Not supported: prepared statements, COPY, binary results, channel
binding, GSSAPI, client certificates.

sslmode follows libpq: 'prefer' and 'require' encrypt but do not verify the
server's certificate, and 'prefer' accepts a server that declines TLS.
'verify-ca' requires TLS and a certificate chain to a trusted CA; 'verify-full'
also requires the certificate to match the host name. The trusted CAs come from
sslrootcert (a PEM file) or, without it, the system trust store.
"""

import base64
import functools
import hashlib
import hmac
import secrets
import socket
import ssl
import stringprep
import struct
import time
import unicodedata

SSLMODES = ("disable", "prefer", "require", "verify-ca", "verify-full")
VERIFY_MODES = ("verify-ca", "verify-full")
PROTOCOL_VERSION = 196608  # 3.0
SSL_REQUEST = 80877103
MAX_MESSAGE = 64 * 1024 * 1024
MAX_SCRAM_ITERATIONS = 1_000_000  # a hostile server must not pin our CPU


class PgError(Exception):
    """An error reported by the server (with a SQLSTATE) or by this client (without)."""

    def __init__(self, message, sqlstate=None, severity=None, detail=None):
        super().__init__(message)
        self.message, self.sqlstate = message, sqlstate
        self.severity, self.detail = severity, detail

    def __str__(self):
        return f"{self.message} (SQLSTATE {self.sqlstate})" if self.sqlstate else self.message


class PgConnectionError(PgError):
    """The connection failed, timed out or broke the protocol; it is no longer usable."""


@functools.lru_cache(maxsize=16)
def tls_context(sslmode, sslrootcert=None):
    """The client TLS context for an sslmode; shared, as contexts are thread-safe.

    Raises ValueError if the CA file cannot be used, so that a run fails before it starts.
    """
    if sslmode not in SSLMODES or sslmode == "disable":
        raise ValueError(f"no TLS context for sslmode {sslmode!r}")
    if sslrootcert and sslmode not in VERIFY_MODES:
        raise ValueError("sslrootcert needs sslmode verify-ca or verify-full")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if sslmode not in VERIFY_MODES:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    context.check_hostname = sslmode == "verify-full"
    context.verify_mode = ssl.CERT_REQUIRED
    if sslrootcert:
        try:
            context.load_verify_locations(cafile=sslrootcert)
        except FileNotFoundError:
            raise ValueError(f"sslrootcert {sslrootcert} does not exist") from None
        except (OSError, ssl.SSLError):
            raise ValueError(f"sslrootcert {sslrootcert} is not a readable PEM "
                             "certificate file") from None
    else:
        context.load_default_certs(ssl.Purpose.SERVER_AUTH)
        if not context.get_ca_certs() and not _system_store_has_paths():
            raise ValueError(f"sslmode {sslmode} needs sslrootcert, as this system "
                             "has no CA trust store")
    return context


def _system_store_has_paths():
    paths = ssl.get_default_verify_paths()
    return any(path for path in (paths.cafile, paths.capath))


class PgResult:
    def __init__(self):
        self.columns, self.rows, self.tag = [], [], None


def _saslprep(password):
    """RFC 4013 mapping. Like PostgreSQL, fall back to the raw text if it does not apply."""
    if password.isascii():
        return password
    mapped = "".join(" " if stringprep.in_table_c12(c) else c for c in password
                     if not stringprep.in_table_b1(c))
    text = unicodedata.normalize("NFKC", mapped)
    prohibited = (stringprep.in_table_a1, stringprep.in_table_c12, stringprep.in_table_c21_c22,
                  stringprep.in_table_c3, stringprep.in_table_c4, stringprep.in_table_c5,
                  stringprep.in_table_c6, stringprep.in_table_c7, stringprep.in_table_c8,
                  stringprep.in_table_c9)
    bad = any(test(c) for c in text for test in prohibited)
    right = [stringprep.in_table_d1(c) for c in text]
    if any(right):
        bad = bad or any(map(stringprep.in_table_d2, text)) or not (right[0] and right[-1])
    return password if bad or not text else text


class Scram:
    """Client side of SCRAM-SHA-256 (RFC 5802, RFC 7677), without channel binding."""

    def __init__(self, password, username="", nonce=None):
        self.password = _saslprep(password).encode()
        self.nonce = nonce or secrets.token_urlsafe(24)
        # PostgreSQL takes the user from the startup message and ignores this one.
        self.bare = f"n={username},r={self.nonce}"
        self.signature, self.verified = None, False

    @staticmethod
    def _fields(text):
        return dict(part.split("=", 1) for part in text.split(","))

    def first(self):
        return ("n,," + self.bare).encode()

    def final(self, server_first):
        text = server_first.decode()
        fields = self._fields(text)
        nonce, salt = fields["r"], base64.b64decode(fields["s"], validate=True)
        iterations = int(fields["i"])
        if not nonce.startswith(self.nonce) or nonce == self.nonce:
            raise PgConnectionError("SCRAM: the server did not extend the client nonce")
        if not 1 <= iterations <= MAX_SCRAM_ITERATIONS:
            raise PgConnectionError("SCRAM: unreasonable iteration count")
        salted = hashlib.pbkdf2_hmac("sha256", self.password, salt, iterations)
        without_proof = f"c=biws,r={nonce}"  # biws is base64 of "n,,"
        message = f"{self.bare},{text},{without_proof}".encode()

        def mac(key, data):
            return hmac.digest(key, data, "sha256")

        client_key = mac(salted, b"Client Key")
        signature = mac(hashlib.sha256(client_key).digest(), message)
        proof = bytes(a ^ b for a, b in zip(client_key, signature))
        self.signature = mac(mac(salted, b"Server Key"), message)
        return f"{without_proof},p={base64.b64encode(proof).decode()}".encode()

    def verify(self, server_final):
        value = self._fields(server_final.decode()).get("v", "")
        if self.signature is None or not hmac.compare_digest(
                base64.b64decode(value, validate=True), self.signature):
            raise PgConnectionError("SCRAM: the server could not prove it knows the password")
        self.verified = True


class PgConnection:
    """One session. Not thread-safe. Timeouts bound a whole connect or query."""

    def __init__(self, host, port, user, database=None, password=None, sslmode="prefer",
                 connect_timeout=5.0, query_timeout=5.0, sslrootcert=None,
                 server_hostname=None):
        """server_hostname is the name that verify-full checks, if host is an address
        resolved from it; it defaults to host."""
        if sslmode not in SSLMODES:
            raise ValueError(f"sslmode must be one of: {', '.join(SSLMODES)}")
        context = None if sslmode == "disable" else tls_context(sslmode, sslrootcert)
        self.user, self.query_timeout = user, query_timeout
        self.parameters, self.backend_key, self.notices = {}, None, []
        self.encrypted, self.closed, self.status = False, False, None
        self.verified = False  # whether the server's certificate was verified
        self._password, self._scram = password, None
        self._buffer = bytearray()
        self._begin(connect_timeout)
        try:
            self.sock = socket.create_connection((host, port), connect_timeout)
        except OSError as exc:
            self.closed = True
            raise PgConnectionError(f"cannot connect: {exc.strerror or exc}") from None
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if context:
                self._negotiate_tls(sslmode, context, server_hostname or host)
            self._startup(database)
        except BaseException as exc:
            self._abandon()
            self._reraise(exc)
        finally:
            self._password = self._scram = None

    # Transport

    def _begin(self, timeout):
        self._timeout, self._deadline = timeout, time.monotonic() + timeout

    def _arm(self):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.sock.settimeout(remaining)

    def _recv(self, size):
        self._arm()
        data = self.sock.recv(size)
        if not data:
            raise PgConnectionError("the server closed the connection")
        return data

    def _read(self, size):
        while len(self._buffer) < size:
            self._buffer += self._recv(65536)
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def _send(self, kind, payload=b""):
        self._arm()
        self.sock.sendall(kind + struct.pack("!I", len(payload) + 4) + payload)

    def _message(self):
        """Next (type, payload), after absorbing messages that may come at any time."""
        while True:
            kind, length = struct.unpack("!cI", self._read(5))
            if not 4 <= length <= MAX_MESSAGE:
                raise PgConnectionError("protocol error: bad message length; "
                                        "is this a PostgreSQL port?")
            payload = self._read(length - 4)
            if kind == b"S":
                name, value = payload.split(b"\0")[:2]
                self.parameters[name.decode()] = value.decode(errors="replace")
            elif kind == b"N":
                self.notices = [*self.notices[-19:], self._fields(payload).get("M", "")]
            elif kind not in (b"A", b"v"):  # notification, protocol negotiation
                return kind, payload

    @staticmethod
    def _reraise(exc):
        """Report every transport and parse failure as a PgConnectionError."""
        if isinstance(exc, TimeoutError):
            raise PgConnectionError("timed out waiting for the server") from None
        if isinstance(exc, OSError):
            raise PgConnectionError(f"connection failed: {exc.strerror or exc}") from None
        if isinstance(exc, (struct.error, ValueError, LookupError)):
            raise PgConnectionError("protocol error: malformed server message") from None
        raise exc

    def _abandon(self):
        self.closed = True
        self.sock.close()

    @staticmethod
    def _fields(payload):
        return {f[:1].decode(): f[1:].decode(errors="replace")
                for f in payload.split(b"\0") if f}

    def _server_error(self, payload):
        fields = self._fields(payload)
        return PgError(fields.get("M", "unknown server error"), fields.get("C"),
                       fields.get("V") or fields.get("S"), fields.get("D"))

    # Startup and authentication

    def _negotiate_tls(self, sslmode, context, hostname):
        self._arm()
        self.sock.sendall(struct.pack("!II", 8, SSL_REQUEST))
        answer = self._recv(1)  # exactly one byte: anything more must arrive inside TLS
        if answer == b"S":
            self._arm()
            try:
                self.sock = context.wrap_socket(
                    self.sock, server_hostname=hostname if context.check_hostname else None)
            except ssl.SSLCertVerificationError as exc:
                raise PgConnectionError(f"sslmode is {sslmode}, and the server's certificate "
                                        f"failed verification: {exc.verify_message}") from None
            self.encrypted = True
            self.verified = context.verify_mode == ssl.CERT_REQUIRED
        elif answer != b"N":
            raise PgConnectionError("protocol error: unexpected answer to the TLS request; "
                                    "is this a PostgreSQL port?")
        elif sslmode != "prefer":
            raise PgConnectionError(f"sslmode is {sslmode}, but the server does not offer TLS")

    def _startup(self, database):
        options = {"user": self.user, "client_encoding": "UTF8", "application_name": "clusterscope"}
        if database:
            options["database"] = database
        body = struct.pack("!I", PROTOCOL_VERSION) + b"".join(
            self._cstring(text) for pair in options.items() for text in pair) + b"\0"
        self._arm()
        self.sock.sendall(struct.pack("!I", len(body) + 4) + body)
        authenticated = False
        while True:
            kind, payload = self._message()
            if kind == b"E":
                raise self._server_error(payload)
            if kind == b"R" and not authenticated:
                authenticated = self._authenticate(struct.unpack("!I", payload[:4])[0], payload[4:])
            elif kind == b"K" and authenticated:
                self.backend_key = payload
            elif kind == b"Z" and authenticated:
                self.status = payload.decode()
                return
            else:
                raise PgConnectionError(f"protocol error: unexpected message {kind!r} at startup")

    @staticmethod
    def _cstring(text):
        if "\0" in text:
            raise PgConnectionError("text sent to the server must not contain NUL")
        return text.encode() + b"\0"

    def _authenticate(self, method, data):
        if method == 0:
            if self._scram and not self._scram.verified:
                raise PgConnectionError("SCRAM: the server skipped its proof")
            return True
        if method in (3, 5, 10) and self._password is None:
            raise PgConnectionError("the server asked for a password, but none is set")
        if self._scram and method not in (11, 12):
            raise PgConnectionError("protocol error: authentication method changed midway")
        if method == 3:
            self._send(b"p", self._cstring(self._password))
        elif method == 5:
            def md5(value):
                return hashlib.md5(value, usedforsecurity=False).hexdigest()

            inner = md5((self._password + self.user).encode())
            self._send(b"p", self._cstring("md5" + md5(inner.encode() + data[:4])))
        elif method == 10:
            offered = [m.decode() for m in data.split(b"\0") if m]
            if "SCRAM-SHA-256" not in offered:
                raise PgConnectionError("the server offers no supported SASL mechanism")
            self._scram = Scram(self._password)
            first = self._scram.first()
            self._send(b"p", b"SCRAM-SHA-256\0" + struct.pack("!I", len(first)) + first)
        elif method == 11 and self._scram:
            self._send(b"p", self._scram.final(data))
        elif method == 12 and self._scram:
            self._scram.verify(data)
        else:
            raise PgConnectionError(f"unsupported authentication method {method}")
        return False

    # Queries

    def query(self, sql, timeout=None):
        """Run SQL with the simple query protocol; return the last statement's PgResult."""
        if self.closed:
            raise PgConnectionError("the connection is closed")
        body = sql.encode()
        if b"\0" in body:
            raise ValueError("SQL must not contain NUL")
        self._begin(timeout or self.query_timeout)
        error = None
        try:
            self._send(b"Q", body + b"\0")
            result, pending = PgResult(), PgResult()
            while True:
                kind, payload = self._message()
                if kind == b"T":
                    pending.columns = self._columns(payload)
                elif kind == b"D":
                    pending.rows.append(self._row(payload))
                elif kind == b"C":
                    pending.tag = payload.rstrip(b"\0").decode()
                    result, pending = pending, PgResult()
                elif kind == b"E":
                    error = error or self._server_error(payload)
                elif kind == b"Z":
                    self.status = payload.decode()
                    break
                elif kind != b"I":  # I is the reply to an empty query
                    raise PgConnectionError(f"unsupported server message {kind!r}")
        except BaseException as exc:
            # The stream position is unknown, so the session cannot be reused.
            self._abandon()
            if error:  # such as FATAL: the server explained itself, then hung up
                raise error from None
            self._reraise(exc)
        if error:
            raise error
        return result

    @staticmethod
    def _columns(payload):
        count, position, names = struct.unpack("!H", payload[:2])[0], 2, []
        for _ in range(count):
            end = payload.index(b"\0", position)
            names.append(payload[position:end].decode())
            position = end + 19  # NUL, then 18 bytes of type information
        return names

    @staticmethod
    def _row(payload):
        count, position, values = struct.unpack("!H", payload[:2])[0], 2, []
        for _ in range(count):
            length = struct.unpack_from("!i", payload, position)[0]
            position += 4
            if length < 0:
                values.append(None)
                continue
            if position + length > len(payload):
                raise ValueError("truncated row")
            values.append(payload[position:position + length].decode())
            position += length
        return tuple(values)

    def close(self):
        if self.closed:
            return
        try:
            self._begin(1.0)
            self._send(b"X")
        except OSError:
            pass  # going away regardless
        self._abandon()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
