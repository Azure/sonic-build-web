from flask import Flask, jsonify, redirect, request
import json
from pathlib import Path
import re

app = Flask(__name__)

_METADATA_PATH = Path(__file__).resolve().with_name("release-metadata.json")


def _load_release_metadata() -> dict[str, str]:
    try:
        data = json.loads(_METADATA_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version"):
            return {
                "application": str(data.get("application", "snapshotproxy")),
                "version": str(data["version"]),
                "buildId": str(data.get("buildId", "")),
                "commitSha": str(data.get("commitSha", "")),
            }
    except OSError:
        pass
    except ValueError:
        pass
    return {
        "application": "snapshotproxy",
        "version": "dev",
        "buildId": "",
        "commitSha": "",
    }


_RELEASE_METADATA = _load_release_metadata()


@app.after_request
def attach_release_version_header(response):
    response.headers["X-Release-Version"] = _RELEASE_METADATA["version"]
    return response


@app.route('/__version')
def get_release_version():
    response = jsonify(_RELEASE_METADATA)
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


# Define a simple redirect rule
@app.route('/debian-snapshot/<path:target>')
def redirect_to_target(target):
    # Construct the destination URL
    cleaned = re.sub(r'/ts/[^/]+', '', target)
    destination = f'http://packages.trafficmanager.net/debian-snapshot/{cleaned}'

    return redirect(destination, code=302)

@app.route('/snapshot/<path:target>')
def redirect_to_target_a(target):
    # debian/20250910T001830Z/dists/bookworm/main/binary-amd64/Packages   ->   debian/ts/20250910T001830Z/dists/bookworm/main/binary-amd64/Packages    http://packages.trafficmanager.net/debian-snapshot/debian/ts/20250910T001830Z/dists/bookworm/main/binary-amd64/Packages
    # debian/20250910T001830Z/pool/main/0/0ad/0ad-dbg_0.0.17-1_amd64.deb   ->   debian/pool/main/0/0ad/0ad-dbg_0.0.17-1_amd64.deb                      http://packages.trafficmanager.net/debian-snapshot/debian/pool/main/0/0ad/0ad-dbg_0.0.17-1_amd64.deb
    # Construct the destination URL
    target_list = target.split('/')
    if target_list[2]=="pool":
        cleaned = '/'.join([target_list[0]] + target_list[2:])
    elif target_list[2]=="dists":
        cleaned = '/'.join([target_list[0]] + ["ts"] + target_list[1:])
    else:
        cleaned = 'NA'

    destination = f'http://packages.trafficmanager.net/debian-snapshot/{cleaned}'

    return redirect(destination, code=302)

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=80)