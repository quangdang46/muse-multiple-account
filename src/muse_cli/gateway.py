"""Muse gateway client: HTTPS auth + WebSocket/Noise-XX transport + protobuf envelopes.

Derived from the muse.ai web app's own protocol (route table + framing observed
in its client bundle). Talks to the user's personal VM gateway directly.
No browser needed after the initial cookie export.
"""
import json
import os
import re
import struct
import threading
import time
import urllib.parse
import uuid
import queue as queue_mod

from curl_cffi import CurlECode, CurlOpt, requests as rq
from curl_cffi.requests import WebSocket
from curl_cffi.requests.exceptions import CurlError
from curl_cffi.requests.websockets import WebSocketTimeout
from noise.connection import NoiseConnection, Keypair
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

_HERE = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36")
GATEWAY_HOST = "hatch.metaaivm.com"
RETRYABLE_UPGRADE_STATUS = (502, 503, 504)

_pool = descriptor_pool.DescriptorPool()
for _i in (0, 1):
    _fd = descriptor_pb2.FileDescriptorProto()
    with open(os.path.join(_HERE, f"desc{_i}.bin"), "rb") as fh:
        _fd.ParseFromString(fh.read())
    _pool.Add(_fd)


def _msg(name):
    return message_factory.GetMessageClass(_pool.FindMessageTypeByName(name))


NoiseTransportFrame = _msg("ingress_rev_proxy.NoiseTransportFrame")
ServiceRequest = _msg("hatch.noise.ServiceRequest")
ServiceResponse = _msg("hatch.noise.ServiceResponse")
ServiceFrame = _msg("hatch.noise.ServiceFrame")
ApplicationRequest = _msg("hatch.noise.ApplicationRequest")

with open(os.path.join(_HERE, "routes.json")) as fh:
    ROUTES = {e["method"]: e for e in json.load(fh)}

SERVICE_IDS = {"daemon": 0, "sentinel": 1, "vault": 2, "authd": 3, "ssh_access": 4, "yolk": 5}
DEFAULT_TIMEOUT = 30
# One Noise transport message holds at most 65535 plaintext bytes
# (noiseprotocol raises NoiseInvalidMessage past that). A request bigger
# than that -- a pasted screenshot's base64 easily is -- is split across
# NoiseTransportFrames sharing a chunk_id, the same framing the server
# uses for big replies (see _read_frame); the peer joins the payloads
# before parsing the ServiceRequest. The 64-byte reserve covers the
# frame's protobuf overhead (chunk_id/index/total tags and varints plus
# the payload length prefix) at any chunk count, so every serialized
# frame stays under the limit.
NOISE_MAX_PLAINTEXT = 65535
_TRANSPORT_CHUNK_BYTES = NOISE_MAX_PLAINTEXT - 64
HATCH_APP_ID = "hatch-web"


class AuthError(RuntimeError):
    pass


def media_path(ref):
    """Map a sandbox path / media URL / resource dict to a /media/raw/... path."""
    if isinstance(ref, dict):
        ref = (ref.get("variants") or {}).get("original") or ref.get("path") or ref.get("url")
        if not ref:
            raise ValueError("resource has no path or variants.original")
    ref = str(ref)
    if ref.startswith("sandbox://"):
        rel = ref[len("sandbox://"):]
    elif ref.startswith(("https://", "http://")):
        rel = urllib.parse.urlsplit(ref).path
    else:
        rel = ref
    rel = rel.lstrip("/")
    if rel.startswith("media/raw/"):
        rel = rel[len("media/raw/"):]
    rel = urllib.parse.unquote(rel)
    if not rel or ".." in rel.split("/"):
        raise ValueError(f"bad sandbox path: {ref!r}")
    return "/media/raw/" + urllib.parse.quote(rel, safe="/")


class GatewayError(RuntimeError):
    def __init__(self, status, payload):
        super().__init__(f"gateway status={status} payload={payload!r}")
        self.status = status
        self.payload = payload


class TransientError(GatewayError):
    """The connection died or timed out; reconnecting may just work.

    The message is user-facing and clean: a raw CurlError dumps libcurl
    internals (and connection URLs can carry tokens), so it never
    reaches the UI.
    """

    def __init__(self, message="Mất kết nối tới Muse."):
        RuntimeError.__init__(self, message)
        self.status = -1
        self.payload = {"error": message}


# libcurl codes that mean "the wire went away", not "the server said no":
# couldnt-connect, operation-timedout, ssl-connect-error, got-nothing,
# send-error, recv-error, partial-file, http2-stream, http3.
TRANSIENT_CURL_CODES = {7, 28, 35, 52, 55, 56, 18, 92, 95}


def is_transient(err):
    """True when reconnecting and retrying is the right response.

    Auth refusals and 4xx gateway answers are not transient: retrying
    them only repeats the refusal.
    """
    if isinstance(err, TransientError):
        return True
    if isinstance(err, AuthError):
        return False
    if isinstance(err, TimeoutError):
        return True
    if isinstance(err, CurlError):
        return getattr(err, "code", None) in TRANSIENT_CURL_CODES
    if isinstance(err, GatewayError):
        return err.status in RETRYABLE_UPGRADE_STATUS
    return isinstance(err, (ConnectionError, BrokenPipeError))


def _hatch_headers(cookies, access_token=None):
    h = {
        "User-Agent": UA,
        "Referer": "https://muse.ai/",
        "Origin": "https://muse.ai",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Cookie": cookies,
    }
    if access_token:
        h["Authorization"] = f"Bearer {access_token}"
    return h


def _post_hatch_token(url, cookies, key, label):
    r = rq.post(url, headers=_hatch_headers(cookies), data=b"",
                impersonate="chrome", timeout=20)
    if r.status_code != 200:
        raise AuthError(f"{label} -> {r.status_code} {r.text[:120]} "
                        "(cookies expired? re-export)")
    try:
        token = r.json()[key]
    except (ValueError, KeyError, TypeError):
        token = None
    if not isinstance(token, str) or not token:
        raise AuthError(f"{label} returned no {key}")
    return token


def fetch_access_token(cookies):
    return _post_hatch_token("https://muse.ai/api/auth/check", cookies,
                             "access_token", "auth/check")


def fetch_hatch_token(cookies, access_token, vm_id):
    r = rq.post(
        "https://muse.ai/api/hatch/token",
        headers=_hatch_headers(cookies, access_token),
        json={"vmAddress": f"wss://{vm_id}.metaaivm.com/", "vmName": vm_id},
        impersonate="chrome", timeout=20,
    )
    if r.status_code != 200:
        raise AuthError(f"hatch/token -> {r.status_code} {r.text[:160]}")
    return r.json()["token"]


def fetch_voyager_token(cookies):
    """Short-lived token for the Voyager dictation WebSocket."""
    r = rq.post("https://muse.ai/api/hatch/voice/voyager-token",
                headers=_hatch_headers(cookies), data=b"", impersonate="chrome", timeout=20)
    if r.status_code in (401, 403):
        raise AuthError("Your muse.ai login was refused. Sign in again.")
    if r.status_code != 200:
        raise GatewayError(r.status_code, "Voyager token request failed")
    try:
        token = r.json()["token"]
    except (ValueError, KeyError, TypeError):
        token = None
    if not isinstance(token, str) or not token:
        raise GatewayError(r.status_code, "Voyager response did not contain a token")
    return token


def load_cookies(path):
    """Accept an 'a=b; c=d' line, {"cookies": {...}} JSON, or a Netscape cookie jar."""
    with open(path) as fh:
        text = fh.read()
    raw = text.strip()
    if raw.startswith("{"):
        try:
            d = json.loads(raw)
            if isinstance(d, dict) and "cookies" in d and isinstance(d["cookies"], dict):
                return "; ".join(f"{k}={v}" for k, v in d["cookies"].items())
            if isinstance(d, dict):
                return "; ".join(f"{k}={v}" for k, v in d.items())
        except json.JSONDecodeError:
            pass
    # Netscape cookie-jar format (checked before 'k=v' substring heuristics so
    # a cookie value containing e.g. base64 'datr=' cannot misclassify a jar).
    parts, jar_rows = [], False
    for line in text.splitlines():
        # curl marks HttpOnly cookies, hatch_sess among them, with this prefix.
        line = line.removeprefix("#HttpOnly_")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) >= 7:
            jar_rows = True
            if cols[0].lower() in ("muse.ai", ".muse.ai"):
                parts.append(f"{cols[5]}={cols[6]}")
    if parts:
        return "; ".join(parts)
    if not jar_rows and ("hatch_sess=" in raw or "datr=" in raw):
        for line in raw.splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line and ";" in line:
                return line
        return " ".join(raw.split())
    raise AuthError(f"could not parse cookies file {path}")


def fetch_session_info(cookies):
    """Discover the user's assigned personal VM (id + gateway URL)."""
    r = rq.get("https://muse.ai/api/session", headers=_hatch_headers(cookies),
               impersonate="chrome", timeout=20)
    if r.status_code != 200:
        raise AuthError(f"api/session -> {r.status_code} (cookies expired? re-export)")
    try:
        info = r.json()
    except ValueError:
        raise AuthError(f"api/session returned non-JSON ({r.text[:80]!r})")
    if "vm_id" not in info:
        # The VM is down/restarting: {"status":"unavailable",
        # "vm_resolution_issue":{"kind":"retryable"}}. Not an auth problem,
        # so say so: retry, or wake a known VM id directly.
        raise GatewayError(-1, f"VM unavailable ({info!r}); retry shortly or "
                               "`MUSE_VM_ID=<id> muse-cli wake`")
    return info


def wake_vm(cookies, access_token, vm_id, retry_count=0):
    """Ask muse.ai to wake a sleeping personal VM."""
    r = rq.post("https://muse.ai/api/hatch/vm/wake", headers=_hatch_headers(cookies, access_token),
                json={"vm_id": vm_id, "retry_count": retry_count},
                impersonate="chrome", timeout=15)
    return r.status_code, (r.json() if r.text else None)


def connect_websocket(url, timeout, curl_options=None):
    """Open a WebSocket with TLS verification on; curl_cffi defaults it to None."""
    ws = WebSocket()
    kwargs = {"impersonate": "chrome", "timeout": timeout, "verify": True}
    if curl_options:
        kwargs["curl_options"] = curl_options
    ws.connect(url, **kwargs)
    return ws


def _open_websocket(url, on_retry=None):
    deadline = time.monotonic() + 20
    woke = False
    for delay in (2, 3, None):
        status = None

        def response_header(line):
            nonlocal status
            match = re.match(rb"HTTP/\S+ (\d{3})(?:\s|$)", line)
            if match:
                status = int(match[1])
            return len(line)

        try:
            ws = connect_websocket(url, deadline - time.monotonic(),
                                   {CurlOpt.HEADERFUNCTION: response_header})
            return ws
        except CurlError as e:
            if isinstance(e, rq.exceptions.Timeout) or e.code == CurlECode.OPERATION_TIMEDOUT:
                raise TimeoutError("gateway connect timed out") from None
            if status in RETRYABLE_UPGRADE_STATUS:
                if delay is not None and time.monotonic() + delay < deadline:
                    if not woke and on_retry is not None:
                        woke = True
                        try:
                            on_retry(status)
                        except Exception:
                            pass
                    if time.monotonic() + delay < deadline:
                        time.sleep(delay)
                    if time.monotonic() < deadline:
                        continue
                message = f"Muse's gateway is temporarily unavailable (HTTP {status}). Retry in a moment."
            elif status is not None and status >= 300:
                message = f"Muse's gateway refused the WebSocket connection (HTTP {status})."
            else:
                message = f"Could not open a WebSocket to Muse's gateway (curl error {e.code})."
            # Never echo the curl error: a connection URL contains the hatch token.
            raise GatewayError(status if status is not None and status >= 300 else -1,
                               {"error": message}) from None


class Gateway:
    """One authenticated connection to the personal VM gateway."""

    def __init__(self, cookies, vm_id=None, access_token=None, hatch_token=None):
        if vm_id is None:
            vm_id = fetch_session_info(cookies)["vm_id"]
        self.vm_id = vm_id
        access_token = access_token or fetch_access_token(cookies)
        hatch_token = hatch_token or fetch_hatch_token(cookies, access_token, vm_id)
        url = (f"wss://{GATEWAY_HOST}/v1/noise?vm_id={vm_id}"
               f"&auth_token={urllib.parse.quote(hatch_token, safe='')}"
               f"&app_id={HATCH_APP_ID}")
        # verify=True is required: curl_cffi's WebSocket.connect defaults to
        # verify=None, which disables TLS certificate verification entirely.
        # A sleeping VM often answers HTTP 502 until /api/hatch/vm/wake is sent.
        self.ws = _open_websocket(url, on_retry=lambda _st: wake_vm(cookies, access_token, vm_id))
        try:
            noise = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
            noise.set_as_initiator()
            noise.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
            noise.start_handshake()
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)
            m2, _ = self.ws.recv(timeout=20)
            noise.read_message(bytes(m2))
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)
            assert noise.handshake_finished
        except (WebSocketTimeout, rq.exceptions.Timeout):
            self.close()
            raise TimeoutError("gateway handshake timed out") from None
        except CurlError:
            self.close()
            raise TransientError() from None
        except BaseException:
            self.close()
            raise
        self.noise = noise
        self.dead = False   # set when the wire dies; bridge reconnects
        self.stream = 1
        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()
        self._chunks = {}   # chunk_id -> {chunk_index: payload}, guarded by _recv_lock
        self._mux_state = None

    # -- low-level framing -------------------------------------------------
    def _send_envelope(self, service_id, frame_bytes):
        outer = ServiceRequest(service=service_id, payload=frame_bytes)
        payload = outer.SerializeToString()
        chunk_id = struct.unpack("<q", os.urandom(8))[0]
        parts = [payload[i:i + _TRANSPORT_CHUNK_BYTES]
                 for i in range(0, len(payload), _TRANSPORT_CHUNK_BYTES)] or [b""]
        frames = [NoiseTransportFrame(chunk_id=chunk_id, chunk_index=i,
                                      total_chunks=len(parts), payload=part)
                  .SerializeToString()
                  for i, part in enumerate(parts)]
        # The whole message goes out under one lock hold: chunks of two
        # requests never interleave on the wire, and Noise encrypt state
        # stays serialized. A failure part-way is a dead wire like any
        # other send failure -- callers already treat a chat.stream send
        # as ambiguous and check history before resending.
        with self._send_lock:
            try:
                for fr in frames:
                    self.ws.send_bytes(bytes(self.noise.encrypt(fr)))
            except CurlError:
                self.dead = True
                raise TransientError() from None

    def _mux(self):
        """Multiplex state, created lazily for test-constructed gateways."""
        state = getattr(self, "_mux_state", None)
        if state is None:
            state = {"lock": threading.Lock(), "streams": {},
                     "reader": None, "closed": False, "error": None}
            self._mux_state = state
        return state

    def _register_stream(self, sid):
        state = self._mux()
        q = queue_mod.Queue()
        with state["lock"]:
            if state["closed"]:
                raise TransientError()
            if state["error"] is not None:
                raise state["error"]
            state["streams"][sid] = q
        return q

    def _unregister_stream(self, sid):
        state = self._mux()
        with state["lock"]:
            state["streams"].pop(sid, None)

    def _fail_streams(self, err):
        state = self._mux()
        with state["lock"]:
            queues = list(state["streams"].values())
            state["streams"].clear()
            if state["error"] is None and not state["closed"]:
                state["error"] = err
        for q in queues:
            q.put(err)

    def _ensure_reader(self):
        """Start the one frame consumer; it dispatches by stream_id.

        This is what lets a long-lived chat.subscribe coexist with unary
        requests on the same Noise socket, the way the web client (and
        muse-ai-connector) multiplex streams. Exactly one thread ever
        decrypts, so Noise state cannot be split across consumers.
        """
        state = self._mux()
        with state["lock"]:
            if state["closed"]:
                raise TransientError()
            if state["error"] is not None:
                raise state["error"]
            reader = state["reader"]
            if reader is not None and reader.is_alive():
                return
            reader = threading.Thread(target=self._reader_loop,
                                      name="muse-gateway-reader", daemon=True)
            state["reader"] = reader
        reader.start()

    def _reader_loop(self):
        state = self._mux()
        while not state["closed"]:
            try:
                sf = self._read_frame(idle_timeout=1)
            except WebSocketTimeout:
                continue
            except BaseException as e:
                if not state["closed"]:
                    self.dead = True
                    self._fail_streams(
                        e if isinstance(e, Exception) else TransientError())
                return
            with state["lock"]:
                q = state["streams"].get(sf.stream_id)
            if q is not None:
                q.put(sf)
            # Unknown stream: a late frame for a timed-out/cancelled
            # request, or a server push we did not subscribe to. Drop it
            # rather than misrouting it into another call.

    def _read_frame(self, deadline=None, idle_timeout=None):
        # Serialized so two threads can never interleave ws.recv / Noise
        # decrypt (which corrupts the transport state -> BAD_DECRYPT).
        # In normal operation only _reader_loop calls this.
        if not hasattr(self, "_recv_lock"):
            self._recv_lock = threading.Lock()
            self._chunks = {}
        with self._recv_lock:
            # A reply bigger than one Noise message (65535 bytes) arrives as
            # several transport frames sharing a chunk_id; only the joined
            # payload is a ServiceResponse. Keep reading until it is whole.
            while True:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("gateway response timed out")
                else:
                    remaining = idle_timeout
                try:
                    data, _flags = self.ws.recv(timeout=remaining)
                except WebSocketTimeout:
                    if deadline is None and idle_timeout is not None:
                        raise
                    self.dead = True
                    raise TimeoutError("gateway response timed out") from None
                except CurlError:
                    # WS_RECV recv-failure/timeout on an idle-dead socket:
                    # the classic "Not sent: CurlError ..." dump. Clean
                    # transient instead; the caller reconnects + retries.
                    self.dead = True
                    raise TransientError() from None
                pt = bytes(self.noise.decrypt(bytes(data)))
                ntf = NoiseTransportFrame()
                ntf.ParseFromString(pt)
                payload = bytes(ntf.payload)
                total = ntf.total_chunks or 1
                if total == 1:
                    break
                parts = self._chunks.setdefault(ntf.chunk_id, {})
                parts[ntf.chunk_index] = payload
                if all(i in parts for i in range(total)):
                    del self._chunks[ntf.chunk_id]
                    payload = b"".join(parts[i] for i in range(total))
                    break
        sr = ServiceResponse()
        sr.ParseFromString(payload)
        sf = ServiceFrame()
        sf.ParseFromString(sr.payload)
        return sf

    def _open(self, method, path_params=None, body=None, query=None, route=None):
        route = route or ROUTES[method]
        path = route["path"]
        for k, v in (path_params or {}).items():
            if "{*" + k + "}" in path:
                path = path.replace("{*" + k + "}", urllib.parse.quote(str(v).lstrip("/"), safe="/"))
            else:
                safe = "/" if k.startswith("*") else ""
                path = path.replace("{" + k + "}", urllib.parse.quote(str(v), safe=safe))
        missing = re.findall(r"\{([^{}]+)\}", path)
        if missing:
            raise ValueError(f"missing path parameter(s) for {method}: {', '.join(missing)}")
        if query:
            # Lists become repeated keys (gender=F&gender=M), which is what
            # filter params such as voice.catalog's expect.
            qs = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None}, doseq=True)
            if qs:
                path = path + ("&" if "?" in path else "?") + qs
        if route.get("requestBody") == "empty":
            body = None
        raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        req = ApplicationRequest(verb=route["http"], path=path, body=raw, end_body=True)
        h = req.headers.add()
        h.key = "x-request-id"
        h.value = str(uuid.uuid4())
        if method in ("voice.calls.media_endpoint", "voice.calls.join", "voice.end_call"):
            app = req.headers.add()
            app.key = "x-app-id"
            app.value = HATCH_APP_ID
        if raw:
            h2 = req.headers.add()
            h2.key = "content-type"
            h2.value = "application/json"
        state = self._mux()
        with state["lock"]:
            sid = self.stream
            self.stream += 1
        frame = ServiceFrame(stream_id=sid)
        frame.request.CopyFrom(req)
        # Register before sending: the reader may dispatch the first
        # response frame the instant it arrives. chat.stream is
        # fire-and-forget (only the send echo comes back, and nobody
        # reads it), so its frames are dropped unregistered instead of
        # accumulating in a queue nobody drains.
        if method != "chat.stream":
            self._register_stream(sid)
        try:
            self._send_envelope(SERVICE_IDS.get(route.get("service", "daemon"), 0),
                                frame.SerializeToString())
        except BaseException:
            self._unregister_stream(sid)
            raise
        return sid

    def _stream_queue(self, sid):
        state = self._mux()
        with state["lock"]:
            q = state["streams"].get(sid)
        if q is None:
            raise TransientError()
        return q

    # -- unary request/response --------------------------------------------
    def _exchange(self, method, path_params, body, query, timeout, route, sink):
        """Send one request; feed 2xx body bytes to sink(bytes). Returns headers.

        An error status buffers its body instead, so it can be reported.
        timeout=None uses the route's own requestTimeoutMs from the web client.
        """
        route = route or ROUTES[method]
        if timeout is None:
            timeout = route.get("requestTimeoutMs", DEFAULT_TIMEOUT * 1000) / 1000
        if route["http"] == "GET" and body is not None:
            if isinstance(body, dict):
                merged = dict(body)
                if query:
                    merged.update(query)
                query = merged
            body = None
        sid = self._open(method, path_params, body, query, route=route)
        q = self._stream_queue(sid)
        status, headers, err, done = None, {}, [], False
        deadline = time.monotonic() + timeout

        def feed(data):
            if data:
                (sink if 200 <= status < 300 else err.append)(data)

        try:
            self._ensure_reader()
            while not done:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{method} response did not finish within {timeout:.0f}s")
                try:
                    sf = q.get(timeout=min(remaining, 0.05))
                except queue_mod.Empty:
                    continue
                if isinstance(sf, BaseException):
                    raise sf
                kind = sf.WhichOneof("kind")
                if kind == "response":
                    status = sf.response.status
                    headers = {h.key.lower(): h.value for h in sf.response.headers}
                    feed(bytes(sf.response.body))
                    done = sf.response.end_body
                elif kind == "body_chunk" and status is not None:
                    feed(bytes(sf.body_chunk.data))
                    done = sf.body_chunk.end_body
                elif kind == "reset":
                    raise GatewayError(-1, f"stream reset {sf.reset.code}: {sf.reset.reason}")
        finally:
            self._unregister_stream(sid)
        if status is None:
            raise TimeoutError(f"no response for {method}")
        if status < 200 or status >= 300:
            raise GatewayError(status, b"".join(err)[:500].decode("utf-8", "replace"))
        return headers

    def request(self, method, path_params=None, body=None, query=None, timeout=None,
                route=None):
        chunks = []
        self._exchange(method, path_params, body, query, timeout, route, chunks.append)
        return b"".join(chunks)

    def request_to(self, fh, method, path_params=None, body=None, query=None, timeout=None,
                   route=None, on_progress=None):
        """Stream a (binary) response body into file object fh; return its headers."""
        written = [0]

        def sink(data):
            fh.write(data)
            written[0] += len(data)
            if on_progress:
                on_progress(written[0])
        return self._exchange(method, path_params, body, query, timeout, route, sink)

    # -- files the agent produced (sandbox://...) ---------------------------
    def download_file(self, ref, timeout=300):
        """Return the bytes of a file in the agent's sandbox.

        `ref` is a `sandbox://workspace/...` path, a media URL from a
        resource's `variants` (https://<vm>.metaaivm.com/media/raw/...), a
        bare `/media/raw/...` path, or a resource dict with `path`/`variants`.
        The web app loads these from GET /media/raw/<path> on the VM; here
        the same request rides the Noise tunnel (plain TLS to the per-VM
        host is reset at the edge).
        """
        path = media_path(ref)
        route = {"method": "media.raw", "http": "GET", "path": path}
        return self.request("media.raw", timeout=timeout, route=route)

    def call_json(self, method, path_params=None, body=None, query=None, timeout=None):
        raw = self.request(method, path_params, body, query, timeout)
        try:
            d = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            raise GatewayError(-1, f"non-JSON response: {raw[:200]!r}")
        if isinstance(d, dict) and d.get("ok") is False:
            raise GatewayError(-1, f"api error: {d.get('error')}")
        return d.get("result", d) if isinstance(d, dict) else d

    # -- subscriptions (ndjson event streams) -------------------------------
    def _consume_subscription(self, sid, on_record=None, max_records=None,
                              idle_timeout=None, overall_timeout=None,
                              stop_event=None, collect=True):
        """Consume one subscription stream; returns raw record bytes.

        Runs on the caller's thread while _reader_loop dispatches frames,
        so unary requests on other streams proceed concurrently. With no
        idle/overall timeout this blocks until the stream ends, errors,
        or stop_event is set (the stream is then unregistered; late
        frames are dropped by the reader).
        """
        q = self._stream_queue(sid)
        buf, records = b"", []
        status, err = None, []
        started = time.monotonic()
        last_record = started
        try:
            self._ensure_reader()
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                now = time.monotonic()
                if overall_timeout is not None and now - started >= overall_timeout:
                    break
                if idle_timeout is not None and now - last_record >= idle_timeout:
                    break
                if max_records is not None and len(records) >= max_records:
                    break
                waits = [0.5]
                if overall_timeout is not None:
                    waits.append(max(0.01, overall_timeout - (now - started)))
                if idle_timeout is not None:
                    waits.append(max(0.01, idle_timeout - (now - last_record)))
                try:
                    sf = q.get(timeout=min(waits))
                except queue_mod.Empty:
                    continue
                if isinstance(sf, BaseException):
                    raise sf
                kind = sf.WhichOneof("kind")
                ended = False
                if kind == "response":
                    status = sf.response.status
                    if sf.response.body:
                        if 200 <= status < 300:
                            buf += bytes(sf.response.body)
                        else:
                            err.append(bytes(sf.response.body))
                    ended = sf.response.end_body
                elif kind == "body_chunk":
                    if status is not None and not (200 <= status < 300):
                        err.append(bytes(sf.body_chunk.data))
                    else:
                        buf += bytes(sf.body_chunk.data)
                    ended = sf.body_chunk.end_body
                elif kind == "reset":
                    raise GatewayError(-1, f"stream reset {sf.reset.code}: {sf.reset.reason}")
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        if collect:
                            records.append(line)
                        else:
                            records = [line]   # count only; never accumulate
                        last_record = time.monotonic()
                        if on_record:
                            on_record(line)
                        if max_records is not None and len(records) >= max_records:
                            break
                if ended:
                    break
            if buf.strip() and (max_records is None or len(records) < max_records):
                if collect:
                    records.append(buf)
                if on_record:
                    on_record(buf)
            if status is not None and not (200 <= status < 300):
                raise GatewayError(
                    status, b"".join(err)[:500].decode("utf-8", "replace"))
            return records
        finally:
            self._unregister_stream(sid)

    def subscribe_raw(self, method, path_params=None, body=None, query=None,
                      max_records=100, idle_timeout=10, overall_timeout=120,
                      on_record=None):
        """Open a subscription; returns list of raw record bytes.

        ``on_record`` is called with each record the moment it arrives, for
        callers that show events live instead of after the stream ends.
        """
        sid = self._open(method, path_params, body, query)
        return self._consume_subscription(
            sid, on_record=on_record, max_records=max_records,
            idle_timeout=idle_timeout, overall_timeout=overall_timeout)

    def subscribe_records(self, method, path_params=None, body=None, query=None,
                          on_record=None, stop_event=None):
        """Block consuming a subscription, calling on_record(dict) live.

        This is the persistent-monitor form: no record/idle/overall caps.
        It returns when the server ends the stream or stop_event is set,
        and raises on wire/status errors so the caller can resubscribe
        with its last seen seq cursors.
        """
        sid = self._open(method, path_params, body, query)

        def deliver(line):
            if on_record is None:
                return
            try:
                record = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                return
            if isinstance(record, dict):
                on_record(record)

        self._consume_subscription(
            sid, on_record=deliver, stop_event=stop_event, collect=False)

    def subscribe_json(self, *a, **kw):
        out = []
        for line in self.subscribe_raw(*a, **kw):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def close(self):
        state = self._mux()
        with state["lock"]:
            already = state["closed"]
            state["closed"] = True
        if not already:
            self._fail_streams(TransientError())
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass
