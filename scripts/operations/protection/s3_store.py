# SPDX-License-Identifier: MIT
"""Small standard-library S3 adapter for K1-P recovery-point storage."""
from dataclasses import dataclass, field
import datetime
from email.utils import parsedate_to_datetime
import hashlib
import hmac
import http.client
import ipaddress
import os
from pathlib import Path
import re
import ssl
from urllib.parse import quote, urlsplit
import xml.etree.ElementTree as ET

from ..models import OperationError
from .object_store import ObjectStoreError, StoredObject


class S3RequestError(ObjectStoreError):
    """A redacted S3 failure. Never includes endpoint, request headers, or response body."""

    pass


@dataclass(frozen=True)
class S3Config:
    endpoint: str
    bucket: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    region: str = "us-east-1"
    session_token: str = field(default="", repr=False)
    target_id: str = ""

    @classmethod
    def from_env(cls, env=None):
        values = os.environ if env is None else env
        required = ("ATLAS_S3_ENDPOINT", "ATLAS_S3_BUCKET", "ATLAS_S3_ACCESS_KEY",
                    "ATLAS_S3_SECRET_KEY", "ATLAS_S3_TARGET_ID")
        if any(not values.get(name) for name in required):
            raise OperationError("ops.protection.s3_config")
        endpoint = values["ATLAS_S3_ENDPOINT"].rstrip("/")
        try:
            parsed = urlsplit(endpoint)
            parsed.port
        except ValueError:
            raise OperationError("ops.protection.s3_config") from None
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query
                or parsed.fragment or parsed.username or parsed.password):
            raise OperationError("ops.protection.s3_config")
        if parsed.scheme == "http":
            try:
                endpoint_ip = ipaddress.ip_address(parsed.hostname)
            except ValueError:
                raise OperationError("ops.protection.s3_tls_required") from None
            if (values.get("ATLAS_S3_INSECURE_LAB_HTTP") != "1"
                    or not (endpoint_ip.is_private or endpoint_ip.is_loopback
                            or endpoint_ip.is_link_local)):
                raise OperationError("ops.protection.s3_tls_required")
        bucket = values["ATLAS_S3_BUCKET"]
        if (any(ord(char) < 32 for char in endpoint)
                or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
                or ".." in bucket):
            raise OperationError("ops.protection.s3_config")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", values["ATLAS_S3_TARGET_ID"]):
            raise OperationError("ops.protection.s3_config")
        return cls(endpoint, bucket, values["ATLAS_S3_ACCESS_KEY"],
                   values["ATLAS_S3_SECRET_KEY"], values.get("ATLAS_S3_REGION", "us-east-1"),
                   values.get("ATLAS_S3_SESSION_TOKEN", ""), values["ATLAS_S3_TARGET_ID"])


S3Object = StoredObject


def _hmac(key, value):
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).digest()


def _response_indicates_clock_skew(response_headers, *, now=None, max_skew_seconds=900):
    """Use a trusted S3 Date header to distinguish clock errors from bad credentials."""
    response_date = response_headers.get("date")
    if not response_date:
        return False
    try:
        server_time = parsedate_to_datetime(response_date)
    except (TypeError, ValueError, OverflowError):
        return False
    if server_time.tzinfo is None:
        return False
    local_time = now or datetime.datetime.now(datetime.timezone.utc)
    if local_time.tzinfo is None:
        return False
    skew = abs((server_time.astimezone(datetime.timezone.utc)
                - local_time.astimezone(datetime.timezone.utc)).total_seconds())
    return skew > max_skew_seconds


class S3Store:
    """Path-style SigV4 client. The API is deliberately limited to object operations."""

    def __init__(self, config, timeout=30):
        self.config = config
        self.timeout = timeout
        self._endpoint = urlsplit(config.endpoint)
        self._base_path = self._endpoint.path.rstrip("/")

    @property
    def target_id(self):
        return self.config.target_id

    def _request(self, method, key=None, query=None, body=b"", source=None, if_absent=False,
                 download_to=None, max_response_bytes=16 * 1024 * 1024):
        if key is not None and (not isinstance(key, str) or not key or key.startswith("/")
                                or any(part in ("", ".", "..") for part in key.split("/"))
                                or any(ord(c) < 32 for c in key)):
            raise OperationError("ops.protection.s3_key")
        if (max_response_bytes is not None
                and (type(max_response_bytes) is not int or max_response_bytes < 0)):
            raise OperationError("ops.protection.s3_config")
        bucket = quote(self.config.bucket, safe="-_.~")
        object_path = "" if key is None else "/" + "/".join(quote(p, safe="-_.~") for p in key.split("/"))
        canonical_uri = self._base_path + "/" + bucket + object_path
        pairs = sorted((str(k), str(v)) for k, v in (query or {}).items())
        canonical_query = "&".join(quote(k, safe="-_.~") + "=" + quote(v, safe="-_.~") for k, v in pairs)
        path = canonical_uri + ("?" + canonical_query if canonical_query else "")
        host = self._endpoint.hostname
        port = self._endpoint.port
        host_header = host if port is None else f"{host}:{port}"
        payload_hash = hashlib.sha256(body).hexdigest() if source is None else source[1]
        now = datetime.datetime.now(datetime.timezone.utc)
        stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
        headers = {"host": host_header, "x-amz-content-sha256": payload_hash, "x-amz-date": stamp}
        if self.config.session_token:
            headers["x-amz-security-token"] = self.config.session_token
        if if_absent:
            headers["if-none-match"] = "*"
        signed_names = ";".join(sorted(headers))
        canonical_headers = "".join(f"{name}:{headers[name].strip()}\n" for name in sorted(headers))
        canonical_request = "\n".join((method, canonical_uri, canonical_query, canonical_headers,
                                        signed_names, payload_hash))
        scope = f"{day}/{self.config.region}/s3/aws4_request"
        to_sign = "\n".join(("AWS4-HMAC-SHA256", stamp, scope,
                              hashlib.sha256(canonical_request.encode()).hexdigest()))
        signing_key = _hmac(_hmac(_hmac(_hmac(("AWS4" + self.config.secret_key).encode(), day),
                                      self.config.region), "s3"), "aws4_request")
        signature = hmac.new(signing_key, to_sign.encode(), hashlib.sha256).hexdigest()
        headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={self.config.access_key}/{scope}, "
                                     f"SignedHeaders={signed_names}, Signature={signature}")
        if source is None:
            headers["content-length"] = str(len(body))
        else:
            headers["content-length"] = str(source[0])
        conn_type = http.client.HTTPSConnection if self._endpoint.scheme == "https" else http.client.HTTPConnection
        kwargs = {"timeout": self.timeout}
        if conn_type is http.client.HTTPSConnection:
            kwargs["context"] = ssl.create_default_context()
        connection = conn_type(host, port=port, **kwargs)
        download_created = False
        request_succeeded = False
        try:
            connection.putrequest(method, path, skip_host=True)
            for name, value in headers.items():
                connection.putheader(name, value)
            connection.endheaders()
            if source is None:
                if body:
                    connection.send(body)
            else:
                with open(source[2], "rb") as file:
                    while chunk := file.read(1024 * 1024):
                        connection.send(chunk)
            response = connection.getresponse()
            response_headers = {k.lower(): v for k, v in response.getheaders()}
            if not 200 <= response.status < 300:
                # Do not surface S3 bodies: they can contain internal details.
                if response.status in (409, 412):
                    code = "precondition-failed"
                elif response.status == 404:
                    code = "not-found"
                elif response.status in (401, 403):
                    code = ("clock-skew" if _response_indicates_clock_skew(response_headers)
                            else "credential-rejected")
                else:
                    code = "remote-error"
                raise S3RequestError(response.status, code)
            content_length = response_headers.get("content-length")
            announced_size = None
            if content_length is not None:
                try:
                    announced_size = int(content_length)
                except ValueError:
                    raise S3RequestError(0, "invalid-response-size") from None
                if announced_size < 0 or (max_response_bytes is not None
                                          and announced_size > max_response_bytes):
                    raise S3RequestError(0, "response-too-large")
            if download_to is None:
                chunks, total = [], 0
                while True:
                    remaining = (max_response_bytes - total + 1
                                 if max_response_bytes is not None else 1024 * 1024)
                    chunk = response.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    total += len(chunk)
                    if max_response_bytes is not None and total > max_response_bytes:
                        raise S3RequestError(0, "response-too-large")
                    chunks.append(chunk)
                payload = b"".join(chunks)
            else:
                total = 0
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(download_to, flags, 0o600)
                download_created = True
                with os.fdopen(descriptor, "wb") as output:
                    os.fchmod(output.fileno(), 0o600)
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if max_response_bytes is not None and total > max_response_bytes:
                            raise S3RequestError(0, "response-too-large")
                        output.write(chunk)
                payload = b""
            if (method == "GET" and announced_size is not None
                    and total != announced_size):
                raise S3RequestError(0, "unreachable")
            request_succeeded = True
            return payload, response_headers
        except S3RequestError:
            raise
        except (OSError, http.client.HTTPException, ssl.SSLError):
            raise S3RequestError(0, "unreachable") from None
        finally:
            try:
                connection.close()
            finally:
                if download_created and not request_succeeded:
                    Path(download_to).unlink(missing_ok=True)

    def put_bytes(self, key, data, if_absent=False):
        if not isinstance(data, bytes):
            raise TypeError("data must be bytes")
        return self._request("PUT", key, body=data, if_absent=if_absent)[1]

    def create_bucket(self):
        self._request("PUT")

    def delete_bucket(self):
        self._request("DELETE")

    def put_file(self, key, path, if_absent=False):
        file = Path(path)
        digest = hashlib.sha256()
        size = 0
        with file.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                digest.update(chunk)
        self._request("PUT", key, source=(size, digest.hexdigest(), file), if_absent=if_absent)
        return size, digest.hexdigest()

    def get(self, key):
        return self._request("GET", key, max_response_bytes=128 * 1024)[0]

    def delete(self, key):
        try:
            self._request("DELETE", key)
        except ObjectStoreError as exc:
            # S3 DELETE is idempotent for retention retries when the object is already absent.
            if exc.status != 404:
                raise

    def get_to_file(self, key, path, *, max_bytes=None):
        target = Path(path)
        if target.exists() or target.is_symlink():
            raise OperationError("ops.protection.private_file")
        self._request("GET", key, download_to=target, max_response_bytes=max_bytes)

    def head(self, key):
        _, headers = self._request("HEAD", key)
        try:
            return S3Object(key, int(headers["content-length"]), headers.get("etag", "").strip('"'))
        except (KeyError, ValueError):
            raise S3RequestError(0, "invalid-head-response") from None

    def list(self, prefix, continuation_token=None):
        query = {"list-type": "2", "prefix": prefix}
        if continuation_token:
            query["continuation-token"] = continuation_token
        payload, _ = self._request("GET", query=query, max_response_bytes=8 * 1024 * 1024)
        try:
            if (b"\x00" in payload or b"<!DOCTYPE" in payload.upper()
                    or b"<!ENTITY" in payload.upper()):
                raise ValueError()
            root = ET.fromstring(payload)
            ns = "{http://s3.amazonaws.com/doc/2006-03-01/}"
            if root.tag != ns + "ListBucketResult":
                raise ValueError()
            rows = []
            for item in root.findall(ns + "Contents"):
                key = item.findtext(ns + "Key")
                size = int(item.findtext(ns + "Size"))
                if (not key or not key.startswith(prefix) or key.startswith("/") or size < 0
                        or any(part in ("", ".", "..") for part in key.split("/"))
                        or any(ord(char) < 32 for char in key)):
                    raise ValueError()
                rows.append(S3Object(key, size, item.findtext(ns + "ETag", "").strip('"')))
            truncated_value = root.findtext(ns + "IsTruncated")
            if truncated_value not in ("true", "false"):
                raise ValueError()
            truncated = truncated_value == "true"
            token = root.findtext(ns + "NextContinuationToken") if truncated else None
            if truncated and (not token or len(token) > 8192
                              or any(ord(char) < 32 for char in token)):
                raise ValueError()
            return tuple(rows), token
        except (ET.ParseError, TypeError, ValueError):
            raise S3RequestError(0, "invalid-list-response") from None
