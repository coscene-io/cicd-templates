"""Use the real CR request/response models without contacting the registry."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import unittest
from unittest.mock import Mock

import volcenginesdkcr as cr
import yaml

ROOT = Path(__file__).resolve().parents[1] / ".github"
ACTION = ROOT / "actions/prune-volcengine-rc"
spec = spec_from_file_location("prune", ACTION / "prune.py")
cleanup = module_from_spec(spec)
spec.loader.exec_module(cleanup)

TARGET = dict(registry="coscene", namespace="coscene", repository="honeybee")


def releases(count):
    return [cr.ItemForListTagsOutput(name=f"v26.49.{i}", type="Image",
                                     push_time="2025-01-01T00:00:00Z") for i in range(count)]


def rcs(count):
    return [cr.ItemForListTagsOutput(name=f"v26.50.4-rc{i}", type="Image",
                                     push_time=f"2026-12-01T00:00:{i:02}Z")
            for i in range(count, 0, -1)]


def page(items, total=None):
    return cr.ListTagsResponse(**TARGET, items=items,
                               total_count=len(items) if total is None else total)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock(spec=cr.CRApi)
        self.client.delete_tags.return_value = cr.DeleteTagsResponse(failures=[])

    def run_cleanup(self, *pages, tag="v26.50.4"):
        self.client.list_tags.side_effect = pages
        cleanup.prune(self.client, "honeybee", tag)

    def test_no_deletion_below_limit_on_overwrite_or_without_rc(self):
        self.run_cleanup(page(releases(74) + rcs(25)))
        self.run_cleanup(page(releases(75) + rcs(25)), tag="v26.50.4-rc1")
        self.run_cleanup(page(releases(100)))
        self.client.delete_tags.assert_not_called()

    def test_full_repository_deletes_twenty_by_push_time_and_reads_back(self):
        kept = releases(75)
        tags = rcs(25)
        self.run_cleanup(page(kept + tags), page(kept + tags[:5]))
        self.client.delete_tags.assert_called_once()
        request = self.client.delete_tags.call_args.args[0]
        self.assertEqual(request.to_dict(), dict(**TARGET, names=[
            f"v26.50.4-rc{i}" for i in range(1, 21)
        ]))
        self.assertEqual(self.client.list_tags.call_count, 2)

    def test_pagination_and_short_batch_never_fall_back_to_releases_or_charts(self):
        chart = cr.ItemForListTagsOutput(name="chart-rc1", type="Chart")
        kept = releases(98) + [chart]
        tags = rcs(2)
        self.run_cleanup(page(kept + tags[:1], 101), page(tags[1:], 101), page(kept))
        self.assertEqual([call.args[0].page_number for call in self.client.list_tags.call_args_list],
                         [1, 2, 1])
        self.assertEqual(self.client.delete_tags.call_args.args[0].names,
                         ["v26.50.4-rc1", "v26.50.4-rc2"])

    def test_abort_on_unreliable_listing(self):
        items = releases(99) + rcs(1)
        wrong = page(items)
        wrong.repository = "other"
        with self.assertRaises(ValueError):
            self.run_cleanup(wrong)
        with self.assertRaises(ValueError):
            self.run_cleanup(page(items, 101), page(items[:1], 101))
        with self.assertRaises(ValueError):
            self.run_cleanup(page(items, 101), page([], 101))
        items[-1].push_time = "unknown"
        with self.assertRaises(ValueError):
            self.run_cleanup(page(items))
        self.client.delete_tags.assert_not_called()

    def test_incomplete_delete_is_reported_without_deleting_another_batch(self):
        full = page(releases(99) + rcs(1))
        with self.assertRaises(RuntimeError):
            self.run_cleanup(full, full)
        self.client.delete_tags.assert_called_once()

    def test_api_failure_is_not_treated_as_success(self):
        failure = cr.FailureForDeleteTagsOutput(name="v26.50.4-rc1", reason="denied")
        self.client.delete_tags.return_value = cr.DeleteTagsResponse(failures=[failure])
        with self.assertRaises(RuntimeError):
            self.run_cleanup(page(releases(99) + rcs(1)), page(releases(99)))

    def test_missing_credentials_skip_install_and_prune(self):
        action = yaml.safe_load((ACTION / "action.yml").read_text())
        warning, *steps = action["runs"]["steps"]
        self.assertIn("::warning::", warning["run"])
        self.assertEqual(warning["if"], "inputs.access-key == '' || inputs.secret-key == ''")
        for step in steps:
            self.assertEqual(step["if"], "inputs.access-key != '' && inputs.secret-key != ''")

    def test_workflow_prunes_before_copy_and_queues_per_project(self):
        workflow = yaml.safe_load((ROOT / "workflows/cp-image-to-volcengine.yml").read_text())
        job = workflow["jobs"]["cp-image-use-gh"]
        self.assertEqual(job["concurrency"]["queue"], "max")
        self.assertIn("inputs.project", job["concurrency"]["group"])
        steps = [step for step in job["steps"] if "uses" in step]
        self.assertTrue(steps[0]["uses"].endswith("/prune-volcengine-rc@main"))
        self.assertEqual(steps[0]["with"]["project"], "${{ inputs.project }}")
        self.assertEqual(steps[0]["with"]["tag"], "${{ inputs.tag }}")
        self.assertIn("skopeo-copy-action", steps[1]["uses"])
