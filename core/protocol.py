"""Sports API wire protocol, SM2/SM4/MD5 cryptography, and offline mock transport."""
from __future__ import annotations

import configparser
import gzip
import hashlib
import json
import logging
import random as _random_module
import secrets
import struct
import time
import uuid as _uuid_module
import zlib
from base64 import b64decode, b64encode
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

import requests
from gmssl import func, sm2
from gmssl.sm3 import sm3_hash, sm3_kdf
from gmssl.sm4 import SM4_DECRYPT, SM4_ENCRYPT, CryptSM4
from core.transport_policy import ACCOUNT_READ_ROUTES, WORKOUT_ROUTES, require_school_transport

logger = logging.getLogger("yuntrail.protocol")

DEFAULT_TIMEOUT: Tuple[float, float] = (10.0, 30.0)
_DEFAULT_USER_AGENT = "okhttp/4.9.1"
_GZIP_CONTAINER_HEADER = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff"

_SM2_P = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFF
_SM2_A = _SM2_P - 3
_SM2_N = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFF7203DF6B21C6052B53BBF40939D54123
_SM2_GX = 0x32C4AE2C1F1981195F9904466A39C9948FE30BBFF2660BE1715A4589334C74C7
_SM2_GY = 0xBC3736A2F4F6779C59BDCEE36B692153D0A9877CC62A474002DF32E52139F0A0

SENSITIVE_FIELD_NAMES = frozenset({
    "token", "password", "appsecret", "cipherkey", "cipherkeyencrypted",
    "content", "facebasedata", "map_key", "md5key", "privatekey", "sign",
    "recordfacedata",
})


class ProtocolError(RuntimeError):
    """Base error for sports protocol transport and decoding."""


def mask_secret(value: Any, keep_head: int = 4) -> str:
    """Mask a secret string for safe terminal or log display."""
    text = "" if value is None else str(value)
    if not text:
        return "<empty>"
    if len(text) <= keep_head + 2:
        return "***"
    return text[:keep_head] + "***" + text[-2:]


def redact(obj: Any) -> Any:
    """Recursively copy a JSON-like structure with sensitive values masked."""
    if isinstance(obj, dict):
        return {
            key: (mask_secret(val) if str(key).lower() in SENSITIVE_FIELD_NAMES else redact(val))
            for key, val in obj.items()
        }
    if isinstance(obj, list):
        return [redact(item) for item in obj]
    return obj


def safe_snippet(text: Any, limit: int = 200) -> str:
    """Return a redacted summary of a response body without leaking secrets."""
    raw = "" if text is None else str(text)
    if not raw:
        return "<empty body>"
    trimmed = raw.strip()
    if trimmed[:1] in "{[":
        try:
            return json.dumps(redact(json.loads(trimmed)), ensure_ascii=False)[:limit]
        except (json.JSONDecodeError, ValueError):
            pass
    encoded = raw.encode("utf-8", "replace")
    digest = hashlib.sha256(encoded).hexdigest()[:8]
    return f"<非 JSON 响应 {len(encoded)}B sha256:{digest}>"


class HttpStatusException(ProtocolError):
    """Non-200 HTTP response; mutating requests must not be retried automatically."""

    def __init__(self, status: int, url: str, snippet: str = ""):
        clean = safe_snippet(snippet)
        super().__init__(f"HTTP {status} @ {url}: {clean}")
        self.status = status
        self.url = url
        self.snippet = clean


class TransportOutcomeUnknown(HttpStatusException):
    """Client-side transport failure where server commit state is uncertain."""

    def __init__(self, url: str, detail: str):
        ProtocolError.__init__(self, f"HTTP -1 @ {url}: {detail}")
        self.status = -1
        self.url = url
        self.snippet = detail


class DecodeException(ProtocolError):
    """Response could not be decoded as plaintext JSON, SM4, or SM4+gzip."""


class BusinessException(ProtocolError):
    """Decoded JSON response returned a non-200 business status code."""

    def __init__(self, code: Any, msg: str, payload: Optional[dict] = None):
        super().__init__(f"业务错误 code={code} msg={msg}")
        self.code = code
        self.msg = msg
        self.payload = payload


class FaceRequiredError(ProtocolError):
    """Task requires face verification but no valid face input/parameters exist."""


class RunNotPermittedError(ProtocolError):
    """Server rejected the run start (for example canSport='N') after assigning recordId."""

    def __init__(self, message: str, record_id: Any = None, raw: Any = None):
        super().__init__(message)
        self.record_id = record_id
        self.raw = raw


def _bytes_to_hex(raw: bytes) -> str:
    return hex(int.from_bytes(raw, "big"))[2:].upper()


def encrypt_sm4(value: bytes | str, key: bytes, is_bytes: bool = False) -> str:
    """Encrypt bytes or UTF-8 string using SM4-ECB and return Base64 text."""
    cipher = CryptSM4()
    cipher.set_key(key, SM4_ENCRYPT)
    payload = value if is_bytes else str(value).encode("utf-8")
    return b64encode(cipher.crypt_ecb(payload)).decode("ascii")


def decrypt_sm4(value_b64: str, key: bytes) -> bytes:
    """Decrypt Base64 SM4-ECB ciphertext to raw bytes."""
    cipher = CryptSM4()
    cipher.set_key(key, SM4_DECRYPT)
    return cipher.crypt_ecb(b64decode(value_b64))


def generate_sm4(rng: Optional[_random_module.Random] = None) -> str:
    """Generate a random 16-byte SM4 key encoded as Base64."""
    if rng is None:
        raw = bytes.fromhex(func.random_hex(32))
    else:
        raw = bytes(rng.randrange(256) for _ in range(16))
    return b64encode(raw).decode("ascii")


def md5_sign(platform: str, utc: str, uuid_value: str, appsecret: str) -> str:
    """Compute the request MD5 signature over platform, utc, uuid, and appsecret."""
    plain = f"platform={platform}&utc={utc}&uuid={uuid_value}&appsecret={appsecret}"
    return hashlib.md5(plain.encode("utf-8")).hexdigest()


def _ec_add(p1: Optional[Tuple[int, int]], p2: Optional[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % _SM2_P == 0:
        return None
    if p1 == p2:
        slope = (3 * x1 * x1 + _SM2_A) * pow(2 * y1, _SM2_P - 2, _SM2_P) % _SM2_P
    else:
        slope = (y2 - y1) * pow(x2 - x1, _SM2_P - 2, _SM2_P) % _SM2_P
    x3 = (slope * slope - x1 - x2) % _SM2_P
    y3 = (slope * (x1 - x3) - y1) % _SM2_P
    return (x3, y3)


def _ec_mul(scalar: int, point: Tuple[int, int]) -> Optional[Tuple[int, int]]:
    acc: Optional[Tuple[int, int]] = None
    addend: Optional[Tuple[int, int]] = point
    k = scalar % _SM2_N
    while k:
        if k & 1:
            acc = _ec_add(acc, addend)
        addend = _ec_add(addend, addend)
        k >>= 1
    return acc


def _sm2_decrypt_b64(text_b64: str, private_key_hex: str) -> bytes:
    raw = b64decode(text_b64)
    if not raw or raw[0] != 0x04:
        raise DecodeException("SM2 密文缺少 04 未压缩点前缀")
    body = raw[1:].hex()
    if len(body) < 192:
        raise DecodeException("SM2 密文长度不足")
    c1 = (int(body[:64], 16), int(body[64:128], 16))
    c3, c2 = body[128:192], body[192:]
    shared = _ec_mul(int(private_key_hex, 16), c1)
    if shared is None:
        raise DecodeException("SM2 密钥协商点无效")
    xy = f"{shared[0]:064x}{shared[1]:064x}"
    mask = sm3_kdf(xy.encode("utf-8"), (len(c2) + 1) // 2)
    plain_hex = f"{int(c2, 16) ^ int(mask, 16):0{len(c2)}x}"
    digest = sm3_hash(list(bytes.fromhex(xy[:64] + plain_hex + xy[64:])))
    if digest != c3:
        raise DecodeException("SM2 C3 校验失败")
    return bytes.fromhex(plain_hex)


def _sm2_encrypt_b64(plain: str, public_key_hex: str, k: int) -> str:
    msg_hex = plain.encode("utf-8").hex()
    c1 = _ec_mul(k, (_SM2_GX, _SM2_GY))
    pub = (int(public_key_hex[:64], 16), int(public_key_hex[64:], 16))
    shared = _ec_mul(k, pub)
    if c1 is None or shared is None:
        raise ProtocolError("SM2 加密点乘失败")
    xy = f"{shared[0]:064x}{shared[1]:064x}"
    mask = sm3_kdf(xy.encode("utf-8"), (len(msg_hex) + 1) // 2)
    c2 = f"{int(msg_hex, 16) ^ int(mask, 16):0{len(msg_hex)}x}"
    c3 = sm3_hash(list(bytes.fromhex(xy[:64] + msg_hex + xy[64:])))
    wire = bytes.fromhex("04" + f"{c1[0]:064x}{c1[1]:064x}" + c3 + c2)
    return b64encode(wire).decode("ascii")


class SM2Box:
    """SM2 asymmetric key-envelope cipher with affine fallback on library glitches."""

    _GMSSL_ATTEMPTS = 3

    def __init__(self, public_key: bytes, private_key: Optional[bytes] = None, rng=None):
        self._pub_hex = _bytes_to_hex(public_key[1:])
        self._private_hex = _bytes_to_hex(private_key) if private_key else None
        self._crypt = sm2.CryptSM2(
            public_key=self._pub_hex,
            private_key=self._private_hex or "",
            mode=1,
            asn1=True,
        )
        self._rng = rng
        self.fallback_count = 0

    def _random_k(self) -> int:
        if self._rng is not None:
            return self._rng.randrange(1, _SM2_N)
        return secrets.randbelow(_SM2_N - 1) + 1

    def encrypt_b64(self, text: str) -> str:
        last_exc: Optional[Exception] = None
        for _ in range(self._GMSSL_ATTEMPTS):
            try:
                ct = self._crypt.encrypt(text.encode("utf-8"))
                return b64encode(b"\x04" + ct).decode("ascii")
            except TypeError as exc:
                last_exc = exc
                logger.warning("SM2 encrypt transient error, retrying: %s", exc)
        self.fallback_count += 1
        logger.warning("SM2 encrypt falling back to affine reference after %d failures: %s",
                       self._GMSSL_ATTEMPTS, last_exc)
        return _sm2_encrypt_b64(text, self._pub_hex, self._random_k())

    def decrypt_b64(self, text_b64: str) -> bytes:
        if not self._private_hex:
            raise ProtocolError("SM2Box 缺少私钥，无法解密")
        return _sm2_decrypt_b64(text_b64, self._private_hex)


def decode_response(text: str, sm4_key: bytes) -> str:
    """Decode plaintext JSON, SM4 ciphertext, or SM4+gzip ciphertext."""
    trimmed = (text or "").strip()
    if not trimmed:
        raise DecodeException("服务器返回空响应")
    if trimmed[0] in "{[":
        return trimmed
    try:
        raw = decrypt_sm4(trimmed, sm4_key)
    except Exception as exc:
        raise DecodeException(f"SM4 解密失败: {exc}") from exc
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except OSError as exc:
            raise DecodeException(f"gzip 解压失败: {exc}") from exc
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DecodeException("解密结果不是有效的 UTF-8 文本") from exc


def gzip_payload(raw: bytes) -> bytes:
    """Compress raw bytes into a deterministic RFC 1952 gzip stream matching mobile output."""
    compressor = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed = compressor.compress(raw) + compressor.flush()
    crc = zlib.crc32(raw) & 0xFFFFFFFF
    return _GZIP_CONTAINER_HEADER + compressed + struct.pack("<II", crc, len(raw) & 0xFFFFFFFF)


def join_url(base: str, router: str) -> str:
    """Join base URL and endpoint path without duplicating /api prefixes."""
    left = (base or "").rstrip("/")
    right = router if router.startswith("/") else "/" + router
    if left.endswith("/api") and right.startswith("/api/"):
        right = right[len("/api"):]
    return left + right


@dataclass
class DeviceProfile:
    """Account device identity and cryptographic parameters."""

    platform: str = "android"
    md5key: str = ""
    token: str = ""
    device_id: str = ""
    device_name: str = ""
    app_edition: str = ""
    sys_version: str = ""
    uuid: str = ""
    cipherkey: str = ""
    cipherkey_encrypted: str = ""
    public_key: bytes = b""
    private_key: bytes = b""

    def sm2box(self, need_private: bool = False) -> SM2Box:
        if not self.public_key:
            raise ProtocolError("缺少 SM2 公钥配置")
        priv = self.private_key if (need_private and self.private_key) else None
        return SM2Box(self.public_key, priv)


@dataclass
class RequestContext:
    """Per-request bound signature and SM4 key."""

    uuid: str
    utc: str
    sign: str
    sm4_key_b64: str

    def headers(self, profile: DeviceProfile) -> Dict[str, str]:
        return {
            "Content-Type": "application/json",
            "token": profile.token,
            "isApp": "app",
            "deviceId": profile.device_id,
            "deviceName": profile.device_name,
            "version": profile.app_edition,
            "sysVersion": profile.sys_version,
            "platform": profile.platform,
            "uuid": self.uuid,
            "utc": self.utc,
            "sign": self.sign,
        }


def profile_from_conf(conf: configparser.ConfigParser) -> DeviceProfile:
    """Build a DeviceProfile from a parsed INI configuration."""
    sys_edition = conf.get("User", "sys_edition", fallback="")
    return DeviceProfile(
        platform=conf.get("Yun", "platform", fallback="android"),
        md5key=conf.get("Yun", "md5key", fallback=""),
        token=conf.get("User", "token", fallback=""),
        device_id=conf.get("User", "device_id", fallback=""),
        device_name=conf.get("User", "device_name", fallback=""),
        app_edition=conf.get("Yun", "app_edition", fallback=""),
        sys_version=conf.get("User", "sys_version", fallback="") or sys_edition,
        uuid=conf.get("User", "uuid", fallback=""),
        cipherkey=conf.get("Yun", "cipherkey", fallback=""),
        cipherkey_encrypted=conf.get("Yun", "cipherkeyencrypted", fallback=""),
        public_key=b64decode(conf.get("Yun", "PublicKey", fallback="")),
        private_key=b64decode(conf.get("Yun", "PrivateKey", fallback="")),
    )


class _MockResponse:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text


class FakeTransport:
    """In-memory encrypted transport for offline checks without network I/O."""

    def __init__(
        self,
        responder: Callable[[str, dict], dict],
        sm2box: Optional[SM2Box] = None,
        fixed_pair: Optional[Tuple[str, str]] = None,
        fallback_key_b64: Optional[str] = None,
        require_verified_envelope: bool = False,
    ):
        self._responder = responder
        self._box = sm2box
        self._fixed = {fixed_pair[0]: fixed_pair[1]} if fixed_pair else {}
        self._fallback = fallback_key_b64
        self.require_verified_envelope = require_verified_envelope
        self.calls: list = []

    def __call__(self, url: str, data: str, headers: dict, timeout) -> Any:
        envelope = json.loads(data)
        cipher_key = envelope.get("cipherKey", "")
        verified = True
        if cipher_key in self._fixed:
            sm4_key_b64 = self._fixed[cipher_key]
        else:
            try:
                if self._box is None:
                    raise ProtocolError("缺少 SM2 解密器")
                sm4_key_b64 = self._box.decrypt_b64(cipher_key).decode("utf-8")
            except Exception:
                if self.require_verified_envelope:
                    raise AssertionError("离线信封无法用配置私钥验证")
                if not self._fallback:
                    raise AssertionError("离线传输缺少可用的 SM4 解密密钥")
                sm4_key_b64 = self._fallback
                verified = False

        router = urlparse(url).path or url
        try:
            plain = decode_response(envelope.get("content", ""), b64decode(sm4_key_b64))
            try:
                business = json.loads(plain)
            except (json.JSONDecodeError, ValueError):
                business = {"_raw": plain}
        except DecodeException as exc:
            business = {"_undecodable": str(exc)}

        reply_obj = self._responder(router, envelope)
        encrypted_reply = encrypt_sm4(json.dumps(reply_obj, ensure_ascii=False), b64decode(sm4_key_b64))
        self.calls.append({
            "router": router,
            "url": url,
            "headers": headers,
            "envelope": envelope,
            "sm4_key_b64": sm4_key_b64,
            "envelope_verified": verified,
            "business": business,
        })
        return _MockResponse(200, encrypted_reply)


_SHARED_SESSION: Optional[requests.Session] = None


def _get_session() -> requests.Session:
    global _SHARED_SESSION
    if _SHARED_SESSION is None:
        session = requests.Session()
        session.trust_env = False
        session.headers.clear()
        session.headers.update({
            "User-Agent": _DEFAULT_USER_AGENT,
            "Accept-Encoding": "gzip",
        })
        _SHARED_SESSION = session
    return _SHARED_SESSION


def _live_transport(url: str, data: str, headers: dict, timeout, *, http_urls=()) -> Any:
    require_school_transport(url, allow_http=url in http_urls)
    return _get_session().post(url=url, data=data, headers=headers, timeout=timeout, allow_redirects=False)


def school_transport(base_url, routes=WORKOUT_ROUTES):
    # Bind legacy HTTP permissions to known URLs under the configured school.
    require_school_transport(base_url, allow_http=True)
    urls = frozenset(join_url(base_url, route) for route in routes)
    return partial(_live_transport, http_urls=urls)


def school_account_read_transport(base_url):
    return school_transport(base_url, ACCOUNT_READ_ROUTES)


class SportsApiClient:
    """HTTP client that signs, encrypts, sends, and decodes sports service requests."""

    def __init__(
        self,
        profile: DeviceProfile,
        base_url: str = "",
        transport: Optional[Callable[..., Any]] = None,
        rng: Optional[_random_module.Random] = None,
        now: Optional[Callable[[], int]] = None,
        mono: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], None]] = None,
        timeout: Tuple[float, float] = DEFAULT_TIMEOUT,
        legacy_uuid: bool = False,
    ):
        self.profile = profile
        self.base_url = base_url
        self.transport = transport or school_transport(base_url)
        self.rng = rng
        self._now = now or (lambda: int(time.time()))
        self.now = self._now
        self.mono = mono or time.monotonic
        self.sleep = sleep or time.sleep
        self.timeout = timeout
        self.legacy_uuid = legacy_uuid
        self.last_ctx: Optional[RequestContext] = None
        self.sent: list = []

    def new_context(self, fixed_envelope: bool = False) -> RequestContext:
        prof = self.profile
        rid = prof.uuid if (self.legacy_uuid and prof.uuid) else str(_uuid_module.uuid4()).upper()
        utc = str(self._now())
        sign = md5_sign(prof.platform, utc, rid, prof.md5key)
        if fixed_envelope:
            if not prof.cipherkey:
                raise ProtocolError("固定信封模式缺少 cipherkey 配置")
            sm4_key = prof.cipherkey
        else:
            sm4_key = prof.cipherkey or generate_sm4(self.rng)
        return RequestContext(uuid=rid, utc=utc, sign=sign, sm4_key_b64=sm4_key)

    def build_envelope(self, ctx: RequestContext, content_b64: str, fixed_envelope: bool = False) -> dict:
        prof = self.profile
        if fixed_envelope:
            if not prof.cipherkey_encrypted:
                raise ProtocolError("固定信封模式缺少 cipherkeyencrypted 配置")
            cipher_key = prof.cipherkey_encrypted
        else:
            cipher_key = prof.sm2box().encrypt_b64(ctx.sm4_key_b64)
        return {"cipherKey": cipher_key, "content": content_b64}

    def post(
        self,
        router: str,
        json_text: str = "",
        raw_bytes: Optional[bytes] = None,
        absolute_url: Optional[str] = None,
        fixed_envelope: bool = False,
    ) -> str:
        ctx = self.new_context(fixed_envelope=fixed_envelope)
        key_bytes = b64decode(ctx.sm4_key_b64)
        if raw_bytes is not None:
            content = encrypt_sm4(raw_bytes, key_bytes, is_bytes=True)
        else:
            content = encrypt_sm4(json_text, key_bytes)
        envelope = self.build_envelope(ctx, content, fixed_envelope=fixed_envelope)
        url = absolute_url or join_url(self.base_url, router)
        headers = ctx.headers(self.profile)
        try:
            resp = self.transport(
                url=url,
                data=json.dumps(envelope),
                headers=headers,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise TransportOutcomeUnknown(url, f"传输失败(结果未知，勿自动重发): {exc}") from exc
        self.last_ctx = ctx
        self.sent.append({"router": router, "url": url, "uuid": ctx.uuid, "utc": ctx.utc})
        if resp.status_code != 200:
            raise HttpStatusException(resp.status_code, url, getattr(resp, "text", ""))
        return decode_response(resp.text, key_bytes)

    def post_json(
        self,
        router: str,
        json_text: str = "",
        raw_bytes: Optional[bytes] = None,
        absolute_url: Optional[str] = None,
        fixed_envelope: bool = False,
        raise_on_business_code: bool = False,
    ) -> dict:
        text = self.post(
            router,
            json_text=json_text,
            raw_bytes=raw_bytes,
            absolute_url=absolute_url,
            fixed_envelope=fixed_envelope,
        )
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise DecodeException(f"响应不是有效 JSON: {safe_snippet(text)}") from exc
        if raise_on_business_code and obj.get("code") != 200:
            raise BusinessException(obj.get("code"), str(obj.get("msg", "")), obj)
        return obj
