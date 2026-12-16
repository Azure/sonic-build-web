import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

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


class PackagingTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
