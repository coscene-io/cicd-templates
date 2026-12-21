"""Exercise the registry workflow with an in-memory HTTP transport."""
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1] / ".github"
ACTION = ROOT / "actions/prune-volcengine-rc"
spec = spec_from_file_location("prune", ACTION / "prune.py")
cleanup = module_from_spec(spec)
spec.loader.exec_module(cleanup)

REPO = "coscene/honeybee"
BASE = f"/v2/{REPO}"
INCOMING = "2026-12-21-v26.50.4"


def rc(i):
    return f"2026-12-01-v26.49.1-rc{i}"


def response(data, status=200, link=None):
    result = BytesIO(json.dumps(data).encode())
    result.status = status
    result.getheader = lambda key: link if key == "Link" else None
    return result


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.tags = {f"2026-11-01-v26.48.{i}" for i in range(75)}
        self.tags.update(rc(i) for i in range(1, 26))
        self.deleted = []
        self.scopes = []
        self.status = 202
        self.chart = None
        self.keep = False
        self.enterContext(patch.dict(os.environ, VOLCENGINE_CR_USERNAME="user",
                                     VOLCENGINE_CR_PASSWORD="test"))
        self.http = self.enterContext(patch.object(cleanup, "HTTPSConnection"))
        self.conn = self.http.return_value
        self.conn.getresponse.side_effect = self.handle

    def handle(self):
        args, kwargs = self.conn.request.call_args
        method, url = args
        path = urlsplit(url).path
        params = parse_qs(urlsplit(url).query)
        auth = kwargs["headers"]["Authorization"]
        if path == "/service/token":
            self.assertEqual(method, "GET")
            self.assertTrue(auth.startswith("Basic "))
            scope = params["scope"][0]
            self.scopes.append(scope)
            return response({"token": scope})
        if method == "DELETE":
            self.assertEqual(auth, f"Bearer repository:{REPO}:pull,delete")
            name = path.removeprefix(BASE + "/manifests/")
            self.assertIn(name, self.tags)
            self.deleted.append(name)
            if self.status == 202 and not self.keep:
                self.tags.remove(name)
            return response({}, self.status)
        self.assertEqual(auth, f"Bearer repository:{REPO}:pull")
        if path == BASE + "/tags/list":
            last = params.get("last", [""])[0]
            names = sorted(t for t in self.tags if t > last)
            link = '<https://other.invalid>; rel="next"' if len(names) > 50 else None
            return response({"name": REPO, "tags": names[:50]}, link=link)
        self.assertTrue(path.startswith(BASE + "/manifests/"))
        media = "application/vnd.oci.image.config.v1+json"
        if path.split("/")[-1] == self.chart:
            media = "application/vnd.cncf.helm.config.v1+json"
        return response({"config": {"mediaType": media, "digest": "sha256:shared"}})

    def test_full_repository_removes_twenty_and_never_deletes_digest(self):
        cleanup.prune("honeybee", INCOMING)
        self.assertEqual(self.deleted, [rc(i) for i in range(1, 21)])
        self.assertEqual(len(self.tags), 80)
        self.assertTrue(all(call.args[0] == cleanup.HOST for call in self.http.call_args_list))

    def test_overwrite_and_below_limit_never_request_delete_scope(self):
        cleanup.prune("honeybee", rc(1))
        self.tags.remove(rc(1))
        cleanup.prune("honeybee", INCOMING)
        self.assertEqual(self.scopes, [f"repository:{REPO}:pull"] * 2)
        self.assertFalse(self.deleted)

    def test_short_batch_protects_charts_releases_and_undated_tags(self):
        self.chart = rc(3)
        self.tags = {f"v26.48.{i}" for i in range(100)} | {rc(1), rc(2), rc(3), "v1-rc1"}
        cleanup.prune("honeybee", INCOMING)
        self.assertEqual(self.deleted, [rc(1), rc(2)])

    def test_sort_date_before_version_then_numeric_rc(self):
        first = "2026-01-01-v26.50.1-rc1"
        second = "2026-12-01-v26.9.1-rc1"
        self.assertEqual(cleanup.dated_rcs([rc(10), rc(2), second, first, "latest"]),
                         [first, second, rc(2), rc(10)])

    def test_denial_or_unsupported_deletion_stops_immediately(self):
        for self.status in (400, 401, 403, 405):
            self.deleted.clear()
            with self.assertRaisesRegex(RuntimeError, f"HTTP {self.status}"):
                cleanup.prune("honeybee", INCOMING)
            self.assertEqual(self.deleted, [rc(1)])

    def test_readback_detects_incomplete_deletion(self):
        self.keep = True
        with self.assertRaisesRegex(RuntimeError, "Unexpected tag set"):
            cleanup.prune("honeybee", INCOMING)

    def test_rejects_unreliable_listing(self):
        self.conn.getresponse.side_effect = None
        for repo, tags in (("other", [rc(1)]), (REPO, [rc(1)] * 2), (REPO, ["../tag"])):
            self.conn.getresponse.return_value = response({"name": repo, "tags": tags})
            with self.assertRaises(ValueError):
                cleanup.list_tags(REPO, f"Bearer repository:{REPO}:pull")

    def test_invalid_destination_or_missing_credentials(self):
        with self.assertRaises(ValueError):
            cleanup.prune("../other", INCOMING)
        with patch.dict(os.environ, VOLCENGINE_CR_PASSWORD=""):
            with self.assertRaises(ValueError):
                cleanup.prune("honeybee", INCOMING)
        self.http.assert_not_called()

    def test_workflow_reuses_copy_credentials(self):
        workflow = yaml.safe_load((ROOT / "workflows/cp-image-to-volcengine.yml").read_text())
        job = workflow["jobs"]["cp-image-use-gh"]
        self.assertEqual(job["concurrency"]["queue"], "max")
        self.assertIn("inputs.project", job["concurrency"]["group"])
        prune, copy = [step for step in job["steps"] if "uses" in step]
        self.assertTrue(prune["uses"].endswith("/prune-volcengine-rc@main"))
        self.assertIn("skopeo-copy-action", copy["uses"])
        inputs = prune["with"]
        self.assertEqual(inputs["username"] + ":" + inputs["password"], copy["with"]["dst-creds"])
        action = yaml.safe_load((ACTION / "action.yml").read_text())
        self.assertEqual(set(inputs), set(action["inputs"]))
        env = action["runs"]["steps"][-1]["env"]
        for key in ("username", "password"):
            self.assertEqual(env[f"VOLCENGINE_CR_{key.upper()}"], "${{ inputs." + key + " }}")
