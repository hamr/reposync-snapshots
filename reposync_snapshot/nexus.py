"""A minimal Sonatype Nexus client, stdlib only.

urllib rather than requests: the README promises "python3 3.12 -- stdlib
only, nothing to install", and a publisher is not a good enough reason to give that
up.  Only four operations are needed, none of them exotic.

Raw repositories, not yum.  A raw repo serves back exactly the bytes PUT to it, so a
published snapshot is byte-identical to the local one -- our createrepo_c metadata
included.  A yum hosted repo would regenerate its own, adding a third generation to
the chain and making "is Nexus the same as snapshot 2026-11-20.1?" unanswerable by
comparison.
"""

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from .settings import settings

# Nexus rejects names outside this shape with a 400 that does not say which part
# offended.  Checking first lets us name the offender instead.
REPO_NAME_RE = re.compile(r"^[a-zA-Z0-9\-][a-zA-Z0-9_\-.]*$")

ASSETS_PAGE = "/service/rest/v1/assets"
BLOBSTORES = "/service/rest/v1/blobstores"
RAW_HOSTED = "/service/rest/v1/repositories/raw/hosted"
RAW_GROUP = "/service/rest/v1/repositories/raw/group"
REPOSITORIES = "/service/rest/v1/repositories"


class NexusError(Exception):
    """Anything the appliance or the transport refused."""


@dataclass
class Credentials:
    url: str
    user: str
    secret: str

    @classmethod
    def resolve(cls, url: Optional[str] = None) -> "Credentials":
        """Where to publish and as whom.

        The URL may come from --nexus-url, which wins over NEXUS_URL; everything
        else is environment only.  The token deliberately has no flag: command
        arguments are visible to anyone who can run ps.

        Environment rather than a file under $ROOT: that tree is group-writable by
        design, and the documented ownership remediation would widen a secret left
        in it.

        An empty value counts as unset, so `NEXUS_TOKEN= reposync-publish …` fails
        here rather than reaching the appliance and coming back 401.
        """
        url = (url or os.environ.get("NEXUS_URL", "")).strip()
        user = os.environ.get("NEXUS_USER", "").strip() or settings.nexus_user
        secret = os.environ.get("NEXUS_TOKEN", "").strip()

        problems = []
        if not url:
            problems.append("NEXUS_URL is not set, and --nexus-url was not given")
        if not secret:
            problems.append("NEXUS_TOKEN is not set in the environment")
        if problems:
            raise NexusError("; ".join(problems))
        return cls(url=url, user=user, secret=secret)


def valid_repo_name(name: str) -> bool:
    return bool(REPO_NAME_RE.match(name))


class Nexus:
    """The four operations publishing needs."""

    def __init__(self, creds: Credentials, timeout: int = 120):
        # rstrip so a base URL given with or without a trailing slash behaves the
        # same; every path below starts with one.
        self.base = creds.url.rstrip("/")
        self.timeout = timeout
        token = base64.b64encode(f"{creds.user}:{creds.secret}".encode()).decode()
        self._auth = f"Basic {token}"

    #-- plumbing --------------------------------------------------------------

    def _request(self, method: str, path: str, *, data=None, length: Optional[int] = None,
                 content_type: Optional[str] = None):
        url = self.base + path
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", self._auth)
        req.add_header("Accept", "application/json")
        if content_type:
            req.add_header("Content-Type", content_type)
        if length is not None:
            # Set explicitly so urllib streams the file object instead of reading a
            # whole RPM into memory to discover its size.
            req.add_header("Content-Length", str(length))
        try:
            return urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace").strip()
            raise NexusError(
                f"{method} {path} -> {exc.code} {exc.reason}"
                + (f": {body[:300]}" if body else "")
            )
        except urllib.error.URLError as exc:
            raise NexusError(f"{method} {path} -> {exc.reason}")

    def _get_json(self, path: str):
        with self._request("GET", path) as response:
            return json.loads(response.read().decode())

    #-- operations ------------------------------------------------------------

    def blob_stores(self) -> list[str]:
        """Names of every blob store on the appliance.

        One cheap GET, so a blob store that does not exist is reported by name
        before the snapshot is walked rather than as a 400 from repository
        creation afterwards.
        """
        return [store.get("name", "") for store in self._get_json(BLOBSTORES)]

    def repository_exists(self, name: str) -> bool:
        for repo in self._get_json(REPOSITORIES):
            if repo.get("name") == name:
                return True
        return False

    def create_raw_hosted(self, name: str, blob_store: Optional[str] = None) -> None:
        """Create a raw hosted repo.

        The blob store comes from the configuration rather than per run: it is a
        property of the appliance.  The argument exists so tests can vary it, and
        it is resolved here rather than as a default, because a default would be
        evaluated at import -- before any configuration has been loaded.
        """
        blob_store = blob_store or settings.nexus_blob_store
        body = json.dumps({
            "name": name,
            "online": True,
            "storage": {
                "blobStoreName": blob_store,
                "strictContentTypeValidation": False,
                "writePolicy": "ALLOW_ONCE",
            },
        }).encode()
        self._request("POST", RAW_HOSTED, data=body, length=len(body),
                      content_type="application/json").close()

    def group_members(self, name: str) -> Optional[list[str]]:
        """A group's members, or None if there is no such group.

        Used to report what a group pointed at before it was moved, and to avoid
        a pointless write when it already points where it should.
        """
        for repo in self._get_json(REPOSITORIES):
            if repo.get("name") == name:
                if repo.get("type") != "group":
                    raise NexusError(
                        f"'{name}' exists but is a {repo.get('type')} repository, "
                        f"not a group"
                    )
                return list(repo.get("group", {}).get("memberNames", []))
        return None

    def point_group(self, name: str, member: str, create: bool) -> None:
        """Make the group serve exactly one member.

        Exactly one on purpose.  A group resolves a path against its members in
        order and returns the first hit, so several members would merge into a
        view that is no snapshot in particular.  One member makes the group a
        pointer, and moving it is this single call.
        """
        body = json.dumps({
            "name": name,
            "online": True,
            "storage": {
                "blobStoreName": settings.nexus_blob_store,
                "strictContentTypeValidation": False,
            },
            "group": {"memberNames": [member]},
        }).encode()
        method, path = ("POST", RAW_GROUP) if create else ("PUT", f"{RAW_GROUP}/{name}")
        self._request(method, path, data=body, length=len(body),
                      content_type="application/json").close()

    def asset_ids(self, repository: str) -> dict[str, str]:
        """Map of asset path to asset id, following continuationToken to the end.

        Paths come back with a leading slash; it is stripped so they compare
        directly against snapshot-relative paths.  The ids are only needed by
        --replace, but they arrive in the same response, so there is nothing to
        save by asking for paths alone.
        """
        found: dict[str, str] = {}
        token = None
        while True:
            query = {"repository": repository}
            if token:
                query["continuationToken"] = token
            page = self._get_json(f"{ASSETS_PAGE}?{urllib.parse.urlencode(query)}")
            for item in page.get("items", []):
                path = item.get("path", "")
                found[path[1:] if path.startswith("/") else path] = item.get("id", "")
            token = page.get("continuationToken")
            if not token:
                return found

    def assets(self, repository: str) -> Iterator[str]:
        """Every asset path in a repository."""
        return iter(self.asset_ids(repository))

    def delete_asset(self, asset_id: str) -> None:
        """Remove one asset.

        Only reached via --replace.  The write policy is ALLOW_ONCE, so an asset
        cannot be overwritten in place -- replacing one means deleting it first.
        """
        self._request(
            "DELETE", f"{ASSETS_PAGE}/{urllib.parse.quote(asset_id, safe='')}"
        ).close()

    def upload(self, repository: str, relpath: str, source: Path) -> None:
        """PUT one file, streamed.

        Each path segment is quoted separately so '/' keeps its meaning while
        anything odd inside a filename does not.
        """
        quoted = "/".join(urllib.parse.quote(part, safe="")
                          for part in relpath.split("/"))
        size = source.stat().st_size
        with open(source, "rb") as handle:
            self._request(
                "PUT",
                f"/repository/{urllib.parse.quote(repository, safe='')}/{quoted}",
                data=handle,
                length=size,
                content_type="application/octet-stream",
            ).close()
