"""Minimal client for DigitalOcean Spaces (S3-compatible object storage): put, get, delete.

Used to keep the server's snapshots (history tables and finished page figures) outside the
server, in the same region as the app, so a restart or deploy is ready in seconds instead of
re-reading years of history from the database across continents.

Written on the standard library (AWS Signature V4) instead of boto3, which would add ~50 MB
of memory to the 1 GB container for three calls."""
import hashlib
import hmac
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config


def enabled() -> bool:
    return bool(config.SPACES_BUCKET and config.SPACES_KEY and config.SPACES_SECRET)


def _endpoint_host():
    if config.SPACES_ENDPOINT:
        return urllib.parse.urlparse(config.SPACES_ENDPOINT).netloc or config.SPACES_ENDPOINT
    return f"{config.SPACES_REGION}.digitaloceanspaces.com"


def _hmac(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _request(method, name, body=b"", content_type="application/octet-stream", timeout=120):
    """Signed request for object `name` (path-style URL). Returns (status, body bytes)."""
    host = _endpoint_host()
    key = f"{config.SPACES_PREFIX.strip('/')}/{name}" if config.SPACES_PREFIX else name
    path = "/" + urllib.parse.quote(f"{config.SPACES_BUCKET}/{key}", safe="/-_.~")
    now = time.gmtime()
    amz_date = time.strftime("%Y%m%dT%H%M%SZ", now)
    day = amz_date[:8]
    payload_hash = hashlib.sha256(body).hexdigest()
    headers = {"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    if method == "PUT":
        headers["content-type"] = content_type
        headers["x-amz-acl"] = "private"
    signed = ";".join(sorted(headers))
    canonical = "\n".join([method, path, "", "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)),
                           signed, payload_hash])
    region = config.SPACES_REGION
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = _hmac(("AWS4" + config.SPACES_SECRET).encode(), day)
    for part in (region, "s3", "aws4_request"):
        k = _hmac(k, part)
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={config.SPACES_KEY}/{scope}, "
                                f"SignedHeaders={signed}, Signature={signature}")
    req = urllib.request.Request(f"https://{host}{path}", data=body if method == "PUT" else None,
                                 method=method, headers={k: v for k, v in headers.items() if k != "host"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def put(name: str, data: bytes, content_type="application/octet-stream"):
    for attempt in range(3):
        try:
            status, body = _request("PUT", name, data, content_type)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            status, body = None, str(e).encode()
        if status and 200 <= status < 300:
            return
        if status and 400 <= status < 500:
            break
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Spaces upload of {name} failed ({status}): {body[:300].decode('utf-8', 'replace')}")


def get(name: str):
    """Object bytes, or None if it does not exist."""
    for attempt in range(3):
        try:
            status, body = _request("GET", name)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            status, body = None, str(e).encode()
        if status == 200:
            return body
        if status == 404:
            return None
        if status and 400 <= status < 500:
            break
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Spaces download of {name} failed ({status}): {body[:300].decode('utf-8', 'replace')}")


def delete(name: str):
    status, body = _request("DELETE", name)
    if status not in (200, 204, 404):
        raise RuntimeError(f"Spaces delete of {name} failed ({status})")
