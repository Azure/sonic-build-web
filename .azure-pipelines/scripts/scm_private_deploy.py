#!/usr/bin/env python3
"""Direct Private Endpoint SCM (.scm) ZIP deployer for network-isolated Azure App Service slots.

Designed for deployments from a private deployment agent pool
over an approved App Service Private Endpoint (`sites-<slot>`):
- Uploads the exact immutable ZIP produced by the Build stage after verifying size and SHA-256.
- Connects TCP exclusively to `--connect-ip` while preserving the original `.scm` hostname for
  TLS SNI, X.509 certificate chain & SAN validation, and HTTP `Host` routing.
- Fails closed immediately on private TCP/TLS failure: never resolves public DNS and never falls
  back to any public endpoint.
- Authenticates strictly with Microsoft Entra OAuth2 Bearer tokens (via WIF `AzureCLI@2`),
  never enabling or using SCM Basic Auth.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import http.client
import http.cookies
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

SAFE_VERSION_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:sig|se|sp|sv|sr|st|spr|skoid|sktid|skt|ske|sks|skv|sdd|sip|si)=)[^&\s\"']+",
    re.IGNORECASE,
)
BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]+=*", re.IGNORECASE)
MANAGEMENT_TOKEN_RESOURCE = "https://management.core.windows.net/"

KUDU_STATUS_SUCCESS = 4
KUDU_FAILED_STATUSES = frozenset({3, 5, 6})


def redact_sensitive_text(text: str) -> str:
    if not text:
        return text
    redacted = SENSITIVE_QUERY_RE.sub(r"\1REDACTED", text)
    return BEARER_RE.sub(r"\1REDACTED", redacted)


def log(message: str) -> None:
    timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{timestamp}] {redact_sensitive_text(message)}", flush=True)


def mask_ado_secret(secret_value: str) -> None:
    if os.environ.get("TF_BUILD", "").lower() == "true" and secret_value:
        for line in secret_value.splitlines():
            if line:
                print(f"##vso[task.setvariable variable=_SCM_ENTRA_BEARER;issecret=true]{line}", flush=True)


def set_ado_output_variable(name: str, value: str) -> None:
    if os.environ.get("TF_BUILD", "").lower() == "true" and value:
        print(f"##vso[task.setvariable variable={name};isOutput=true]{value}", flush=True)


def compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_manifest_and_zip(manifest_path: Path) -> tuple[dict[str, Any], Path]:
    resolved_manifest = manifest_path.resolve()
    if not resolved_manifest.is_file():
        raise FileNotFoundError(f"Release manifest not found: {resolved_manifest}")

    manifest = json.loads(resolved_manifest.read_text(encoding="utf-8"))
    version = str(manifest.get("version") or "")
    if not version or not SAFE_VERSION_RE.match(version):
        raise ValueError(f"Unsafe or missing version '{version}' in {resolved_manifest}")

    package_name = str(manifest.get("packageFileName") or "")
    if not package_name or "/" in package_name or "\\" in package_name:
        raise ValueError(f"Invalid packageFileName '{package_name}' in {resolved_manifest}")

    zip_path = resolved_manifest.parent / package_name
    if not zip_path.is_file():
        raise FileNotFoundError(f"Built ZIP artifact referenced by manifest is missing: {zip_path}")

    expected_size = int(manifest.get("packageSizeBytes") or 0)
    actual_size = zip_path.stat().st_size
    if expected_size <= 0 or actual_size != expected_size:
        raise RuntimeError(
            f"ZIP size mismatch for {package_name}: manifest={expected_size} bytes, actual={actual_size} bytes"
        )

    expected_sha256 = str(manifest.get("sha256") or "").lower()
    actual_sha256 = compute_sha256(zip_path).lower()
    if not expected_sha256 or actual_sha256 != expected_sha256:
        raise RuntimeError(
            f"ZIP SHA-256 mismatch for {package_name}: expected {expected_sha256}, computed {actual_sha256}"
        )

    return manifest, zip_path


def normalize_scm_endpoint(raw_scm_host: str, default_port: int = 443) -> tuple[str, int]:
    cleaned = (raw_scm_host or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError("SCM hostname is empty; configure the internal staging .scm hostname in ADO.")

    if "://" in cleaned:
        parsed = urllib.parse.urlsplit(cleaned)
        if parsed.scheme.lower() != "https":
            raise ValueError(f"SCM endpoint must use HTTPS, got scheme '{parsed.scheme}'.")
        if parsed.username or parsed.password:
            raise ValueError("SCM endpoint must not embed Basic Auth credentials.")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError(f"SCM endpoint must be a bare host or origin without path/query: '{cleaned}'.")
        hostname = (parsed.hostname or "").lower()
        port = parsed.port or default_port
    else:
        if "/" in cleaned or "?" in cleaned or "@" in cleaned:
            raise ValueError(f"Invalid SCM hostname '{cleaned}'.")
        parsed = urllib.parse.urlsplit(f"https://{cleaned}")
        hostname = (parsed.hostname or "").lower()
        port = parsed.port or default_port

    if not hostname:
        raise ValueError(f"Unable to parse SCM hostname from '{raw_scm_host}'.")

    try:
        ipaddress.ip_address(hostname)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if is_ip_literal:
        raise ValueError(
            f"SCM hostname '{hostname}' must be the original .scm DNS name for TLS SNI/certificate validation, not an IP literal."
        )
    if ".scm." not in hostname and not hostname.endswith(".scm"):
        raise ValueError(
            f"Hostname '{hostname}' does not appear to be a Kudu '.scm.' endpoint; refusing upload."
        )
    return hostname, port


def validate_private_connect_ip(raw_ip: str, *, allow_loopback: bool = False) -> str:
    cleaned = (raw_ip or "").strip()
    if not cleaned:
        raise ValueError(
            "Private Endpoint IP (--connect-ip) is required; refusing DNS resolution or public network fallback."
        )
    try:
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid Private Endpoint IP '{cleaned}': {exc}") from exc

    if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_link_local:
        raise ValueError(f"Connect IP '{cleaned}' is not a valid unicast Private Endpoint address.")
    if ip_obj.is_loopback:
        if not allow_loopback:
            raise ValueError("Loopback connect IP is only permitted with a local test CA (--cafile).")
        return str(ip_obj)
    if not ip_obj.is_private or ip_obj.is_global:
        raise ValueError(
            f"Connect IP '{cleaned}' is a public IP address; refusing non-private SCM connection."
        )
    return str(ip_obj)


def fetch_entra_bearer_token() -> str:
    az_bin = shutil.which("az") or "az"
    proc = subprocess.run(
        [
            az_bin,
            "account",
            "get-access-token",
            "--resource",
            MANAGEMENT_TOKEN_RESOURCE,
            "--query",
            "accessToken",
            "-o",
            "tsv",
            "--only-show-errors",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err = redact_sensitive_text((proc.stderr or proc.stdout or "").strip())
        raise RuntimeError(f"Failed to acquire Microsoft Entra access token via Azure CLI: {err}")
    token = proc.stdout.strip()
    if not token:
        raise RuntimeError("Azure CLI returned an empty Microsoft Entra access token.")
    mask_ado_secret(token)
    return token


class _PinnedPrivateHTTPSConnection(http.client.HTTPSConnection):
    """Connects TCP strictly to a Private Endpoint IP while validating TLS SNI/SAN against `host`."""

    def __init__(self, host: str, port: int, *, connect_ip: str, context: ssl.SSLContext, timeout: int) -> None:
        super().__init__(host=host, port=port, context=context, timeout=timeout)
        self._connect_ip = connect_ip

    def connect(self) -> None:
        try:
            raw_sock = socket.create_connection((self._connect_ip, self.port), self.timeout)
        except OSError as exc:
            raise RuntimeError(
                f"Private Endpoint TCP connection to {self._connect_ip}:{self.port} "
                f"(host={self.host}) failed: {exc}. Aborting without public fallback."
            ) from exc

        try:
            server_hostname = self._tunnel_host if self._tunnel_host else self.host
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)
        except ssl.SSLError as exc:
            raw_sock.close()
            raise RuntimeError(
                f"TLS SNI / certificate verification failed for '{self.host}' "
                f"over Private Endpoint {self._connect_ip}:{self.port}: {exc}. Aborting."
            ) from exc


class PrivateScmClient:
    """Fail-closed HTTPS client pinned to a single Private Endpoint IP and `.scm` hostname."""

    def __init__(
        self,
        *,
        scm_host: str,
        scm_port: int,
        connect_ip: str,
        token_provider: Callable[[], str],
        http_timeout: int = 120,
        cafile: str = "",
        token_refresh_seconds: int = 600,
    ) -> None:
        self.scm_host = scm_host
        self.scm_port = scm_port
        self.connect_ip = connect_ip
        self._token_provider = token_provider
        self._http_timeout = http_timeout
        self._token_refresh_seconds = token_refresh_seconds
        self._cached_token = ""
        self._token_acquired_at = 0.0
        self._affinity_cookies: dict[str, str] = {}

        ctx = ssl.create_default_context(cafile=cafile or None)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        self._ssl_context = ctx

    def _bearer_token(self, *, force_refresh: bool = False) -> str:
        now = time.monotonic()
        if force_refresh or not self._cached_token or (now - self._token_acquired_at) >= self._token_refresh_seconds:
            self._cached_token = self._token_provider()
            self._token_acquired_at = now
        return self._cached_token

    def _capture_affinity_cookies(self, resp: http.client.HTTPResponse) -> None:
        raw_headers = resp.msg.get_all("Set-Cookie") or []
        for header_val in raw_headers:
            jar = http.cookies.SimpleCookie()
            jar.load(header_val)
            for name in ("ARRAffinity", "ARRAffinitySameSite"):
                if name in jar and jar[name].value:
                    self._affinity_cookies[name] = jar[name].value

    def request(
        self,
        method: str,
        path_and_query: str,
        *,
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        retries_on_transient: int = 3,
        initial_backoff_sec: float = 4.0,
    ) -> tuple[int, dict[str, str], bytes]:
        if not path_and_query.startswith("/"):
            raise ValueError(f"SCM request path must be relative to pinned host, got '{path_and_query}'.")

        attempt = 0
        backoff = initial_backoff_sec
        while True:
            attempt += 1
            headers: dict[str, str] = {
                "Authorization": f"Bearer {self._bearer_token()}",
                "Cache-Control": "no-cache",
                "User-Agent": "sonic-build-web-scm-deploy/1.0",
            }
            if self._affinity_cookies:
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in sorted(self._affinity_cookies.items()))
            if body is not None:
                headers["Content-Length"] = str(len(body))
            if extra_headers:
                headers.update(extra_headers)

            conn = _PinnedPrivateHTTPSConnection(
                self.scm_host,
                self.scm_port,
                connect_ip=self.connect_ip,
                context=self._ssl_context,
                timeout=self._http_timeout,
            )
            try:
                conn.request(method.upper(), path_and_query, body=body, headers=headers)
                resp = conn.getresponse()
                self._capture_affinity_cookies(resp)
                payload = resp.read()
                status = resp.status
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            finally:
                conn.close()

            if status in (429, 502, 503, 504) and attempt <= retries_on_transient:
                log(
                    f"Transient Kudu SCM HTTP {status} on {method.upper()} {path_and_query} "
                    f"(attempt {attempt}/{retries_on_transient}); retrying in {int(backoff)}s..."
                )
                time.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)
                continue

            return status, resp_headers, payload

    def get_json(self, path_and_query: str, *, retries_on_transient: int = 3) -> Any:
        status, _, payload = self.request("GET", path_and_query, retries_on_transient=retries_on_transient)
        if status in (401, 403):
            detail = redact_sensitive_text(payload.decode("utf-8", errors="replace")[:300])
            raise RuntimeError(
                f"SCM Microsoft Entra authentication/authorization failed (HTTP {status}) on {path_and_query}. "
                f"Verify slot-scoped RBAC and Private Endpoint access (SCM Basic Auth is not used). Details: {detail}"
            )
        if status >= 400:
            detail = redact_sensitive_text(payload.decode("utf-8", errors="replace")[:300])
            raise RuntimeError(f"SCM GET {path_and_query} failed with HTTP {status}: {detail}")
        text = payload.decode("utf-8", errors="replace").strip()
        return json.loads(text) if text else {}


def extract_latest_deployment(deployments_payload: Any) -> dict[str, Any] | None:
    items = deployments_payload.get("value", []) if isinstance(deployments_payload, dict) else deployments_payload
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        props = item.get("properties", item)
        if not isinstance(props, dict):
            continue
        dep_id = str(props.get("id") or item.get("name") or "")
        if dep_id and "temp" not in dep_id.lower():
            return {"id": dep_id, "properties": props}
    return None


def _relative_same_host_path(scm_host: str, candidate_url: str) -> str | None:
    if not candidate_url:
        return None
    if candidate_url.startswith("/"):
        return candidate_url
    parsed = urllib.parse.urlsplit(candidate_url)
    if parsed.scheme.lower() == "https" and (parsed.hostname or "").lower() == scm_host.lower():
        return f"{parsed.path or '/'}{('?' + parsed.query) if parsed.query else ''}"
    return None


def fetch_scm_failure_logs(client: PrivateScmClient, deployment_id: str) -> str:
    try:
        entries = client.get_json(f"/api/deployments/{urllib.parse.quote(deployment_id, safe='')}/log")
        items = entries.get("value", []) if isinstance(entries, dict) else entries
        if not isinstance(items, list):
            return "No structured Kudu log entries returned."

        lines: list[str] = []
        nested_log_path: str | None = None
        for entry in items:
            if not isinstance(entry, dict):
                continue
            props = entry.get("properties", entry)
            msg = str(props.get("message") or "")
            log_time = str(props.get("log_time") or "")
            details_url = str(props.get("details_url") or "")
            if msg:
                lines.append(f"{log_time} {redact_sensitive_text(msg)}")
            rel = _relative_same_host_path(client.scm_host, details_url)
            if rel:
                nested_log_path = rel

        if nested_log_path:
            sub_entries = client.get_json(nested_log_path, retries_on_transient=1)
            sub_items = sub_entries.get("value", []) if isinstance(sub_entries, dict) else sub_entries
            if isinstance(sub_items, list):
                for sub in sub_items[-25:]:
                    if isinstance(sub, dict):
                        sub_props = sub.get("properties", sub)
                        sub_msg = str(sub_props.get("message") or "")
                        sub_time = str(sub_props.get("log_time") or "")
                        if sub_msg:
                            lines.append(f"  {sub_time} {redact_sensitive_text(sub_msg)}")

        return "\n".join(lines[-40:]) if lines else "No Kudu deployment log messages recorded."
    except Exception as exc:  # pylint: disable=broad-except
        return f"Unable to retrieve Kudu deployment logs over Private Endpoint: {redact_sensitive_text(str(exc))}"


def deploy_zip_via_private_scm(
    *,
    manifest_path: Path,
    scm_host_input: str,
    connect_ip_input: str,
    port_override: int | None = None,
    cafile: str = "",
    timeout_seconds: int = 900,
    http_timeout_seconds: int = 120,
    poll_interval_seconds: int = 10,
    state_out: Path | None = None,
    token_provider: Callable[[], str] = fetch_entra_bearer_token,
) -> dict[str, str]:
    manifest, zip_path = verify_manifest_and_zip(manifest_path)
    version = str(manifest["version"])
    expected_sha256 = str(manifest["sha256"]).lower()

    scm_host, parsed_port = normalize_scm_endpoint(scm_host_input)
    scm_port = port_override if port_override is not None else parsed_port
    connect_ip = validate_private_connect_ip(connect_ip_input, allow_loopback=bool(cafile))

    client = PrivateScmClient(
        scm_host=scm_host,
        scm_port=scm_port,
        connect_ip=connect_ip,
        token_provider=token_provider,
        http_timeout=http_timeout_seconds,
        cafile=cafile,
    )

    log(
        f"Verifying Private Endpoint reachability & TLS SNI for '{scm_host}' "
        f"(pinned private endpoint TCP target, Basic Auth disabled)..."
    )
    pre_deployments = client.get_json("/api/deployments")
    pre_latest = extract_latest_deployment(pre_deployments)
    if pre_latest and not bool(pre_latest["properties"].get("complete", True)):
        raise RuntimeError(
            f"Staging SCM already has an active deployment in progress (id={pre_latest['id']}); "
            "refusing concurrent upload."
        )
    previous_id = pre_latest["id"] if pre_latest else None
    log(f"Pre-deploy latest Kudu deploymentId: {previous_id or 'none'}")

    zip_bytes = zip_path.read_bytes()
    publish_path = "/api/publish?type=zip&async=true&clean=true&restart=true"
    log(
        f"Uploading verified artifact {zip_path.name} ({len(zip_bytes)} bytes, "
        f"version={version}, sha256={expected_sha256}) directly to '{scm_host}{publish_path}'..."
    )
    pub_status, pub_headers, pub_body = client.request(
        "POST",
        publish_path,
        body=zip_bytes,
        extra_headers={
            "Content-Type": "application/octet-stream",
            "x-ms-artifact-checksum": expected_sha256,
        },
        retries_on_transient=2,
    )

    if pub_status == 409:
        detail = redact_sensitive_text(pub_body.decode("utf-8", errors="replace")[:300])
        raise RuntimeError(f"SCM deployment conflict (HTTP 409): another deployment is running. {detail}")
    if pub_status in (401, 403):
        detail = redact_sensitive_text(pub_body.decode("utf-8", errors="replace")[:300])
        raise RuntimeError(
            f"SCM rejected Microsoft Entra Bearer upload (HTTP {pub_status}). "
            f"Refusing Basic Auth or public fallback. Details: {detail}"
        )
    if pub_status not in (200, 201, 202):
        detail = redact_sensitive_text(pub_body.decode("utf-8", errors="replace")[:400])
        raise RuntimeError(f"SCM ZIP publish failed with HTTP {pub_status}: {detail}")

    poll_single_path = _relative_same_host_path(scm_host, pub_headers.get("location", ""))
    log(f"SCM accepted ZIP upload (HTTP {pub_status}); polling Kudu/Oryx build completion (timeout={timeout_seconds}s)...")

    deadline = time.monotonic() + timeout_seconds
    confirmed_id: str | None = None
    while time.monotonic() < deadline:
        latest: dict[str, Any] | None = None
        if poll_single_path:
            polled_obj = client.get_json(poll_single_path)
            if isinstance(polled_obj, dict) and (polled_obj.get("id") or polled_obj.get("properties")):
                props = polled_obj.get("properties", polled_obj)
                dep_id = str(props.get("id") or polled_obj.get("name") or "")
                if dep_id and "temp" not in dep_id.lower():
                    latest = {"id": dep_id, "properties": props}

        if latest is None:
            latest = extract_latest_deployment(client.get_json("/api/deployments"))

        if latest is not None:
            dep_id = latest["id"]
            props = latest["properties"]
            status_code = props.get("status")
            complete = bool(props.get("complete"))
            if dep_id != previous_id or not complete or confirmed_id == dep_id or pub_status in (200, 201):
                confirmed_id = dep_id
                log(f"Kudu deployment id={dep_id} status={status_code} complete={complete}")
                if complete and status_code in KUDU_FAILED_STATUSES:
                    failure_logs = fetch_scm_failure_logs(client, dep_id)
                    raise RuntimeError(
                        f"Staging SCM/Oryx deployment '{dep_id}' failed (status={status_code}).\n{failure_logs}"
                    )
                if complete and status_code == KUDU_STATUS_SUCCESS:
                    break

        time.sleep(poll_interval_seconds)
    else:
        raise TimeoutError(
            f"Timed out after {timeout_seconds}s waiting for staging SCM deployment to complete."
        )

    assert confirmed_id is not None
    result = {
        "application": str(manifest.get("application") or "snapshotproxy"),
        "releaseVersion": version,
        "packageFileName": zip_path.name,
        "sha256": expected_sha256,
        "deploymentId": confirmed_id,
    }
    set_ado_output_variable("stagingDeploymentId", confirmed_id)
    set_ado_output_variable("releaseVersion", version)
    if state_out is not None:
        state_out.parent.mkdir(parents=True, exist_ok=True)
        state_out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

    log(f"Staging SCM deployment succeeded: version={version}, deploymentId={confirmed_id}")
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="Path to Build-stage release-manifest.json.")
    parser.add_argument("--scm-host", required=True, help="Staging .scm hostname (from internal ADO config).")
    parser.add_argument("--connect-ip", required=True, help="Private Endpoint IP (required; fails closed if unreachable).")
    parser.add_argument("--port", type=int, default=None, help="Optional HTTPS port override for local testing.")
    parser.add_argument("--cafile", default="", help="Optional CA bundle path for local TLS unit tests.")
    parser.add_argument("--timeout-seconds", type=int, default=900)
    parser.add_argument("--http-timeout-seconds", type=int, default=120)
    parser.add_argument("--poll-interval-seconds", type=int, default=10)
    parser.add_argument("--state-out", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    deploy_zip_via_private_scm(
        manifest_path=args.manifest,
        scm_host_input=args.scm_host,
        connect_ip_input=args.connect_ip,
        port_override=args.port,
        cafile=args.cafile,
        timeout_seconds=args.timeout_seconds,
        http_timeout_seconds=args.http_timeout_seconds,
        poll_interval_seconds=args.poll_interval_seconds,
        state_out=args.state_out,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # pylint: disable=broad-except
        print(f"ERROR: {redact_sensitive_text(str(exc))}", file=sys.stderr, flush=True)
        sys.exit(1)
