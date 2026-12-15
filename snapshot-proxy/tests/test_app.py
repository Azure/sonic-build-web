import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SNAPSHOT_PROXY_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SNAPSHOT_PROXY_DIR.parent
SCRIPTS_DIR = REPO_ROOT / ".azure-pipelines" / "scripts"

if str(SNAPSHOT_PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(SNAPSHOT_PROXY_DIR))

import app as snapshot_app  # noqa: E402


def _load_script_module(module_name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


package_app = _load_script_module(
    "package_app", SCRIPTS_DIR / "package_app.py"
)
onedeploy_arm = _load_script_module(
    "onedeploy_arm", SCRIPTS_DIR / "onedeploy_arm.py"
)
scm_private_deploy = _load_script_module(
    "scm_private_deploy", SCRIPTS_DIR / "scm_private_deploy.py"
)
smoke_snapshotproxy = _load_script_module(
    "smoke_snapshotproxy", SCRIPTS_DIR / "smoke_snapshotproxy.py"
)


class SnapshotProxyRedirectTests(unittest.TestCase):
    def setUp(self) -> None:
        snapshot_app.app.config["TESTING"] = True
        self.client = snapshot_app.app.test_client()

    def test_snapshot_dists_preserves_timestamp_and_inserts_ts_segment(self) -> None:
        cases = [
            (
                "/snapshot/debian/20250910T001830Z/dists/bookworm/InRelease",
                "http://packages.trafficmanager.net/debian-snapshot/debian/ts/20250910T001830Z/dists/bookworm/InRelease",
            ),
            (
                "/snapshot/debian-security/20251101T120000Z/dists/bookworm-security/main/binary-amd64/by-hash/SHA256/abcdef",
                "http://packages.trafficmanager.net/debian-snapshot/debian-security/ts/20251101T120000Z/dists/bookworm-security/main/binary-amd64/by-hash/SHA256/abcdef",
            ),
        ]
        for request_path, expected_location in cases:
            with self.subTest(request_path=request_path):
                resp = self.client.get(request_path, follow_redirects=False)
                self.assertEqual(resp.status_code, 302)
                self.assertEqual(resp.headers["Location"], expected_location)

    def test_snapshot_pool_strips_timestamp(self) -> None:
        cases = [
            (
                "/snapshot/debian/20250910T001830Z/pool/main/c/curl/curl_7.88.1-10+deb12u8_amd64.deb",
                "http://packages.trafficmanager.net/debian-snapshot/debian/pool/main/c/curl/curl_7.88.1-10+deb12u8_amd64.deb",
            ),
            (
                "/snapshot/debian-security/20251101T120000Z/pool/updates/main/o/openssl/openssl_3.0.15_arm64.deb",
                "http://packages.trafficmanager.net/debian-snapshot/debian-security/pool/updates/main/o/openssl/openssl_3.0.15_arm64.deb",
            ),
        ]
        for request_path, expected_location in cases:
            with self.subTest(request_path=request_path):
                resp = self.client.get(request_path, follow_redirects=False)
                self.assertEqual(resp.status_code, 302)
                self.assertEqual(resp.headers["Location"], expected_location)

    def test_snapshot_unknown_category_redirects_to_na(self) -> None:
        resp = self.client.get(
            "/snapshot/debian/20250910T001830Z/project/trace/ftp-master.debian.org",
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "http://packages.trafficmanager.net/debian-snapshot/NA")

    def test_debian_snapshot_strips_ts_segment(self) -> None:
        cases = [
            (
                "/debian-snapshot/debian/ts/20250910T001830Z/dists/bookworm/Release",
                "http://packages.trafficmanager.net/debian-snapshot/debian/dists/bookworm/Release",
            ),
            (
                "/debian-snapshot/debian/ts/20250910T001830Z/pool/main/f/flask/python3-flask.deb",
                "http://packages.trafficmanager.net/debian-snapshot/debian/pool/main/f/flask/python3-flask.deb",
            ),
            (
                "/debian-snapshot/debian/pool/main/f/flask/python3-flask.deb",
                "http://packages.trafficmanager.net/debian-snapshot/debian/pool/main/f/flask/python3-flask.deb",
            ),
        ]
        for request_path, expected_location in cases:
            with self.subTest(request_path=request_path):
                resp = self.client.get(request_path, follow_redirects=False)
                self.assertEqual(resp.status_code, 302)
                self.assertEqual(resp.headers["Location"], expected_location)

    def test_root_path_returns_404(self) -> None:
        resp = self.client.get("/", follow_redirects=False)
        self.assertEqual(resp.status_code, 404)

    def test_version_endpoint_and_response_header_preserve_redirect_behavior(self) -> None:
        ver_resp = self.client.get("/__version")
        self.assertEqual(ver_resp.status_code, 200)
        self.assertIn("no-store", ver_resp.headers.get("Cache-Control", ""))
        payload = ver_resp.get_json()
        self.assertEqual(payload["application"], "snapshotproxy")
        self.assertTrue(payload["version"])

        redir_resp = self.client.get(
            "/snapshot/debian/20250910T001830Z/dists/bookworm/Release",
            follow_redirects=False,
        )
        self.assertEqual(redir_resp.status_code, 302)
        self.assertEqual(redir_resp.headers.get("X-Release-Version"), payload["version"])


class PackagingAndOneDeployHelperTests(unittest.TestCase):
    def test_package_builds_clean_root_zip_in_allowlist_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            out_dir = Path(tmp_dir)
            manifest = package_app.build_package(
                app_name="snapshotproxy",
                source_dir=SNAPSHOT_PROXY_DIR,
                output_dir=out_dir,
                build_id="999001",
                commit_sha="bea6075ddc345f223fcd1acf97a99370a1aeb28f",
                include_files=["app.py", "requirements.txt", ".deployment"],
                runtime="PYTHON|3.13",
            )
            self.assertEqual(manifest["version"], "999001-bea6075ddc34")
            self.assertEqual(
                sorted(manifest["files"]),
                [".deployment", "app.py", "release-metadata.json", "requirements.txt"],
            )

            zip_path = out_dir / str(manifest["packageFileName"])
            self.assertTrue(zip_path.is_file())
            self.assertEqual(package_app.compute_sha256(zip_path), manifest["sha256"])

    def test_package_directory_tree_mode_supports_nodejs_apps_and_excludes_dev_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            app_dir = root / "sample-node-app"
            out_dir = root / "out"
            (app_dir / "src").mkdir(parents=True)
            (app_dir / "node_modules" / "express").mkdir(parents=True)
            (app_dir / "test").mkdir(parents=True)
            (app_dir / ".vscode").mkdir(parents=True)
            (app_dir / "package.json").write_text('{"name":"sample"}\n', encoding="utf-8")
            (app_dir / "src" / "index.js").write_text("console.log('ok');\n", encoding="utf-8")
            (app_dir / "node_modules" / "express" / "index.js").write_text("module.exports = {};\n", encoding="utf-8")
            (app_dir / "test" / "index.test.js").write_text("throw new Error('excluded');\n", encoding="utf-8")
            (app_dir / ".vscode" / "settings.json").write_text("{}\n", encoding="utf-8")
            (app_dir / "README.md").write_text("# ignored\n", encoding="utf-8")
            (app_dir / ".env.local").write_text("SECRET=1\n", encoding="utf-8")

            manifest = package_app.build_package(
                app_name="sonic-build",
                source_dir=app_dir,
                output_dir=out_dir,
                build_id="1001",
                commit_sha="bea6075ddc345f223fcd1acf97a99370a1aeb28f",
                runtime="NODE|26",
            )
            self.assertEqual(
                sorted(manifest["files"]),
                ["node_modules/express/index.js", "package.json", "release-metadata.json", "src/index.js"],
            )

    def test_redact_sensitive_text_scrubs_sas_and_bearer_tokens(self) -> None:
        raw = (
            "https://examplestorage.blob.core.windows.net/releases/pkg.zip"
            "?sv=2024-11-04&sr=b&sp=r&se=2026-12-16T01%3A00Z&skoid=abc-123&sig=SuperSecretSig%2B123=="
            " Authorization: Bearer eyJhbGciOiJSUzI1NiJ9.payload.signature"
        )
        redacted = onedeploy_arm.redact_sensitive_text(raw)
        self.assertNotIn("SuperSecretSig", redacted)
        self.assertNotIn("abc-123", redacted)
        self.assertNotIn("eyJhbGciOiJSUzI1NiJ9", redacted)
        self.assertIn("sig=REDACTED", redacted)
        self.assertIn("Bearer REDACTED", redacted)

    def test_slot_and_production_arm_urls_never_target_scm_hostname(self) -> None:
        slot_url = onedeploy_arm.build_onedeploy_arm_url(
            "00000000-0000-0000-0000-000000000000",
            "rg-demo",
            "app-demo",
            "staging",
            "inst01",
        )
        prod_url = onedeploy_arm.build_onedeploy_arm_url(
            "00000000-0000-0000-0000-000000000000",
            "rg-demo",
            "app-demo",
            None,
            None,
        )
        self.assertTrue(slot_url.startswith("https://management.azure.com/"))
        self.assertIn("/sites/app-demo/slots/staging/instances/inst01/extensions/onedeploy", slot_url)
        self.assertNotIn(".scm.", slot_url)
        self.assertIn("/sites/app-demo/extensions/onedeploy", prod_url)
        self.assertNotIn("/slots/", prod_url)

    def test_poll_arm_deployment_detects_runtime_failure(self) -> None:
        fake_az = mock.MagicMock()
        fake_az.arm_request.side_effect = [
            {"value": [{"properties": {"id": "dep-new", "status": 4, "complete": True}}]},
            {
                "properties": {
                    "status": "RuntimeFailed",
                    "numberOfInstancesInProgress": 0,
                    "numberOfInstancesSuccessful": 0,
                    "numberOfInstancesFailed": 1,
                    "errors": [{"extendedCode": "ContainerCrash", "message": "App exited"}],
                    "failedInstancesLogs": [],
                }
            },
        ]
        with self.assertRaises(RuntimeError) as ctx:
            onedeploy_arm.poll_arm_deployment_completion(
                fake_az,
                subscription="00000000-0000-0000-0000-000000000000",
                resource_group="rg-demo",
                webapp_name="app-demo",
                slot="staging",
                previous_deployment_id="dep-old",
                timeout_seconds=30,
                poll_interval_seconds=0,
            )
        self.assertIn("RuntimeFailed", str(ctx.exception))

    def test_poll_arm_deployment_detects_oryx_build_failure_and_redacts_logs(self) -> None:
        fake_az = mock.MagicMock()
        fake_az.arm_request.side_effect = [
            {"value": [{"properties": {"id": "dep-bad-build", "status": 3, "complete": True}}]},
            {
                "value": [
                    {
                        "properties": {
                            "log_time": "2026-12-15T01:00:00Z",
                            "message": "Oryx failed fetching https://acct.blob.core.windows.net/c/p.zip?sig=Secret123",
                        }
                    }
                ]
            },
        ]
        with self.assertRaises(RuntimeError) as ctx:
            onedeploy_arm.poll_arm_deployment_completion(
                fake_az,
                subscription="00000000-0000-0000-0000-000000000000",
                resource_group="rg-demo",
                webapp_name="app-demo",
                slot="staging",
                previous_deployment_id="dep-old",
                timeout_seconds=30,
                poll_interval_seconds=0,
            )
        err = str(ctx.exception)
        self.assertIn("status=3", err)
        self.assertNotIn("Secret123", err)
        self.assertIn("sig=REDACTED", err)

    def test_upload_refuses_to_overwrite_existing_immutable_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            out_dir = Path(tmp_dir)
            package_app.build_package(
                app_name="snapshotproxy",
                source_dir=SNAPSHOT_PROXY_DIR,
                output_dir=out_dir,
                build_id="999002",
                commit_sha="bea6075ddc345f223fcd1acf97a99370a1aeb28f",
                include_files=["app.py", "requirements.txt", ".deployment"],
            )
            fake_az = mock.MagicMock()
            fake_az.run.return_value = {"exists": True}
            args = onedeploy_arm.build_parser().parse_args(
                [
                    "upload",
                    "--manifest",
                    str(out_dir / "release-manifest.json"),
                    "--storage-account",
                    "examplestorage",
                    "--container",
                    "snapshotproxy-releases",
                ]
            )
            with self.assertRaises(RuntimeError) as ctx:
                onedeploy_arm.cmd_upload(fake_az, args)
            self.assertIn("Refusing to overwrite historical release artifacts", str(ctx.exception))

    def test_swap_verifies_pre_swap_staging_id_and_tolerates_unswapped_kudu_history(self) -> None:
        pe_payload = [
            {
                "name": "pe-frontdoor",
                "properties": {"privateLinkServiceConnectionState": {"status": "Approved"}},
            }
        ]
        site_healthy = {
            "properties": {
                "state": "Running",
                "availabilityState": "Normal",
                "publicNetworkAccess": "Disabled",
                "privateEndpointConnections": pe_payload,
            }
        }
        fake_az = mock.MagicMock()
        # Even if Kudu's per-slot /deployments history stays unchanged after swap,
        # cmd_swap succeeds because live serving version is verified via HTTP X-Release-Version.
        fake_az.arm_request.side_effect = [
            site_healthy,
            site_healthy,
            {"properties": {"linuxFxVersion": "PYTHON|3.13"}},
            {"properties": {"linuxFxVersion": "PYTHON|3.13"}},
            {"value": [{"properties": {"id": "dep-staging-v2", "status": 4, "complete": True}}]},
            {"value": [{"properties": {"id": "dep-prod-v1", "status": 4, "complete": True}}]},
            site_healthy,
            site_healthy,
            {"value": [{"properties": {"id": "dep-prod-v1", "status": 4, "complete": True}}]},
            {"value": [{"properties": {"id": "dep-staging-v2", "status": 4, "complete": True}}]},
        ]
        args = onedeploy_arm.build_parser().parse_args(
            [
                "swap",
                "--subscription",
                "00000000-0000-0000-0000-000000000000",
                "--resource-group",
                "rg-demo",
                "--webapp-name",
                "app-demo",
                "--source-slot",
                "staging",
                "--target-slot",
                "production",
                "--expected-source-deployment-id",
                "dep-staging-v2",
            ]
        )
        rc = onedeploy_arm.cmd_swap(fake_az, args)
        self.assertEqual(rc, 0)
        fake_az.run.assert_called_once()

    def test_swap_aborts_if_staging_slot_was_overwritten_by_another_version(self) -> None:
        site_healthy = {
            "properties": {
                "state": "Running",
                "availabilityState": "Normal",
                "publicNetworkAccess": "Disabled",
                "privateEndpointConnections": [],
            }
        }
        fake_az = mock.MagicMock()
        fake_az.arm_request.side_effect = [
            site_healthy,
            site_healthy,
            {"properties": {"linuxFxVersion": "PYTHON|3.13"}},
            {"properties": {"linuxFxVersion": "PYTHON|3.13"}},
            {"value": [{"properties": {"id": "dep-unexpected-v3", "status": 4, "complete": True}}]},
        ]
        args = onedeploy_arm.build_parser().parse_args(
            [
                "swap",
                "--subscription",
                "00000000-0000-0000-0000-000000000000",
                "--resource-group",
                "rg-demo",
                "--webapp-name",
                "app-demo",
                "--source-slot",
                "staging",
                "--target-slot",
                "production",
                "--expected-source-deployment-id",
                "dep-expected-v2",
            ]
        )
        with self.assertRaises(RuntimeError) as ctx:
            onedeploy_arm.cmd_swap(fake_az, args)
        self.assertIn("Slot contents changed; aborting swap", str(ctx.exception))
        fake_az.run.assert_not_called()

    def test_observing_production_lock_blocks_concurrent_run_even_if_ttl_passed(self) -> None:
        fake_az = mock.MagicMock()
        with mock.patch.object(
            onedeploy_arm,
            "read_existing_lock_blob",
            return_value=(
                {
                    "ownerRunId": "100",
                    "phase": "observing_production",
                    "releaseVersion": "100-abcdef123456",
                    "stagingDeploymentId": "dep-v2",
                    "rollbackDeploymentId": "dep-v1",
                    "expiresAtUtc": "2020-01-01T00:00:00Z",
                },
                '"0xETAG"',
            ),
        ):
            args = onedeploy_arm.build_parser().parse_args(
                [
                    "lock",
                    "--storage-account",
                    "examplestorage",
                    "--container",
                    "releases",
                    "--webapp-name",
                    "app-demo",
                    "--owner-run-id",
                    "101",
                    "--phase",
                    "staging_deploy",
                ]
            )
            with self.assertRaises(RuntimeError) as ctx:
                onedeploy_arm.cmd_lock(fake_az, args)
            self.assertIn("CRITICAL: Previous release already entered production swap/observation", str(ctx.exception))
            fake_az.run.assert_not_called()

    def test_smoke_script_validates_version_header_connect_ip_and_full_deb_sha256(self) -> None:
        import hashlib
        import http.server
        import threading

        sample_deb = b"!<arch>\ndebian-binary   0           0     0     100644  4         `\n2.0\n"
        sample_deb_sha = hashlib.sha256(sample_deb).hexdigest()
        seen_hosts: list[str] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                seen_hosts.append(self.headers.get("Host", ""))
                with snapshot_app.app.test_client() as client:
                    resp = client.get(self.path, follow_redirects=False)
                self.send_response(resp.status_code)
                for k, v in resp.headers.items():
                    if k.lower() not in ("content-length", "server", "date"):
                        self.send_header(k, v)
                self.send_header("X-Release-Version", "5001-bea6075ddc34")
                self.end_headers()

            def log_message(self, fmt, *args):  # noqa: ANN001
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def fake_fetch_full_bytes(url: str, **kwargs):
                if url.endswith("/Release"):
                    return 200, b"Origin: Debian\nSuite: stable\nCodename: bookworm\n"
                return 200, sample_deb

            with mock.patch.object(smoke_snapshotproxy, "_fetch_full_bytes", side_effect=fake_fetch_full_bytes):
                observed = smoke_snapshotproxy.run_smoke_checks(
                    base_url=f"http://staging-slot.example.invalid:{port}",
                    connect_ip="127.0.0.1",
                    expected_version="5001-bea6075ddc34",
                    expected_deb_sha256=sample_deb_sha,
                    verify_downstream=True,
                )
            self.assertEqual(observed, "5001-bea6075ddc34")
            self.assertTrue(all(h.startswith("staging-slot.example.invalid:") for h in seen_hosts))

            with self.assertRaises(RuntimeError) as mismatch_ctx:
                smoke_snapshotproxy.run_smoke_checks(
                    base_url=f"http://staging-slot.example.invalid:{port}",
                    connect_ip="127.0.0.1",
                    expected_version="9999-wrongversion",
                )
            self.assertIn("Serving version mismatch", str(mismatch_ctx.exception))
        finally:
            server.shutdown()
            server.server_close()

    def test_smoke_script_derives_app_url_from_scm_host_and_enforces_private_ip(self) -> None:
        self.assertEqual(
            smoke_snapshotproxy.derive_app_base_url_from_scm_host(
                "example-staging.scm.westus3-01.azurewebsites.net"
            ),
            "https://example-staging.westus3-01.azurewebsites.net",
        )
        self.assertEqual(
            smoke_snapshotproxy.derive_app_base_url_from_scm_host(
                "https://example-staging.scm.westus3-01.azurewebsites.net:8443/"
            ),
            "https://example-staging.westus3-01.azurewebsites.net:8443",
        )
        with self.assertRaises(ValueError):
            smoke_snapshotproxy.run_smoke_checks(
                scm_host="example-staging.scm.westus3-01.azurewebsites.net",
                connect_ip="20.10.20.30",
                require_private_connect=True,
            )


def _find_openssl_executable() -> str:
    import shutil

    found = shutil.which("openssl")
    if found:
        return found
    git_bin = shutil.which("git")
    if git_bin:
        git_root = Path(git_bin).resolve().parents[1]
        for rel in ("usr/bin/openssl.exe", "mingw64/bin/openssl.exe", "ucrt64/bin/openssl.exe"):
            candidate = git_root / rel
            if candidate.is_file():
                return str(candidate)
    raise unittest.SkipTest("openssl binary not found for local TLS SAN certificate generation")


def _generate_self_signed_san_cert(temp_dir: Path, dns_names: list[str]) -> tuple[Path, Path]:
    import subprocess

    openssl_bin = _find_openssl_executable()
    cert_path = temp_dir / "server-cert.pem"
    key_path = temp_dir / "server-key.pem"
    san_ext = "subjectAltName=" + ",".join(f"DNS:{name}" for name in dns_names)
    env = dict(**{k: v for k, v in __import__("os").environ.items()}, MSYS_NO_PATHCONV="1")
    subprocess.run(
        [
            openssl_bin,
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-days",
            "1",
            "-subj",
            f"/CN={dns_names[0]}",
            "-addext",
            san_ext,
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
        ],
        check=True,
        capture_output=True,
        env=env,
    )
    return cert_path, key_path


class PrivateScmDeployTests(unittest.TestCase):
    def _build_package(self, out_dir: Path) -> Path:
        package_app.build_package(
            app_name="snapshotproxy",
            source_dir=SNAPSHOT_PROXY_DIR,
            output_dir=out_dir,
            include_files=["app.py", "requirements.txt", ".deployment"],
            runtime="PYTHON|3.13",
            build_id="8801",
            commit_sha="bea6075ddc341111222233334444555566667777",
        )
        return out_dir / "release-manifest.json"

    def test_rejects_public_or_missing_connect_ip_and_non_scm_or_http_hosts(self) -> None:
        with self.assertRaises(ValueError):
            scm_private_deploy.validate_private_connect_ip("")
        with self.assertRaises(ValueError):
            scm_private_deploy.validate_private_connect_ip("20.50.10.5")
        with self.assertRaises(ValueError):
            scm_private_deploy.validate_private_connect_ip("127.0.0.1", allow_loopback=False)
        self.assertEqual(scm_private_deploy.validate_private_connect_ip("10.1.2.3"), "10.1.2.3")

        with self.assertRaises(ValueError):
            scm_private_deploy.normalize_scm_endpoint("http://demo-staging.scm.azurewebsites.net")
        with self.assertRaises(ValueError):
            scm_private_deploy.normalize_scm_endpoint("https://user:pass@demo-staging.scm.azurewebsites.net")
        with self.assertRaises(ValueError):
            scm_private_deploy.normalize_scm_endpoint("10.1.2.3")
        with self.assertRaises(ValueError):
            scm_private_deploy.normalize_scm_endpoint("demo-staging.azurewebsites.net")
        self.assertEqual(
            scm_private_deploy.normalize_scm_endpoint("https://Demo-Staging.scm.westus3-01.azurewebsites.net/"),
            ("demo-staging.scm.westus3-01.azurewebsites.net", 443),
        )

    def test_rejects_tampered_zip_before_any_network_io(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            out_dir = Path(tmp_str)
            manifest_path = self._build_package(out_dir)
            zip_files = list(out_dir.glob("*.zip"))
            self.assertEqual(len(zip_files), 1)
            raw = bytearray(zip_files[0].read_bytes())
            raw[-1] ^= 0xFF
            zip_files[0].write_bytes(bytes(raw))

            with self.assertRaises(RuntimeError) as ctx:
                scm_private_deploy.deploy_zip_via_private_scm(
                    manifest_path=manifest_path,
                    scm_host_input="unit-staging.scm.azurewebsites.net",
                    connect_ip_input="10.1.2.3",
                    token_provider=lambda: "unused-token",
                )
            self.assertIn("SHA-256 mismatch", str(ctx.exception))

    def test_fails_closed_when_private_endpoint_unreachable(self) -> None:
        import socket

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_dir = Path(tmp_str)
            manifest_path = self._build_package(tmp_dir)
            cert_path, _ = _generate_self_signed_san_cert(
                tmp_dir, ["unit-staging.scm.azurewebsites.net"]
            )
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
            sock.close()

            with self.assertRaises(RuntimeError) as ctx:
                scm_private_deploy.deploy_zip_via_private_scm(
                    manifest_path=manifest_path,
                    scm_host_input="unit-staging.scm.azurewebsites.net",
                    connect_ip_input="127.0.0.1",
                    port_override=closed_port,
                    cafile=str(cert_path),
                    http_timeout_seconds=2,
                    token_provider=lambda: "entra-test-token",
                )
            self.assertIn("Private Endpoint TCP connection", str(ctx.exception))
            self.assertIn("Aborting without public fallback", str(ctx.exception))

    def test_uploads_exact_zip_over_tls_sni_polls_status_and_rejects_cert_mismatch(self) -> None:
        import http.server
        import json
        import ssl
        import threading

        scm_hostname = "unit-staging.scm.azurewebsites.net"
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_dir = Path(tmp_str)
            manifest_path = self._build_package(tmp_dir)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            built_zip_bytes = (tmp_dir / manifest["packageFileName"]).read_bytes()
            cert_path, key_path = _generate_self_signed_san_cert(tmp_dir, [scm_hostname])

            observed: dict[str, object] = {
                "sni_names": [],
                "hosts": [],
                "auth_headers": [],
                "cookies": [],
                "checksum": "",
                "uploaded_bytes": b"",
                "poll_count": 0,
            }

            class _ScmHandler(http.server.BaseHTTPRequestHandler):
                def _record_common(self) -> None:
                    cast_hosts = observed["hosts"]
                    assert isinstance(cast_hosts, list)
                    cast_hosts.append(self.headers.get("Host", ""))
                    cast_auth = observed["auth_headers"]
                    assert isinstance(cast_auth, list)
                    cast_auth.append(self.headers.get("Authorization", ""))
                    cast_cookies = observed["cookies"]
                    assert isinstance(cast_cookies, list)
                    cast_cookies.append(self.headers.get("Cookie", ""))

                def do_GET(self):  # noqa: N802
                    self._record_common()
                    if self.path == "/api/deployments":
                        if not observed["uploaded_bytes"]:
                            body = json.dumps(
                                [{"id": "prev-dep-1", "status": 4, "complete": True}]
                            ).encode("utf-8")
                            self.send_response(200)
                            self.send_header("Set-Cookie", "ARRAffinity=worker-a; Path=/; HttpOnly; Secure")
                        else:
                            body = json.dumps(
                                [{"id": "new-dep-8801", "status": 4, "complete": True}]
                            ).encode("utf-8")
                            self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if self.path == "/api/deployments/latest":
                        count = int(observed["poll_count"]) + 1
                        observed["poll_count"] = count
                        payload_obj = (
                            {"id": "new-dep-8801", "status": 1, "complete": False}
                            if count == 1
                            else {"id": "new-dep-8801", "status": 4, "complete": True}
                        )
                        body = json.dumps(payload_obj).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    self.send_response(404)
                    self.end_headers()

                def do_POST(self):  # noqa: N802
                    self._record_common()
                    if self.path == "/api/publish?type=zip&async=true&clean=true&restart=true":
                        length = int(self.headers.get("Content-Length", "0"))
                        observed["uploaded_bytes"] = self.rfile.read(length)
                        observed["checksum"] = self.headers.get("x-ms-artifact-checksum", "")
                        self.send_response(202)
                        self.send_header("Location", f"https://{scm_hostname}/api/deployments/latest")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(404)
                    self.end_headers()

                def log_message(self, fmt, *args):  # noqa: ANN001
                    return

            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

            def _on_sni(ssl_sock, server_name, _ssl_ctx):  # noqa: ANN001
                sni_list = observed["sni_names"]
                assert isinstance(sni_list, list)
                sni_list.append(server_name)

            server_ctx.sni_callback = _on_sni
            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ScmHandler)
            httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                state_out = tmp_dir / "state.json"
                result = scm_private_deploy.deploy_zip_via_private_scm(
                    manifest_path=manifest_path,
                    scm_host_input=f"https://{scm_hostname}",
                    connect_ip_input="127.0.0.1",
                    port_override=port,
                    cafile=str(cert_path),
                    poll_interval_seconds=0,
                    state_out=state_out,
                    token_provider=lambda: "entra-jwt-token-value",
                )
                self.assertEqual(result["deploymentId"], "new-dep-8801")
                self.assertEqual(result["releaseVersion"], "8801-bea6075ddc34")
                self.assertEqual(observed["uploaded_bytes"], built_zip_bytes)
                self.assertEqual(observed["checksum"], manifest["sha256"])
                self.assertTrue(all(name == scm_hostname for name in observed["sni_names"]))
                self.assertTrue(
                    all(h == f"{scm_hostname}:{port}" for h in observed["hosts"])
                )
                self.assertTrue(
                    all(a == "Bearer entra-jwt-token-value" for a in observed["auth_headers"])
                )
                self.assertIn("ARRAffinity=worker-a", observed["cookies"][1])
                saved_state = json.loads(state_out.read_text(encoding="utf-8"))
                self.assertEqual(saved_state["deploymentId"], "new-dep-8801")

                # Mismatched hostname against the same Private Endpoint certificate must fail TLS verification.
                with self.assertRaises(RuntimeError) as tls_ctx:
                    scm_private_deploy.deploy_zip_via_private_scm(
                        manifest_path=manifest_path,
                        scm_host_input="wrong-host.scm.azurewebsites.net",
                        connect_ip_input="127.0.0.1",
                        port_override=port,
                        cafile=str(cert_path),
                        token_provider=lambda: "entra-jwt-token-value",
                    )
                self.assertIn("TLS SNI / certificate verification failed", str(tls_ctx.exception))
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_surfaces_redacted_oryx_failure_logs_when_kudu_build_fails(self) -> None:
        import http.server
        import json
        import ssl
        import threading

        scm_hostname = "fail-staging.scm.azurewebsites.net"
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_dir = Path(tmp_str)
            manifest_path = self._build_package(tmp_dir)
            cert_path, key_path = _generate_self_signed_san_cert(tmp_dir, [scm_hostname])

            class _FailScmHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):  # noqa: N802
                    if self.path == "/api/deployments":
                        body = b"[]"
                    elif self.path == "/api/deployments/latest":
                        body = json.dumps({"id": "failed-dep-99", "status": 3, "complete": True}).encode("utf-8")
                    elif self.path == "/api/deployments/failed-dep-99/log":
                        body = json.dumps(
                            [
                                {
                                    "log_time": "2026-12-15T00:00:01Z",
                                    "message": "Running oryx build with Authorization: Bearer super-secret-jwt",
                                    "details_url": f"https://{scm_hostname}/api/deployments/failed-dep-99/log/oryx",
                                }
                            ]
                        ).encode("utf-8")
                    elif self.path == "/api/deployments/failed-dep-99/log/oryx":
                        body = json.dumps(
                            [
                                {
                                    "log_time": "2026-12-15T00:00:02Z",
                                    "message": "OryxError: No matching distribution found for flask==99.0",
                                }
                            ]
                        ).encode("utf-8")
                    else:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self):  # noqa: N802
                    length = int(self.headers.get("Content-Length", "0"))
                    _ = self.rfile.read(length)
                    self.send_response(202)
                    self.send_header("Location", f"https://{scm_hostname}/api/deployments/latest")
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                def log_message(self, fmt, *args):  # noqa: ANN001
                    return

            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FailScmHandler)
            httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with self.assertRaises(RuntimeError) as err_ctx:
                    scm_private_deploy.deploy_zip_via_private_scm(
                        manifest_path=manifest_path,
                        scm_host_input=scm_hostname,
                        connect_ip_input="127.0.0.1",
                        port_override=port,
                        cafile=str(cert_path),
                        poll_interval_seconds=0,
                        token_provider=lambda: "super-secret-jwt",
                    )
                message = str(err_ctx.exception)
                self.assertIn("OryxError: No matching distribution found", message)
                self.assertIn("Bearer REDACTED", message)
                self.assertNotIn("super-secret-jwt", message)
            finally:
                httpd.shutdown()
                httpd.server_close()


class PipelineCompileTimeBindingTests(unittest.TestCase):
    def test_protected_ado_resources_use_compile_time_expressions_only(self) -> None:
        import re

        pipelines_root = SCRIPTS_DIR.parent
        yaml_files = sorted(pipelines_root.rglob("*.yml"))
        self.assertGreaterEqual(len(yaml_files), 3)

        entry_text = (pipelines_root / "snapshotproxy.yml").read_text(encoding="utf-8")
        self.assertIn("template: templates/snapshotproxy-stages.yml", entry_text)
        self.assertIn("default: false", entry_text)
        self.assertNotIn("azureSubscription:", entry_text)
        self.assertNotIn("environment:", entry_text)

        azure_sub_re = re.compile(r"^\s*azureSubscription:\s*(.+?)\s*$")
        env_re = re.compile(r"^\s*environment:\s*(.+?)\s*$")
        pool_name_re = re.compile(r"^\s*pool:\s*\r?\n\s+name:\s*(.+?)\s*$", re.MULTILINE)

        checked_subscriptions = 0
        checked_environments = 0
        checked_pools = 0

        for yml_path in yaml_files:
            content = yml_path.read_text(encoding="utf-8")
            for line_no, line in enumerate(content.splitlines(), start=1):
                sub_match = azure_sub_re.match(line)
                if sub_match:
                    checked_subscriptions += 1
                    raw_val = sub_match.group(1).strip("'\"")
                    self.assertTrue(
                        raw_val.startswith("${{") and "$(" not in raw_val,
                        f"{yml_path.name}:{line_no} must bind azureSubscription at compile time, got: {raw_val}",
                    )

                env_match = env_re.match(line)
                if env_match:
                    checked_environments += 1
                    raw_val = env_match.group(1).strip("'\"")
                    self.assertTrue(
                        raw_val.startswith("${{") and "$(" not in raw_val,
                        f"{yml_path.name}:{line_no} must bind environment at compile time, got: {raw_val}",
                    )

            for pool_match in pool_name_re.finditer(content):
                checked_pools += 1
                raw_pool = pool_match.group(1).strip("'\"")
                self.assertTrue(
                    raw_pool.startswith("${{") and "$(" not in raw_pool,
                    f"{yml_path.name} must bind self-hosted pool.name at compile time, got: {raw_pool}",
                )

        self.assertGreaterEqual(checked_subscriptions, 1)
        self.assertGreaterEqual(checked_environments, 1)
        self.assertGreaterEqual(checked_pools, 1)

    def test_staging_release_is_manual_and_lock_is_declared_on_the_stage(self) -> None:
        import re

        template = SCRIPTS_DIR.parent / "templates" / "snapshotproxy-stages.yml"
        stage = template.read_text(encoding="utf-8").split("- stage: DeployStaging\n", 2)[1]
        stage_properties, _, deployment_job = stage.partition("- deployment: DeployStagingScm")
        self.assertIn("lockBehavior: sequential", stage_properties)
        self.assertNotIn("lockBehavior:", deployment_job)
        self.assertRegex(stage_properties, r"(?m)^( +)lockBehavior: sequential\n[^\0]*^\1jobs:")

        conditions = re.findall(r"(?ms)^\s+condition: >-\n(.*?)^\s+\)", stage_properties)
        self.assertEqual(len(conditions), 2)
        for condition in conditions:
            self.assertIn("eq(variables['Build.Reason'], 'Manual')", condition)
            self.assertIn("eq(variables['Build.SourceBranch'],", condition)
        self.assertIn("eq(variables['Build.SourceBranch'], 'refs/heads/main')", conditions[1])
        self.assertIn("variables['resources.repositories.", conditions[1])


if __name__ == "__main__":
    unittest.main()
