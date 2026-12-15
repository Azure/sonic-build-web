#!/usr/bin/env python3
"""Deterministic HTTP smoke checks for snapshotproxy before and after Slot Swap.

- Pre-swap mode (against closed-PNA staging Private Endpoint): connects directly to
  `--connect-ip` while preserving the original App Service hostname for TLS SNI,
  certificate SAN verification, and HTTP Host routing (equivalent to `curl --resolve`),
  verifying exact HTTP 302 Location headers and `X-Release-Version`.
- Post-swap mode (`--verify-downstream`): verifies live Front Door 302 responses,
  asserts `X-Release-Version`, downloads the Debian Release index, and downloads a
  complete `.deb` package to verify archive structure (`!<arch>\\ndebian-binary`) and
  optional SHA-256 digest.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import ipaddress
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

EXPECTED_REDIRECT_HOST = "http://packages.trafficmanager.net"
DEFAULT_TIMESTAMP = "20250910T001830Z"
DEFAULT_DISTS_SUBPATH = "dists/bookworm/Release"
DEFAULT_POOL_SUBPATH = "pool/main/b/base-files/base-files_12.4+deb12u7_amd64.deb"
MAX_DEB_DOWNLOAD_BYTES = 10 * 1024 * 1024


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D401
        return None


class _PinnedIPHTTPSConnection(http.client.HTTPSConnection):
    """Connects TCP to a Private Endpoint IP while sending the URL hostname as TLS SNI."""

    def __init__(self, host: str, *, connect_ip: str, context: ssl.SSLContext, **kwargs) -> None:
        super().__init__(host, context=context, **kwargs)
        self._connect_ip = connect_ip

    def connect(self) -> None:
        try:
            raw_sock = socket.create_connection((self._connect_ip, self.port), self.timeout, self.source_address)
        except OSError as exc:
            raise RuntimeError(
                f"Private Endpoint TCP connection to {self._connect_ip}:{self.port} "
                f"(host={self.host}) failed: {exc}. Aborting without public fallback."
            ) from exc
        server_hostname = self._tunnel_host if self._tunnel_host else self.host
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)


class _PinnedIPHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, *, connect_ip: str, **kwargs) -> None:
        super().__init__(host, **kwargs)
        self._connect_ip = connect_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._connect_ip, self.port), self.timeout, self.source_address)


class _PinnedIPHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, connect_ip: str, context: ssl.SSLContext) -> None:
        super().__init__(context=context)
        self._connect_ip = connect_ip
        self._ssl_context = context

    def https_open(self, req):  # noqa: ANN001
        return self.do_open(
            lambda host, **kw: _PinnedIPHTTPSConnection(
                host,
                connect_ip=self._connect_ip,
                context=self._ssl_context,
                **kw,
            ),
            req,
        )


class _PinnedIPHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, connect_ip: str) -> None:
        super().__init__()
        self._connect_ip = connect_ip

    def http_open(self, req):  # noqa: ANN001
        return self.do_open(
            lambda host, **kw: _PinnedIPHTTPConnection(host, connect_ip=self._connect_ip, **kw),
            req,
        )


def _request_no_redirect(
    url: str,
    *,
    connect_ip: str = "",
    timeout: int = 20,
    cafile: str = "",
) -> tuple[int, dict[str, str]]:
    ctx = ssl.create_default_context(cafile=cafile or None)
    handlers: list[urllib.request.BaseHandler] = [_NoRedirectHandler()]
    if connect_ip:
        handlers.append(_PinnedIPHTTPSHandler(connect_ip=connect_ip, context=ctx))
        handlers.append(_PinnedIPHTTPHandler(connect_ip=connect_ip))
    else:
        handlers.append(urllib.request.HTTPSHandler(context=ctx))

    opener = urllib.request.build_opener(*handlers)
    headers = {
        "User-Agent": "sonic-build-web-smoke/1.0",
        "Cache-Control": "no-cache",
    }
    req = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.getcode(), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}
        finally:
            exc.close()


def _fetch_full_bytes(url: str, *, max_bytes: int = MAX_DEB_DOWNLOAD_BYTES, timeout: int = 30) -> tuple[int, bytes]:
    headers = {"User-Agent": "sonic-build-web-smoke/1.0", "Cache-Control": "no-cache"}
    req = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        body = resp.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise RuntimeError(f"Downstream payload exceeded {max_bytes} bytes safety limit: {url}")
        content_len = resp.headers.get("Content-Length")
        if content_len is not None and int(content_len) != len(body):
            raise RuntimeError(
                f"Truncated downstream download from {url}: expected {content_len} bytes, got {len(body)}"
            )
        return resp.getcode(), body


def _verify_deb_archive_structure(payload: bytes, source_url: str) -> str:
    if len(payload) < 68 or not payload.startswith(b"!<arch>\n"):
        raise RuntimeError(f"[pool-download] Missing '!<arch>' header from {source_url}: {payload[:16]!r}")
    first_member_name = payload[8:24].decode("ascii", errors="replace").strip()
    if not first_member_name.startswith("debian-binary"):
        raise RuntimeError(
            f"[pool-download] Unexpected first ar member '{first_member_name}' from {source_url} (expected debian-binary)"
        )
    return hashlib.sha256(payload).hexdigest()


def _validate_private_connect_ip(raw_ip: str, *, allow_loopback: bool = False) -> str:
    cleaned = (raw_ip or "").strip()
    if not cleaned:
        raise ValueError(
            "Private Endpoint IP (--connect-ip) is required when --require-private-connect is set."
        )
    ip_obj = ipaddress.ip_address(cleaned)
    if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_link_local:
        raise ValueError(f"Connect IP '{cleaned}' is not a valid unicast Private Endpoint address.")
    if ip_obj.is_loopback:
        if not allow_loopback:
            raise ValueError("Loopback connect IP is only allowed with a local test CA (--cafile).")
        return str(ip_obj)
    if not ip_obj.is_private or ip_obj.is_global:
        raise ValueError(f"Connect IP '{cleaned}' is a public IP; refusing non-private connection.")
    return str(ip_obj)


def derive_app_base_url_from_scm_host(raw_scm_host: str) -> str:
    cleaned = (raw_scm_host or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError("Cannot derive staging base URL from an empty SCM hostname.")
    parsed = urllib.parse.urlsplit(cleaned if "://" in cleaned else f"https://{cleaned}")
    if parsed.scheme.lower() != "https":
        raise ValueError(f"SCM host must use HTTPS, got '{parsed.scheme}'.")
    host = (parsed.hostname or "").lower()
    if ".scm." not in host:
        raise ValueError(
            f"Cannot derive app hostname from '{raw_scm_host}' (missing '.scm.'); pass --base-url explicitly."
        )
    app_host = host.replace(".scm.", ".", 1)
    port_suffix = f":{parsed.port}" if parsed.port and parsed.port != 443 else ""
    return f"https://{app_host}{port_suffix}"


def _normalize_base_url(base_url: str, scm_host: str = "", *, require_private_connect: bool = False) -> str:
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        if not scm_host:
            raise ValueError("Either --base-url or --scm-host must be provided.")
        raw = derive_app_base_url_from_scm_host(scm_host)
    elif "://" not in raw:
        raw = f"https://{raw}"

    parsed = urllib.parse.urlsplit(raw)
    if require_private_connect:
        if parsed.scheme.lower() != "https":
            raise ValueError(f"Private Endpoint smoke checks require HTTPS, got '{raw}'.")
        hostname = parsed.hostname or ""
        try:
            ipaddress.ip_address(hostname)
            is_ip_literal = True
        except ValueError:
            is_ip_literal = False
        if not hostname or is_ip_literal:
            raise ValueError(
                f"Base URL '{raw}' must preserve the original App Service hostname for TLS SNI/certificate validation."
            )
    return raw.rstrip("/")


def run_smoke_checks(
    *,
    base_url: str = "",
    scm_host: str = "",
    connect_ip: str = "",
    require_private_connect: bool = False,
    expected_version: str = "",
    timestamp: str = DEFAULT_TIMESTAMP,
    dists_subpath: str = DEFAULT_DISTS_SUBPATH,
    pool_subpath: str = DEFAULT_POOL_SUBPATH,
    verify_downstream: bool = False,
    expected_deb_sha256: str = "",
    cafile: str = "",
    timeout: int = 20,
) -> str:
    if require_private_connect:
        connect_ip = _validate_private_connect_ip(connect_ip, allow_loopback=bool(cafile))
    base = _normalize_base_url(base_url, scm_host=scm_host, require_private_connect=require_private_connect)
    cases = [
        (
            "dists-redirect",
            f"{base}/snapshot/debian/{timestamp}/{dists_subpath}",
            f"{EXPECTED_REDIRECT_HOST}/debian-snapshot/debian/ts/{timestamp}/{dists_subpath}",
        ),
        (
            "pool-redirect",
            f"{base}/snapshot/debian/{timestamp}/{pool_subpath}",
            f"{EXPECTED_REDIRECT_HOST}/debian-snapshot/debian/{pool_subpath}",
        ),
        (
            "legacy-ts-strip",
            f"{base}/debian-snapshot/debian/ts/{timestamp}/{dists_subpath}",
            f"{EXPECTED_REDIRECT_HOST}/debian-snapshot/debian/{dists_subpath}",
        ),
    ]

    redirected_urls: dict[str, str] = {}
    observed_version = ""
    for name, url, expected_loc in cases:
        code, headers = _request_no_redirect(
            url,
            connect_ip=connect_ip,
            timeout=timeout,
            cafile=cafile,
        )
        actual_loc = headers.get("location", "")
        resp_version = headers.get("x-release-version", "")
        if code != 302 or actual_loc != expected_loc:
            raise RuntimeError(
                f"[{name}] Smoke check failed for {url}: "
                f"expected (302, '{expected_loc}'), got ({code}, '{actual_loc}')"
            )
        if expected_version and resp_version != expected_version:
            raise RuntimeError(
                f"[{name}] Serving version mismatch for {url}: "
                f"expected X-Release-Version='{expected_version}', got '{resp_version or '<missing>'}'"
            )
        if resp_version:
            observed_version = resp_version
        redirected_urls[name] = actual_loc
        version_note = f" (X-Release-Version={resp_version})" if resp_version else ""
        print(f"[PASS] {name}: 302 -> {actual_loc}{version_note}", flush=True)

    if verify_downstream:
        dists_target = _upgrade_to_https_if_frontdoor(redirected_urls["dists-redirect"])
        d_code, d_body = _fetch_full_bytes(dists_target, timeout=timeout)
        d_text = d_body.decode("utf-8", errors="replace")
        if d_code != 200 or ("Codename:" not in d_text and "Suite:" not in d_text):
            raise RuntimeError(
                f"[dists-download] Unexpected downstream response from {dists_target}: HTTP {d_code}"
            )
        print(f"[PASS] dists-download: HTTP {d_code} ({len(d_body)} bytes verified)", flush=True)

        pool_target = _upgrade_to_https_if_frontdoor(redirected_urls["pool-redirect"])
        p_code, p_body = _fetch_full_bytes(pool_target, timeout=timeout)
        if p_code != 200:
            raise RuntimeError(f"[pool-download] Unexpected HTTP status {p_code} from {pool_target}")
        deb_sha256 = _verify_deb_archive_structure(p_body, pool_target)
        if expected_deb_sha256 and deb_sha256.lower() != expected_deb_sha256.lower():
            raise RuntimeError(
                f"[pool-download] .deb SHA-256 mismatch: expected {expected_deb_sha256}, got {deb_sha256}"
            )
        print(
            f"[PASS] pool-download: HTTP {p_code} ({len(p_body)} bytes, "
            f"debian-binary ar verified, sha256={deb_sha256[:16]}...)",
            flush=True,
        )

    return observed_version


def _upgrade_to_https_if_frontdoor(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme == "http" and parsed.netloc == "packages.trafficmanager.net":
        return urllib.parse.urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, parsed.fragment))
    return url


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default="",
        help="Target HTTPS base URL with real hostname (e.g. https://<app>-staging.azurewebsites.net or Front Door URL).",
    )
    parser.add_argument(
        "--scm-host",
        default="",
        help="Optional .scm hostname/URL fallback to derive the corresponding staging app HTTPS URL.",
    )
    parser.add_argument(
        "--connect-ip",
        default="",
        help="Optional Private Endpoint IP (like curl --resolve): connects TCP to this IP while keeping TLS SNI & cert verification against --base-url hostname.",
    )
    parser.add_argument(
        "--require-private-connect",
        action="store_true",
        help="Require --connect-ip to be a valid private IP and enforce HTTPS hostname TLS validation with no public fallback.",
    )
    parser.add_argument(
        "--expected-version",
        default="",
        help="Optional expected X-Release-Version header value (<BuildId>-<shortSha>).",
    )
    parser.add_argument("--expected-deb-sha256", default="", help="Optional SHA-256 of the test .deb file.")
    parser.add_argument("--cafile", default="", help="Optional custom CA bundle path for unit testing.")
    parser.add_argument("--timestamp", default=DEFAULT_TIMESTAMP)
    parser.add_argument("--dists-subpath", default=DEFAULT_DISTS_SUBPATH)
    parser.add_argument("--pool-subpath", default=DEFAULT_POOL_SUBPATH)
    parser.add_argument("--verify-downstream", action="store_true", help="Download full Release index and .deb package.")
    parser.add_argument("--timeout", type=int, default=20)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    run_smoke_checks(
        base_url=args.base_url,
        scm_host=args.scm_host,
        connect_ip=args.connect_ip,
        require_private_connect=args.require_private_connect,
        expected_version=args.expected_version,
        expected_deb_sha256=args.expected_deb_sha256,
        cafile=args.cafile,
        timestamp=args.timestamp,
        dists_subpath=args.dists_subpath,
        pool_subpath=args.pool_subpath,
        verify_downstream=args.verify_downstream,
        timeout=args.timeout,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # pylint: disable=broad-except
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
