"""Use the Shanghai registry's Docker credentials, never a manifest digest."""
from base64 import b64encode
from datetime import date
from http.client import HTTPSConnection
import json
import os
import re
from urllib.parse import urlencode

HOST = "coscene-cn-shanghai.cr.volces.com"
LIMIT = 100
BATCH = 20
TAG = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9._-]{0,127}")
RC = re.compile(r"(\d{4}-\d{2}-\d{2})-v?(\d+(?:\.\d+)*)-rc[.-]?(\d+)")
MANIFESTS = ", ".join([
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.index.v1+json",
])


def request(method, path, authorization, accept="application/json"):
    # Fixed origin, no redirects. Never log response bodies or auth headers.
    conn = HTTPSConnection(HOST, timeout=15)
    try:
        conn.request(method, path, headers={"Authorization": authorization, "Accept": accept})
        response = conn.getresponse()
        if method == "DELETE" and response.status == 202:
            return
        if method == "GET" and response.status == 200:
            return json.load(response), response.getheader("Link")
        raise RuntimeError(f"{method} {path}: HTTP {response.status}")
    finally:
        conn.close()


def authorize(repo, actions):
    username = os.environ["VOLCENGINE_CR_USERNAME"]
    password = os.environ["VOLCENGINE_CR_PASSWORD"]
    if not username or not password:
        raise ValueError("Missing Volcengine registry credentials")
    basic = b64encode(f"{username}:{password}".encode()).decode()
    params = urlencode({"service": "harbor-registry", "scope": f"repository:{repo}:{actions}"})
    data, _ = request("GET", f"/service/token?{params}", f"Basic {basic}")
    token = data.get("token") or data.get("access_token")
    if not token:
        raise ValueError("Registry returned no bearer token")
    return f"Bearer {token}"


def list_tags(repo, auth):
    tags = set()
    params = {"n": 100}
    while True:
        page, link = request("GET", f"/v2/{repo}/tags/list?{urlencode(params)}", auth)
        names = page["tags"]
        if page["name"] != repo or not isinstance(names, list):
            raise ValueError("Unexpected registry tag listing")
        for name in names:
            if not TAG.fullmatch(name) or name in tags:
                raise ValueError("Invalid or duplicate registry tag")
            tags.add(name)
        if not link:
            return tags
        if not names or 'rel="next"' not in link:
            raise ValueError("Invalid pagination link")
        # Reconstruct the cursor locally instead of forwarding credentials to a Link URL.
        params["last"] = names[-1]


def dated_rcs(tags):
    # Registry v2 exposes no PushTime. Order by release date, then numeric version and RC.
    candidates = []
    for name in tags:
        match = RC.fullmatch(name)
        if not match:
            continue
        day, version, rc = match.groups()
        candidates.append((date.fromisoformat(day), tuple(map(int, version.split("."))), int(rc), name))
    return [item[-1] for item in sorted(candidates)]


def prune(project, incoming):
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", project) or not TAG.fullmatch(incoming):
        raise ValueError("Invalid destination repository or tag")
    repo = f"coscene/{project}"
    auth = authorize(repo, "pull")
    tags = list_tags(repo, auth)
    print(f"{repo}: {len(tags)} tags")
    if len(tags) < LIMIT or incoming in tags:
        return

    names = []
    for name in dated_rcs(tags):
        manifest, _ = request("GET", f"/v2/{repo}/manifests/{name}", auth, MANIFESTS)
        # Skip charts and unknown artifacts, even if their names look like dated RCs.
        if manifest.get("config", {}).get("mediaType") in {
            "application/vnd.docker.container.image.v1+json",
            "application/vnd.oci.image.config.v1+json",
        }:
            names.append(name)
        if len(names) == BATCH:
            break
    if not names:
        print("::warning::No dated RC image tags eligible for cleanup.")
        return

    delete_auth = authorize(repo, "pull,delete")
    print(f"Removing {len(names)} dated RC tags: {', '.join(names)}")
    for name in names:
        # OCI tag deletion is optional. Never retry with a digest on unsupported registries.
        request("DELETE", f"/v2/{repo}/manifests/{name}", delete_auth)
    remaining = list_tags(repo, auth)
    if remaining.intersection(names) or (tags - remaining) != set(names):
        raise RuntimeError("Unexpected tag set after RC cleanup")
    print(f"Verified removal; {len(remaining)} tags remain")


if __name__ == "__main__":
    prune(os.environ["PROJECT"], os.environ["TAG"])
