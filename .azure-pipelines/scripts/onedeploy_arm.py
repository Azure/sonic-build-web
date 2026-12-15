#!/usr/bin/env python3
"""ARM-based OneDeploy helper for network-isolated Azure App Service deployments and slot swaps.

All control-plane actions (Kudu warm-up, OneDeploy submission, build/runtime status polling,
and slot swaps) use management.azure.com via `az rest` / `az webapp deployment slot swap`,
avoiding direct connections to `*.scm.azurewebsites.net` when Public Network Access is disabled
and preventing SAS URL leakage in CLI arguments or logs.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ARM_BASE_URL = "https://management.azure.com"
WEB_API_VERSION = "2024-04-01"
SAFE_VERSION_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Redact query parameters on blob URLs and any SAS / Bearer credentials before logging.
SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:sig|se|sp|sv|sr|st|spr|skoid|sktid|skt|ske|sks|skv|sdd|sip|si)=)[^&\s\"']+",
    re.IGNORECASE,
)
BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]+=*", re.IGNORECASE)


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
                print(f"##vso[task.setvariable variable=_APPSERVICE_EPHEMERAL_SAS;issecret=true]{line}", flush=True)


def set_ado_output_variable(name: str, value: str) -> None:
    if os.environ.get("TF_BUILD", "").lower() == "true" and value:
        print(f"##vso[task.setvariable variable={name};isOutput=true]{value}", flush=True)


LOCK_NON_EXPIRING_PHASES = frozenset({"swapping_to_production", "observing_production"})


def validate_safe_token(field_name: str, value: str) -> None:
    if not value or not SAFE_VERSION_RE.match(value):
        raise ValueError(f"Invalid {field_name} '{value}'; only [A-Za-z0-9._-] characters are allowed.")


def compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class AzCliRunner:
    def __init__(self) -> None:
        self.az_bin = shutil.which("az") or "az"

    def run(self, args: list[str], *, parse_json: bool = True) -> Any:
        cmd = [self.az_bin, *args, "--only-show-errors"]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            err = redact_sensitive_text((proc.stderr or proc.stdout or "").strip())
            safe_cmd = redact_sensitive_text(" ".join(args[:4]))
            raise RuntimeError(f"Azure CLI command '{safe_cmd} ...' failed (exit {proc.returncode}): {err}")
        output = proc.stdout.strip()
        if not parse_json:
            return output
        return json.loads(output) if output else {}

    def arm_request(
        self,
        method: str,
        url: str,
        *,
        body_file: Path | None = None,
        parse_json: bool = True,
        retries_on_transient: int = 4,
        initial_backoff_sec: float = 5.0,
    ) -> Any:
        args = ["rest", "--method", method.upper(), "--url", url]
        if body_file is not None:
            args.extend(["--headers", "Content-Type=application/json", "--body", f"@{body_file}"])

        attempt = 0
        backoff = initial_backoff_sec
        while True:
            attempt += 1
            try:
                return self.run(args, parse_json=parse_json)
            except RuntimeError as exc:
                msg = str(exc)
                # Cold Kudu containers on Linux App Service can transiently return 429/502/503/504 via ARM proxy.
                is_transient = any(code in msg for code in ("429", "TooManyRequests", "502", "503", "504"))
                if not is_transient or attempt > retries_on_transient:
                    raise
                log(
                    f"Transient ARM/Kudu response on {method.upper()} (attempt {attempt}/{retries_on_transient}); "
                    f"retrying in {int(backoff)}s..."
                )
                time.sleep(backoff)
                backoff = min(backoff * 2.0, 45.0)


def build_site_arm_prefix(subscription: str, resource_group: str, webapp_name: str, slot: str | None) -> str:
    base = (
        f"{ARM_BASE_URL}/subscriptions/{subscription}/resourceGroups/{resource_group}"
        f"/providers/Microsoft.Web/sites/{webapp_name}"
    )
    if slot and slot.lower() != "production":
        return f"{base}/slots/{slot}"
    return base


def build_onedeploy_arm_url(
    subscription: str,
    resource_group: str,
    webapp_name: str,
    slot: str | None,
    instance_id: str | None = None,
) -> str:
    prefix = build_site_arm_prefix(subscription, resource_group, webapp_name, slot)
    instance_segment = f"/instances/{instance_id}" if instance_id else ""
    return f"{prefix}{instance_segment}/extensions/onedeploy?api-version={WEB_API_VERSION}"


def build_warmup_arm_url(
    subscription: str,
    resource_group: str,
    webapp_name: str,
    slot: str | None,
    instance_id: str,
) -> str:
    prefix = build_site_arm_prefix(subscription, resource_group, webapp_name, slot)
    return f"{prefix}/instances/{instance_id}/deployments?api-version={WEB_API_VERSION}&warmup=true"


def build_deployments_arm_url(
    subscription: str,
    resource_group: str,
    webapp_name: str,
    slot: str | None,
    deployment_id: str | None = None,
    log_suffix: bool = False,
) -> str:
    prefix = build_site_arm_prefix(subscription, resource_group, webapp_name, slot)
    if not deployment_id:
        return f"{prefix}/deployments?api-version={WEB_API_VERSION}"
    tail = "/log" if log_suffix else ""
    return f"{prefix}/deployments/{deployment_id}{tail}?api-version={WEB_API_VERSION}"


def build_deployment_status_arm_url(
    subscription: str,
    resource_group: str,
    webapp_name: str,
    slot: str | None,
    deployment_id: str,
) -> str:
    prefix = build_site_arm_prefix(subscription, resource_group, webapp_name, slot)
    return f"{prefix}/deploymentStatus/{deployment_id}?api-version={WEB_API_VERSION}"


def validate_version_token(version: str) -> None:
    if not version or not SAFE_VERSION_RE.match(version):
        raise ValueError(f"Unsafe or empty release version '{version}'.")


def cmd_upload(az: AzCliRunner, args: argparse.Namespace) -> int:
    manifest_path = args.manifest.resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    version = str(manifest["version"])
    validate_version_token(version)

    package_name = str(manifest["packageFileName"])
    expected_sha256 = str(manifest["sha256"]).lower()
    zip_path = manifest_path.parent / package_name
    if not zip_path.is_file():
        raise FileNotFoundError(f"Package file referenced by manifest does not exist: {zip_path}")

    actual_sha256 = compute_sha256(zip_path).lower()
    if actual_sha256 != expected_sha256:
        raise RuntimeError(
            f"SHA-256 mismatch for {package_name}: expected {expected_sha256}, computed {actual_sha256}"
        )

    prefix = args.blob_prefix.strip("/")
    zip_blob_name = f"{prefix}/{version}/{package_name}"
    manifest_blob_name = f"{prefix}/{version}/release-manifest.json"

    exists_resp = az.run(
        [
            "storage",
            "blob",
            "exists",
            "--account-name",
            args.storage_account,
            "--container-name",
            args.container,
            "--name",
            zip_blob_name,
            "--auth-mode",
            "login",
            "-o",
            "json",
        ]
    )
    if exists_resp.get("exists"):
        raise RuntimeError(
            f"Immutable release blob '{zip_blob_name}' already exists in '{args.container}'. "
            "Refusing to overwrite historical release artifacts."
        )

    log(f"Uploading verified package {package_name} (sha256={actual_sha256}) to {args.container}/{zip_blob_name}")
    az.run(
        [
            "storage",
            "blob",
            "upload",
            "--account-name",
            args.storage_account,
            "--container-name",
            args.container,
            "--name",
            zip_blob_name,
            "--file",
            str(zip_path),
            "--overwrite",
            "false",
            "--auth-mode",
            "login",
            "-o",
            "json",
        ]
    )
    az.run(
        [
            "storage",
            "blob",
            "upload",
            "--account-name",
            args.storage_account,
            "--container-name",
            args.container,
            "--name",
            manifest_blob_name,
            "--file",
            str(manifest_path),
            "--overwrite",
            "false",
            "--auth-mode",
            "login",
            "-o",
            "json",
        ]
    )
    log(f"Successfully stored immutable release version {version}.")
    return 0


def resolve_remote_manifest(
    az: AzCliRunner,
    storage_account: str,
    container: str,
    blob_prefix: str,
    version: str,
) -> dict[str, Any]:
    prefix = blob_prefix.strip("/")
    manifest_blob_name = f"{prefix}/{version}/release-manifest.json"
    with tempfile.NamedTemporaryFile(mode="w+", suffix=".json", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        az.run(
            [
                "storage",
                "blob",
                "download",
                "--account-name",
                storage_account,
                "--container-name",
                container,
                "--name",
                manifest_blob_name,
                "--file",
                str(tmp_path),
                "--auth-mode",
                "login",
                "-o",
                "none",
            ],
            parse_json=False,
        )
        return json.loads(tmp_path.read_text(encoding="utf-8"))
    finally:
        tmp_path.unlink(missing_ok=True)


def generate_ephemeral_blob_sas_url(
    az: AzCliRunner,
    storage_account: str,
    container: str,
    blob_name: str,
    expiry_minutes: int,
) -> str:
    if not 5 <= expiry_minutes <= 60:
        raise ValueError("SAS expiry must be between 5 and 60 minutes.")

    now_utc = dt.datetime.now(dt.timezone.utc)
    start_str = (now_utc - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%MZ")
    expiry_str = (now_utc + dt.timedelta(minutes=expiry_minutes)).strftime("%Y-%m-%dT%H:%MZ")

    sas_token = az.run(
        [
            "storage",
            "blob",
            "generate-sas",
            "--account-name",
            storage_account,
            "--container-name",
            container,
            "--name",
            blob_name,
            "--permissions",
            "r",
            "--https-only",
            "--auth-mode",
            "login",
            "--as-user",
            "--start",
            start_str,
            "--expiry",
            expiry_str,
            "-o",
            "tsv",
        ],
        parse_json=False,
    ).strip()

    if not sas_token or "sig=" not in sas_token:
        raise RuntimeError("Failed to generate a valid User Delegation SAS token.")

    mask_ado_secret(sas_token)
    return f"https://{storage_account}.blob.core.windows.net/{container}/{blob_name}?{sas_token.lstrip('?')}"


def fetch_kudu_build_failure_logs(
    az: AzCliRunner,
    subscription: str,
    resource_group: str,
    webapp_name: str,
    slot: str | None,
    deployment_id: str,
) -> str:
    try:
        log_url = build_deployments_arm_url(
            subscription, resource_group, webapp_name, slot, deployment_id=deployment_id, log_suffix=True
        )
        entries = az.arm_request("GET", log_url)
        items = entries.get("value", []) if isinstance(entries, dict) else entries
        lines: list[str] = []
        for entry in items or []:
            props = entry.get("properties", entry) if isinstance(entry, dict) else {}
            msg = props.get("message", "")
            log_time = props.get("log_time", "")
            if msg:
                lines.append(f"{log_time} {redact_sensitive_text(str(msg))}")
        return "\n".join(lines[-30:]) if lines else "No detailed Kudu log entries returned via ARM."
    except Exception as exc:  # pylint: disable=broad-except
        return f"Unable to retrieve ARM Kudu deployment logs: {redact_sensitive_text(str(exc))}"


def extract_latest_deployment(deployments_payload: Any) -> dict[str, Any] | None:
    items = deployments_payload.get("value", []) if isinstance(deployments_payload, dict) else deployments_payload
    if not items:
        return None
    for item in items:
        props = item.get("properties", item)
        dep_id = str(props.get("id") or item.get("name") or "")
        if dep_id and "temp" not in dep_id.lower():
            return {"id": dep_id, "properties": props}
    return None


def poll_arm_deployment_completion(
    az: AzCliRunner,
    *,
    subscription: str,
    resource_group: str,
    webapp_name: str,
    slot: str | None,
    previous_deployment_id: str | None,
    timeout_seconds: int,
    poll_interval_seconds: int,
) -> str:
    deadline = time.monotonic() + timeout_seconds
    deployments_url = build_deployments_arm_url(subscription, resource_group, webapp_name, slot)
    confirmed_deployment_id: str | None = None

    log(f"Polling ARM Kudu deployment completion (timeout={timeout_seconds}s)...")
    while time.monotonic() < deadline:
        payload = az.arm_request("GET", deployments_url)
        latest = extract_latest_deployment(payload)
        if latest is not None:
            dep_id = latest["id"]
            props = latest["properties"]
            status = props.get("status")
            complete = bool(props.get("complete"))
            if dep_id != previous_deployment_id or not complete or confirmed_deployment_id == dep_id:
                confirmed_deployment_id = dep_id
                log(f"Kudu deployment id={dep_id} status={status} complete={complete}")
                if complete and status == 3:
                    details = fetch_kudu_build_failure_logs(
                        az, subscription, resource_group, webapp_name, slot, dep_id
                    )
                    raise RuntimeError(
                        f"OneDeploy Kudu/Oryx build failed for deployment '{dep_id}' (status=3).\n{details}"
                    )
                if complete and status == 4:
                    break
        time.sleep(poll_interval_seconds)
    else:
        raise TimeoutError(
            f"Timed out after {timeout_seconds}s waiting for Kudu deployment to finish via ARM."
        )

    assert confirmed_deployment_id is not None
    status_url = build_deployment_status_arm_url(
        subscription, resource_group, webapp_name, slot, confirmed_deployment_id
    )
    build_succeeded_polls = 0
    log(f"Polling ARM runtime startup status for deployment '{confirmed_deployment_id}'...")
    while time.monotonic() < deadline:
        try:
            runtime_resp = az.arm_request("GET", status_url, retries_on_transient=2)
        except RuntimeError as exc:
            if "404" in str(exc) and slot and slot.lower() != "production":
                log("Slot deploymentStatus endpoint returned 404; falling back to ARM site state verification.")
                break
            raise

        props = runtime_resp.get("properties", {})
        runtime_status = props.get("status")
        in_progress = int(props.get("numberOfInstancesInProgress") or 0)
        succeeded = int(props.get("numberOfInstancesSuccessful") or 0)
        failed = int(props.get("numberOfInstancesFailed") or 0)
        log(
            f"Runtime status={runtime_status} "
            f"(inProgress={in_progress}, succeeded={succeeded}, failed={failed})"
        )

        if runtime_status in ("BuildFailed", "RuntimeFailed"):
            errors = redact_sensitive_text(json.dumps(props.get("errors") or []))
            failed_logs = redact_sensitive_text(json.dumps(props.get("failedInstancesLogs") or []))
            raise RuntimeError(
                f"App Service deployment '{confirmed_deployment_id}' failed with status '{runtime_status}'. "
                f"errors={errors} failedInstancesLogs={failed_logs}"
            )

        if runtime_status == "RuntimeSuccessful":
            if failed > 0 or succeeded < 1:
                raise RuntimeError(
                    f"Runtime reported partial/zero healthy instances (succeeded={succeeded}, failed={failed})."
                )
            log(f"Deployment '{confirmed_deployment_id}' reached RuntimeSuccessful across {succeeded} instance(s).")
            return confirmed_deployment_id

        if runtime_status == "BuildSuccessful" and slot and slot.lower() != "production":
            build_succeeded_polls += 1
            if build_succeeded_polls >= 3:
                log(
                    "Staging slot Oryx build succeeded (BuildSuccessful); slot container is idle until "
                    "AlwaysOn or slot-swap warmup probes it."
                )
                break

        time.sleep(poll_interval_seconds)
    else:
        raise TimeoutError(
            f"Timed out after {timeout_seconds}s waiting for RuntimeSuccessful on '{confirmed_deployment_id}'."
        )

    site_url = f"{build_site_arm_prefix(subscription, resource_group, webapp_name, slot)}?api-version={WEB_API_VERSION}"
    site_state = az.arm_request("GET", site_url).get("properties", {})
    if site_state.get("state") != "Running" or site_state.get("availabilityState") != "Normal":
        raise RuntimeError(
            f"Target site/slot is not healthy after deployment: state={site_state.get('state')}, "
            f"availabilityState={site_state.get('availabilityState')}"
        )
    return confirmed_deployment_id


def cmd_deploy(az: AzCliRunner, args: argparse.Namespace) -> int:
    validate_version_token(args.release_version)
    manifest = resolve_remote_manifest(
        az,
        storage_account=args.storage_account,
        container=args.container,
        blob_prefix=args.blob_prefix,
        version=args.release_version,
    )
    if args.expected_sha256 and manifest.get("sha256", "").lower() != args.expected_sha256.lower():
        raise RuntimeError(
            f"Remote manifest SHA-256 ({manifest.get('sha256')}) does not match expected {args.expected_sha256}."
        )

    package_name = str(manifest["packageFileName"])
    blob_name = f"{args.blob_prefix.strip('/')}/{args.release_version}/{package_name}"
    blob_props = az.run(
        [
            "storage",
            "blob",
            "show",
            "--account-name",
            args.storage_account,
            "--container-name",
            args.container,
            "--name",
            blob_name,
            "--auth-mode",
            "login",
            "--query",
            "{contentLength:properties.contentLength}",
            "-o",
            "json",
        ]
    )
    if int(blob_props.get("contentLength") or 0) != int(manifest["packageSizeBytes"]):
        raise RuntimeError(
            f"Remote blob size ({blob_props.get('contentLength')}) mismatches manifest ({manifest['packageSizeBytes']})."
        )

    site_url = (
        f"{build_site_arm_prefix(args.subscription, args.resource_group, args.webapp_name, args.slot)}"
        f"?api-version={WEB_API_VERSION}"
    )
    site_props = az.arm_request("GET", site_url).get("properties", {})
    vnet_subnet_id = site_props.get("virtualNetworkSubnetId")
    vnet_route_all = site_props.get("vnetRouteAllEnabled")
    log(
        f"Target {args.webapp_name} (slot={args.slot or 'production'}): "
        f"state={site_props.get('state')}, publicNetworkAccess={site_props.get('publicNetworkAccess')}, "
        f"vnetRouteAllEnabled={vnet_route_all}, vnetSubnetConfigured={bool(vnet_subnet_id)}"
    )
    if args.require_vnet_integration and not vnet_subnet_id:
        raise RuntimeError(
            f"Target {args.webapp_name}/{args.slot or 'production'} has no virtualNetworkSubnetId configured; "
            f"cannot pull package from network-restricted Blob Storage via OneDeploy."
        )

    instances_url = (
        f"{build_site_arm_prefix(args.subscription, args.resource_group, args.webapp_name, args.slot)}"
        f"/instances?api-version={WEB_API_VERSION}"
    )
    instances = az.arm_request("GET", instances_url).get("value", [])
    instance_id = sorted(item["name"] for item in instances)[0] if instances else None

    if instance_id:
        log(f"Warming up Kudu instance '{instance_id[:12]}...' via ARM control plane...")
        warmup_url = build_warmup_arm_url(
            args.subscription, args.resource_group, args.webapp_name, args.slot, instance_id
        )
        az.arm_request("GET", warmup_url, parse_json=False)

    deployments_url = build_deployments_arm_url(
        args.subscription, args.resource_group, args.webapp_name, args.slot
    )
    pre_latest = extract_latest_deployment(az.arm_request("GET", deployments_url))
    if pre_latest and not bool(pre_latest["properties"].get("complete", True)):
        raise RuntimeError(
            f"Target {args.webapp_name}/{args.slot or 'production'} already has an in-progress "
            f"Kudu deployment ({pre_latest['id']}); refusing concurrent OneDeploy."
        )
    previous_id = pre_latest["id"] if pre_latest else None
    log(f"Pre-deployment latest Kudu deployment ID: {previous_id or 'none'}")

    sas_url = generate_ephemeral_blob_sas_url(
        az,
        storage_account=args.storage_account,
        container=args.container,
        blob_name=blob_name,
        expiry_minutes=args.sas_expiry_minutes,
    )
    onedeploy_payload = {
        "properties": {
            "packageUri": sas_url,
            "type": "zip",
            "clean": True,
            "restart": True,
            "deploymentTag": f"{args.webapp_name}-{args.release_version}",
        }
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as tmp:
        payload_path = Path(tmp.name)
        try:
            os.chmod(payload_path, 0o600)
        except OSError:
            pass
        json.dump(onedeploy_payload, tmp)

    try:
        onedeploy_url = build_onedeploy_arm_url(
            args.subscription, args.resource_group, args.webapp_name, args.slot, instance_id
        )
        log(
            f"Submitting ARM OneDeploy for version {args.release_version} "
            f"(sha256={manifest['sha256']}) to {args.webapp_name}/{args.slot or 'production'}..."
        )
        submit_resp = az.arm_request("PUT", onedeploy_url, body_file=payload_path)
        prov_state = submit_resp.get("properties", {}).get("provisioningState", "Accepted")
        log(f"ARM OneDeploy request accepted (provisioningState={prov_state}).")
    finally:
        payload_path.unlink(missing_ok=True)

    deployment_id = poll_arm_deployment_completion(
        az,
        subscription=args.subscription,
        resource_group=args.resource_group,
        webapp_name=args.webapp_name,
        slot=args.slot,
        previous_deployment_id=previous_id,
        timeout_seconds=args.timeout_seconds,
        poll_interval_seconds=args.poll_interval_seconds,
    )
    set_ado_output_variable("stagingDeploymentId", deployment_id)
    if args.state_out:
        args.state_out.parent.mkdir(parents=True, exist_ok=True)
        args.state_out.write_text(
            json.dumps(
                {
                    "webappName": args.webapp_name,
                    "slot": args.slot or "production",
                    "releaseVersion": args.release_version,
                    "deploymentId": deployment_id,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    log(f"Completed OneDeploy release {args.release_version} -> deploymentId={deployment_id}")
    return 0


def build_lock_blob_name(lock_prefix: str, webapp_name: str) -> str:
    validate_safe_token("webapp_name", webapp_name)
    prefix = lock_prefix.strip("/")
    return f"{prefix}/{webapp_name}.lock.json" if prefix else f"{webapp_name}.lock.json"


def parse_iso_utc(value: str) -> dt.datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(normalized)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def read_existing_lock_blob(
    az: AzCliRunner,
    *,
    storage_account: str,
    container: str,
    blob_name: str,
) -> tuple[dict[str, Any] | None, str | None]:
    exists_resp = az.run(
        [
            "storage",
            "blob",
            "exists",
            "--account-name",
            storage_account,
            "--container-name",
            container,
            "--name",
            blob_name,
            "--auth-mode",
            "login",
        ]
    )
    if not (isinstance(exists_resp, dict) and exists_resp.get("exists") is True):
        return None, None

    props = az.run(
        [
            "storage",
            "blob",
            "show",
            "--account-name",
            storage_account,
            "--container-name",
            container,
            "--name",
            blob_name,
            "--auth-mode",
            "login",
            "--query",
            "{etag:etag}",
        ]
    )
    etag = str(props.get("etag") or "").strip() or None

    with tempfile.NamedTemporaryFile(mode="w+b", suffix=".json", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        az.run(
            [
                "storage",
                "blob",
                "download",
                "--account-name",
                storage_account,
                "--container-name",
                container,
                "--name",
                blob_name,
                "--file",
                str(tmp_path),
                "--auth-mode",
                "login",
                "--no-progress",
            ],
            parse_json=False,
        )
        data = json.loads(tmp_path.read_text(encoding="utf-8"))
        return data, etag
    finally:
        tmp_path.unlink(missing_ok=True)


def cmd_lock(az: AzCliRunner, args: argparse.Namespace) -> int:
    validate_safe_token("owner_run_id", args.owner_run_id)
    validate_safe_token("phase", args.phase)
    blob_name = build_lock_blob_name(args.lock_prefix, args.webapp_name)
    now = dt.datetime.now(dt.timezone.utc)
    expires_at = now + dt.timedelta(minutes=args.ttl_minutes)

    existing, etag = read_existing_lock_blob(
        az,
        storage_account=args.storage_account,
        container=args.container,
        blob_name=blob_name,
    )

    condition_flags: list[str]
    base_record: dict[str, Any] = {}
    if existing is None:
        condition_flags = ["--overwrite", "false", "--if-none-match", "*"]
    else:
        existing_owner = str(existing.get("ownerRunId") or "")
        existing_phase = str(existing.get("phase") or "")
        existing_expiry_str = str(existing.get("expiresAtUtc") or "")
        is_expired = False
        if existing_expiry_str:
            try:
                is_expired = parse_iso_utc(existing_expiry_str) <= now
            except ValueError:
                is_expired = False

        if existing_owner == args.owner_run_id:
            base_record = dict(existing)
            condition_flags = ["--overwrite", "true"] + (["--if-match", etag] if etag else [])
        elif is_expired and existing_phase not in LOCK_NON_EXPIRING_PHASES:
            log(
                f"Taking over expired pre-swap lock from runId={existing_owner} "
                f"(phase={existing_phase}, expiredAt={existing_expiry_str})."
            )
            condition_flags = ["--overwrite", "true"] + (["--if-match", etag] if etag else [])
        else:
            extra_hint = (
                " CRITICAL: Previous release already entered production swap/observation and was not "
                "finalized or rolled back (do NOT assume cancellation/timeout rolled back traffic!). "
                "Verify live slots before running 'unlock --force'."
                if existing_phase in LOCK_NON_EXPIRING_PHASES
                else ""
            )
            raise RuntimeError(
                f"Application release lock '{blob_name}' is held by runId={existing_owner} "
                f"(phase={existing_phase}, releaseVersion={existing.get('releaseVersion')}, "
                f"stagingDeploymentId={existing.get('stagingDeploymentId')}, "
                f"rollbackDeploymentId={existing.get('rollbackDeploymentId')}, "
                f"expiresAtUtc={existing_expiry_str}). Refusing concurrent staging modification.{extra_hint}"
            )

    record = {
        "schemaVersion": 1,
        "webappName": args.webapp_name,
        "ownerRunId": args.owner_run_id,
        "phase": args.phase,
        "releaseVersion": args.release_version or base_record.get("releaseVersion", ""),
        "stagingDeploymentId": args.staging_deployment_id or base_record.get("stagingDeploymentId", ""),
        "rollbackDeploymentId": args.rollback_deployment_id or base_record.get("rollbackDeploymentId", ""),
        "acquiredAtUtc": base_record.get("acquiredAtUtc") or now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updatedAtUtc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expiresAtUtc": expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as tmp:
        payload_path = Path(tmp.name)
        json.dump(record, tmp, indent=2)

    try:
        az.run(
            [
                "storage",
                "blob",
                "upload",
                "--account-name",
                args.storage_account,
                "--container-name",
                args.container,
                "--name",
                blob_name,
                "--file",
                str(payload_path),
                "--content-type",
                "application/json",
                "--auth-mode",
                "login",
                "--no-progress",
                *condition_flags,
            ],
            parse_json=False,
        )
    finally:
        payload_path.unlink(missing_ok=True)

    log(
        f"Release lock '{blob_name}' acquired/updated: ownerRunId={args.owner_run_id}, "
        f"phase={args.phase}, stagingDeploymentId={record['stagingDeploymentId'] or 'n/a'}, "
        f"rollbackDeploymentId={record['rollbackDeploymentId'] or 'n/a'}"
    )
    return 0


def cmd_unlock(az: AzCliRunner, args: argparse.Namespace) -> int:
    blob_name = build_lock_blob_name(args.lock_prefix, args.webapp_name)
    existing, etag = read_existing_lock_blob(
        az,
        storage_account=args.storage_account,
        container=args.container,
        blob_name=blob_name,
    )
    if existing is None:
        log(f"Release lock '{blob_name}' is already absent.")
        return 0

    existing_owner = str(existing.get("ownerRunId") or "")
    if not args.force and existing_owner != args.owner_run_id:
        raise RuntimeError(
            f"Refusing to unlock '{blob_name}': owned by runId={existing_owner} "
            f"(phase={existing.get('phase')}), not caller runId={args.owner_run_id}."
        )

    delete_cmd = [
        "storage",
        "blob",
        "delete",
        "--account-name",
        args.storage_account,
        "--container-name",
        args.container,
        "--name",
        blob_name,
        "--auth-mode",
        "login",
    ]
    if etag:
        delete_cmd.extend(["--if-match", etag])
    az.run(delete_cmd, parse_json=False)
    log(f"Released application lock '{blob_name}' (previousOwner={existing_owner}, phase={existing.get('phase')}).")
    return 0


def snapshot_private_endpoints(site_props: dict[str, Any]) -> dict[str, str]:
    connections = site_props.get("privateEndpointConnections") or []
    result: dict[str, str] = {}
    for item in connections:
        name = str(item.get("name") or item.get("id") or "")
        state = (
            item.get("properties", {})
            .get("privateLinkServiceConnectionState", {})
            .get("status", "Unknown")
        )
        if name:
            result[name] = state
    return result


def resolve_slot_arg(slot_name: str) -> str | None:
    return None if slot_name.lower() == "production" else slot_name


def cmd_swap(az: AzCliRunner, args: argparse.Namespace) -> int:
    source_slot_opt = resolve_slot_arg(args.source_slot)
    target_slot_opt = resolve_slot_arg(args.target_slot)

    target_url = (
        f"{build_site_arm_prefix(args.subscription, args.resource_group, args.webapp_name, target_slot_opt)}"
        f"?api-version={WEB_API_VERSION}"
    )
    src_url = (
        f"{build_site_arm_prefix(args.subscription, args.resource_group, args.webapp_name, source_slot_opt)}"
        f"?api-version={WEB_API_VERSION}"
    )

    target_props = az.arm_request("GET", target_url).get("properties", {})
    src_props = az.arm_request("GET", src_url).get("properties", {})

    for label, props in ((args.target_slot, target_props), (args.source_slot, src_props)):
        if props.get("state") != "Running" or props.get("availabilityState") != "Normal":
            raise RuntimeError(
                f"Slot '{label}' is not healthy before swap: "
                f"state={props.get('state')}, availabilityState={props.get('availabilityState')}"
            )

    target_cfg_url = (
        f"{build_site_arm_prefix(args.subscription, args.resource_group, args.webapp_name, target_slot_opt)}"
        f"/config/web?api-version={WEB_API_VERSION}"
    )
    src_cfg_url = (
        f"{build_site_arm_prefix(args.subscription, args.resource_group, args.webapp_name, source_slot_opt)}"
        f"/config/web?api-version={WEB_API_VERSION}"
    )
    target_fx = az.arm_request("GET", target_cfg_url).get("properties", {}).get("linuxFxVersion")
    src_fx = az.arm_request("GET", src_cfg_url).get("properties", {}).get("linuxFxVersion")
    if target_fx != src_fx:
        raise RuntimeError(
            f"Runtime stack mismatch before swap: {args.target_slot}='{target_fx}' vs {args.source_slot}='{src_fx}'."
        )

    src_latest = extract_latest_deployment(
        az.arm_request(
            "GET",
            build_deployments_arm_url(args.subscription, args.resource_group, args.webapp_name, source_slot_opt),
        )
    )
    if not src_latest or src_latest["properties"].get("status") != 4:
        raise RuntimeError(
            f"Source slot '{args.source_slot}' does not have an active succeeded deployment (status=4); aborting swap."
        )
    if args.expected_source_deployment_id and src_latest["id"] != args.expected_source_deployment_id:
        raise RuntimeError(
            f"Source slot '{args.source_slot}' active deploymentId='{src_latest['id']}' does not match "
            f"expected '{args.expected_source_deployment_id}'! Slot contents changed; aborting swap."
        )

    target_latest = extract_latest_deployment(
        az.arm_request(
            "GET",
            build_deployments_arm_url(args.subscription, args.resource_group, args.webapp_name, target_slot_opt),
        )
    )
    pre_target_id = target_latest["id"] if target_latest else ""
    if args.expected_target_deployment_id and pre_target_id != args.expected_target_deployment_id:
        raise RuntimeError(
            f"Target slot '{args.target_slot}' active deploymentId='{pre_target_id}' does not match "
            f"expected '{args.expected_target_deployment_id}'! Aborting swap."
        )

    pre_pna = target_props.get("publicNetworkAccess")
    pre_pes = snapshot_private_endpoints(target_props)
    log(
        f"Pre-swap {args.target_slot} state: publicNetworkAccess={pre_pna}, "
        f"approvedPrivateEndpoints={sum(1 for v in pre_pes.values() if v == 'Approved')}, "
        f"sourceDeploymentId={src_latest['id']}, targetDeploymentId={pre_target_id or 'none'}"
    )

    log(f"Initiating ARM Slot Swap: {args.source_slot} <-> {args.target_slot}...")
    az.run(
        [
            "webapp",
            "deployment",
            "slot",
            "swap",
            "--subscription",
            args.subscription,
            "--resource-group",
            args.resource_group,
            "--name",
            args.webapp_name,
            "--slot",
            args.source_slot,
            "--target-slot",
            args.target_slot,
            "--action",
            "swap",
        ],
        parse_json=False,
    )

    post_props = az.arm_request("GET", target_url).get("properties", {})
    post_src_props = az.arm_request("GET", src_url).get("properties", {})
    for label, props in ((args.target_slot, post_props), (args.source_slot, post_src_props)):
        if props.get("state") != "Running" or props.get("availabilityState") != "Normal":
            raise RuntimeError(
                f"Slot '{label}' is not healthy after swap: "
                f"state={props.get('state')}, availabilityState={props.get('availabilityState')}"
            )

    post_pna = post_props.get("publicNetworkAccess")
    post_pes = snapshot_private_endpoints(post_props)
    if post_pna != pre_pna:
        raise RuntimeError(
            f"Target {args.target_slot} publicNetworkAccess unexpectedly changed during swap: "
            f"before={pre_pna}, after={post_pna}!"
        )
    if post_pes != pre_pes:
        raise RuntimeError(
            f"Target {args.target_slot} Private Endpoint state changed during swap: "
            f"before={pre_pes}, after={post_pes}!"
        )

    # Note: Azure App Service Slot Swap does not contractually guarantee that Kudu's
    # per-slot `/deployments` history swaps across slots. Record post-swap Kudu IDs for
    # audit only; authoritative serving-version verification is performed via the
    # application's uncached HTTP version response (`X-Release-Version`).
    post_target_latest = extract_latest_deployment(
        az.arm_request(
            "GET",
            build_deployments_arm_url(args.subscription, args.resource_group, args.webapp_name, target_slot_opt),
        )
    )
    post_src_latest = extract_latest_deployment(
        az.arm_request(
            "GET",
            build_deployments_arm_url(args.subscription, args.resource_group, args.webapp_name, source_slot_opt),
        )
    )
    post_target_id = post_target_latest["id"] if post_target_latest else ""
    post_src_id = post_src_latest["id"] if post_src_latest else ""

    set_ado_output_variable("swappedSourceDeploymentId", src_latest["id"])
    set_ado_output_variable("postSwapStagingDeploymentId", post_src_id)
    if args.state_out:
        args.state_out.parent.mkdir(parents=True, exist_ok=True)
        args.state_out.write_text(
            json.dumps(
                {
                    "webappName": args.webapp_name,
                    "sourceSlot": args.source_slot,
                    "targetSlot": args.target_slot,
                    "preSwapSourceDeploymentId": src_latest["id"],
                    "preSwapTargetDeploymentId": pre_target_id,
                    "postSwapTargetDeploymentId": post_target_id,
                    "postSwapSourceDeploymentId": post_src_id,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    log(
        f"Slot swap ARM operation succeeded. {args.target_slot} state=Running/Normal "
        f"(observedKuduId={post_target_id or 'none'}); "
        f"{args.source_slot} state=Running/Normal (observedKuduId={post_src_id or 'none'}); "
        f"Private Link connections verified intact ({len(post_pes)} endpoint(s))."
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    upload_p = subparsers.add_parser("upload", help="Verify SHA-256 and upload immutable release package to Blob.")
    upload_p.add_argument("--manifest", type=Path, required=True, help="Path to release-manifest.json.")
    upload_p.add_argument("--storage-account", required=True)
    upload_p.add_argument("--container", required=True)
    upload_p.add_argument("--blob-prefix", default="releases")

    deploy_p = subparsers.add_parser("deploy", help="Deploy a versioned ZIP from Blob to App Service via ARM OneDeploy.")
    deploy_p.add_argument("--subscription", required=True)
    deploy_p.add_argument("--resource-group", required=True)
    deploy_p.add_argument("--webapp-name", required=True)
    deploy_p.add_argument("--slot", default=None, help="Target deployment slot (e.g. 'staging').")
    deploy_p.add_argument("--storage-account", required=True)
    deploy_p.add_argument("--container", required=True)
    deploy_p.add_argument("--blob-prefix", default="releases")
    deploy_p.add_argument("--release-version", required=True)
    deploy_p.add_argument("--expected-sha256", default="")
    deploy_p.add_argument("--require-vnet-integration", action="store_true")
    deploy_p.add_argument("--state-out", type=Path, default=None)
    deploy_p.add_argument("--sas-expiry-minutes", type=int, default=20)
    deploy_p.add_argument("--timeout-seconds", type=int, default=900)
    deploy_p.add_argument("--poll-interval-seconds", type=int, default=15)

    swap_p = subparsers.add_parser("swap", help="Swap deployment slots via ARM and verify Private Link invariance.")
    swap_p.add_argument("--subscription", required=True)
    swap_p.add_argument("--resource-group", required=True)
    swap_p.add_argument("--webapp-name", required=True)
    swap_p.add_argument("--source-slot", default="staging")
    swap_p.add_argument("--target-slot", default="production")
    swap_p.add_argument("--expected-source-deployment-id", default="")
    swap_p.add_argument("--expected-target-deployment-id", default="")
    swap_p.add_argument("--state-out", type=Path, default=None)

    lock_p = subparsers.add_parser("lock", help="Acquire or update application-wide Blob ETag release lock.")
    lock_p.add_argument("--storage-account", required=True)
    lock_p.add_argument("--container", required=True)
    lock_p.add_argument("--webapp-name", required=True)
    lock_p.add_argument("--owner-run-id", required=True)
    lock_p.add_argument("--phase", required=True)
    lock_p.add_argument("--ttl-minutes", type=int, default=240)
    lock_p.add_argument("--release-version", default="")
    lock_p.add_argument("--staging-deployment-id", default="")
    lock_p.add_argument("--rollback-deployment-id", default="")
    lock_p.add_argument("--lock-prefix", default="locks")

    unlock_p = subparsers.add_parser("unlock", help="Release application-wide Blob ETag release lock.")
    unlock_p.add_argument("--storage-account", required=True)
    unlock_p.add_argument("--container", required=True)
    unlock_p.add_argument("--webapp-name", required=True)
    unlock_p.add_argument("--owner-run-id", default="")
    unlock_p.add_argument("--force", action="store_true")
    unlock_p.add_argument("--lock-prefix", default="locks")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    az = AzCliRunner()

    if args.command == "upload":
        return cmd_upload(az, args)
    if args.command == "deploy":
        return cmd_deploy(az, args)
    if args.command == "swap":
        return cmd_swap(az, args)
    if args.command == "lock":
        return cmd_lock(az, args)
    if args.command == "unlock":
        return cmd_unlock(az, args)
    raise ValueError(f"Unsupported command: {args.command}")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # pylint: disable=broad-except
        print(f"ERROR: {redact_sensitive_text(str(exc))}", file=sys.stderr, flush=True)
        sys.exit(1)
