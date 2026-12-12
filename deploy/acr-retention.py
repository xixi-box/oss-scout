#!/usr/bin/env python3
"""Delete previous SHA-tagged manifests after a successful deployment.

Protect the deployed version, latest aliases, and all unmanaged tags.

Env:
  ALIYUN_ACR_REGISTRY / ALIYUN_ACR_IMAGE_NAME / ALIYUN_ACR_USERNAME /
  ALIYUN_ACR_PASSWORD / IMAGE_TAG / DEPLOY_IMAGES or ACR_TAG_PREFIXES (JSON)
"""
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

ACCEPT = ("application/vnd.docker.distribution.manifest.v2+json, "
          "application/vnd.docker.distribution.manifest.list.v2+json, "
          "application/vnd.oci.image.manifest.v1+json, "
          "application/vnd.oci.image.index.v1+json")


def classify(tags, prefixes):
    """Split tags into (groups_by_prefix, keep_fixed). Pure, testable."""
    sha = re.compile(r"^[0-9a-f]{40}$")
    ordered = sorted(set(prefixes), key=len, reverse=True)

    def owner(t):
        for p in ordered:
            if p == "":
                if sha.match(t):
                    return ""
            elif t.startswith(p) and sha.match(t[len(p):]):
                return p
        return None

    groups = {p: [] for p in prefixes}
    keep_fixed = []
    for t in tags:
        p = owner(t)
        if p is None:
            keep_fixed.append(t)
        else:
            groups[p].append(t)
    return groups, keep_fixed


def main():
    reg = os.environ["ALIYUN_ACR_REGISTRY"]
    repo = os.environ["ALIYUN_ACR_IMAGE_NAME"]
    user = os.environ["ALIYUN_ACR_USERNAME"]
    pw = os.environ["ALIYUN_ACR_PASSWORD"]
    cur = os.environ["IMAGE_TAG"]
    if not re.fullmatch(r"[0-9a-f]{40}", cur):
        raise ValueError("IMAGE_TAG must be a full Git SHA")
    specs = json.loads(os.environ.get("DEPLOY_IMAGES")
                       or '[{"name":"app"}]')
    prefixes = json.loads(os.environ["ACR_TAG_PREFIXES"]) if "ACR_TAG_PREFIXES" in os.environ else [
        spec.get("tag_prefix") or spec["name"] for spec in specs
    ]

    try:
        urllib.request.urlopen(f"https://{reg}/v2/", timeout=20)
        raise RuntimeError("retention: registry returned 200 without auth challenge")
    except urllib.error.HTTPError as e:
        www = e.headers.get("WWW-Authenticate", "")
    realm = re.search(r'realm="([^"]+)"', www).group(1)
    service = re.search(r'service="([^"]+)"', www).group(1)

    basic = base64.b64encode(f"{user}:{pw}".encode()).decode()

    def get_token(action):
        q = (f"service={urllib.parse.quote(service)}"
             f"&scope=repository:{repo}:{action}")
        r = urllib.request.Request(f"{realm}?{q}",
                                   headers={"Authorization": f"Basic {basic}"})
        return json.load(urllib.request.urlopen(r, timeout=20))["token"]

    tok = get_token("pull")
    dtok = get_token("delete,*")

    def call(path, method="GET"):
        headers = {"Authorization": f"Bearer {tok}", "Accept": ACCEPT}
        if method == "DELETE":
            headers["Authorization"] = f"Bearer {dtok}"
        req = urllib.request.Request(f"https://{reg}/v2/{repo}/{path}",
                                     headers=headers, method=method)
        return urllib.request.urlopen(req, timeout=30)

    tags = set()
    path = "tags/list?n=100"
    visited = set()
    while path:
        if path in visited:
            raise RuntimeError("retention: repeated tag list page")
        visited.add(path)
        with call(path) as response:
            tags.update(json.load(response).get("tags") or [])
            link = response.headers.get("Link")
        path = ""
        if link:
            match = re.search(r'<([^>]+)>\s*;\s*rel="next"', link)
            if not match:
                raise RuntimeError("retention: invalid tag pagination link")
            query = urllib.parse.urlsplit(match.group(1)).query
            if "last" not in urllib.parse.parse_qs(query):
                raise RuntimeError("retention: missing pagination cursor")
            path = f"tags/list?{query}"

    groups, fixed = classify(sorted(tags), prefixes)
    digests = {}
    for tag in sorted(tags):
        with call(f"manifests/{tag}") as response:
            digest = response.headers.get("Docker-Content-Digest", "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise RuntimeError(f"retention: missing or invalid manifest digest for {tag}")
        digests[tag] = digest

    protected = {digests[tag] for tag in fixed}
    for prefix in groups:
        current = f"{prefix}{cur}"
        latest = f"{prefix}latest"
        if current not in digests or digests.get(latest) != digests[current]:
            raise RuntimeError(f"retention: deployed tag {current} does not match {latest}")
        protected.add(digests[current])

    stale = {}
    for prefix, versions in groups.items():
        for tag in versions:
            digest = digests[tag]
            if digest not in protected:
                stale.setdefault(digest, []).append(tag)
            elif tag != f"{prefix}{cur}":
                print(f"retention: keeping {tag} because its digest is still referenced")

    for digest, versions in stale.items():
        with call(f"manifests/{digest}", method="DELETE"):
            print(f"retention: deleted {', '.join(versions)}")
    print(f"retention: deleted {len(stale)} old manifests; kept the deployed versions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
