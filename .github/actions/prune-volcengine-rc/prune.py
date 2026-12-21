"""Prune only RC image tags in the copy workflow's destination repository."""
from datetime import datetime
import os
import re

import volcenginesdkcore as core
from volcenginesdkcore.rest import ApiException
import volcenginesdkcr as cr

LIMIT = 100
BATCH = 20


def list_tags(client, target):
    tags = {}
    page = 1
    total = None
    while True:
        result = client.list_tags(cr.ListTagsRequest(**target, page_number=page, page_size=100))
        if any(getattr(result, key) != value for key, value in target.items()):
            raise ValueError("Unexpected CR repository")
        if total is not None and total != result.total_count:
            raise ValueError("CR tag count changed during pagination")
        total = result.total_count
        for item in result.items or []:
            if not item.name or item.name in tags:
                raise ValueError("Missing or duplicate CR tag")
            tags[item.name] = item
        if len(tags) == total:
            return tags
        if not result.items or len(tags) > total:
            raise ValueError("Inconsistent CR tag count")
        page += 1


def prune(client, project, incoming):
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", project) or not re.fullmatch(
        r"[a-zA-Z0-9_][a-zA-Z0-9._-]{0,127}", incoming
    ):
        raise ValueError("Invalid destination repository or tag")
    target = dict(registry="coscene", namespace="coscene", repository=project)
    tags = list_tags(client, target)
    print(f"coscene/{project}: {len(tags)} tags")
    if len(tags) < LIMIT or incoming in tags:
        return

    candidates = []
    for item in tags.values():
        if item.type == "Image" and "-rc" in item.name:
            pushed = datetime.fromisoformat(item.push_time)
            if pushed.tzinfo is None:
                raise ValueError("Missing timezone in CR PushTime")
            candidates.append((pushed, item.name))
    names = [name for _, name in sorted(candidates)[:BATCH]]
    if not names:
        print("::warning::No RC tags eligible for cleanup; retaining all other tags.")
        return
    print(f"Deleting {len(names)} oldest RC tags: {', '.join(names)}")
    result = client.delete_tags(cr.DeleteTagsRequest(**target, names=names))
    remaining = list_tags(client, target)
    if result.failures or set(names).intersection(remaining):
        raise RuntimeError(f"RC cleanup incomplete: {result.failures}")
    print(f"Verified removal; {len(remaining)} tags remain")


if __name__ == "__main__":
    config = core.Configuration()
    config.ak = os.environ["VOLCENGINE_CR_ACCESS_KEY"]
    config.sk = os.environ["VOLCENGINE_CR_SECRET_KEY"]
    config.region = "cn-shanghai"
    config.auto_retry = False
    try:
        prune(cr.CRApi(core.ApiClient(config)), os.environ["PROJECT"], os.environ["TAG"])
    except ApiException as error:
        raise SystemExit(f"CR API error: {error.code}: {error.message}") from None
