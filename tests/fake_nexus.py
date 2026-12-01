"""A small in-memory Nexus, served over real HTTP on loopback.

Mocking urllib would test the mock.  This runs an actual http.server, so the client
is exercised through real sockets: auth headers, status codes, continuationToken
pagination, streamed PUT bodies and Content-Length all have to be right.

Implements only what reposync-publish touches:

    GET  /service/rest/v1/blobstores                list blob stores
    GET  /service/rest/v1/repositories              list repositories
    POST /service/rest/v1/repositories/raw/hosted   create one
    POST /service/rest/v1/repositories/raw/group    create a group
    PUT  /service/rest/v1/repositories/raw/group/<n> repoint one
    GET  /service/rest/v1/assets?repository=&...    list assets, paginated
    PUT  /repository/<repo>/<path>                  upload one file
    DELETE /service/rest/v1/assets/<id>             remove one asset

Write policy is modelled too: repositories are created ALLOW_ONCE, so a PUT over an
existing asset is refused.  Without that the --replace tests would pass whether or
not the client deleted first, which is the only interesting thing about them.
"""

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

from reposync_snapshot.settings import settings

PAGE_SIZE = 10


class FakeNexusState:
    """What the appliance would hold, plus knobs for making it misbehave."""

    def __init__(self):
        # Seeded with the store the package is configured to use, so tests of
        # everything else are not all about blob stores.
        self.blob_stores: set[str] = {"default", settings.nexus_blob_store}
        self.repositories: dict[str, dict] = {}
        self.assets: dict[str, dict[str, bytes]] = {}
        self.requests: list[tuple[str, str]] = []
        self.user = "svc"
        self.secret = "s3cret"
        # Fail the Nth upload (1-based) with this status, to test resume.
        self.fail_upload_number: int = 0
        self.fail_upload_status: int = 500
        self._uploads = 0

    def add_group(self, name: str, members: list) -> None:
        self.repositories[name] = {
            "name": name, "format": "raw", "type": "group",
            "group": {"memberNames": list(members)},
        }

    def members_of(self, name: str) -> list:
        return self.repositories[name]["group"]["memberNames"]

    def add_repository(self, name: str, blob_store: str = "default") -> None:
        self.repositories[name] = {
            "name": name, "format": "raw", "type": "hosted",
            "storage": {"blobStoreName": blob_store},
        }
        self.assets.setdefault(name, {})

    def blob_store_of(self, name: str) -> str:
        return self.repositories[name]["storage"]["blobStoreName"]

    def paths(self, name: str) -> list[str]:
        return sorted(self.assets.get(name, {}))

    def asset_id(self, repository: str, path: str) -> str:
        """Opaque, as Nexus's are -- so nothing can quietly assume id == path."""
        import base64
        return base64.urlsafe_b64encode(f"{repository}:{path}".encode()).decode()

    def find_asset(self, asset_id: str):
        for repository, held in self.assets.items():
            for path in held:
                if self.asset_id(repository, path) == asset_id:
                    return repository, path
        return None


class _Handler(BaseHTTPRequestHandler):
    state: FakeNexusState

    def log_message(self, *args):          # keep the test output clean
        pass

    #-- helpers ---------------------------------------------------------------

    def _authorised(self) -> bool:
        import base64
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode()
        except Exception:
            return False
        return decoded == f"{self.state.user}:{self.state.secret}"

    def _send(self, code: int, payload=None) -> None:
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    #-- routes ----------------------------------------------------------------

    def do_GET(self):
        self.state.requests.append(("GET", self.path))
        if not self._authorised():
            return self._send(401, {"message": "unauthorised"})

        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/service/rest/v1/blobstores":
            return self._send(200, [{"name": n, "type": "File"}
                                    for n in sorted(self.state.blob_stores)])

        if parsed.path == "/service/rest/v1/repositories":
            return self._send(200, list(self.state.repositories.values()))

        if parsed.path == "/service/rest/v1/assets":
            name = query.get("repository", [""])[0]
            if name not in self.state.repositories:
                return self._send(404, {"message": "no such repository"})
            paths = self.state.paths(name)
            start = int(query.get("continuationToken", ["0"])[0])
            page = paths[start:start + PAGE_SIZE]
            nxt = start + PAGE_SIZE
            return self._send(200, {
                "items": [{"path": "/" + p, "id": self.state.asset_id(name, p)}
                          for p in page],
                # Pagination is deliberately exercised: PAGE_SIZE is small so any
                # realistic manifest spans several pages.
                "continuationToken": str(nxt) if nxt < len(paths) else None,
            })

        return self._send(404, {"message": "not found"})

    def do_POST(self):
        self.state.requests.append(("POST", self.path))
        if not self._authorised():
            return self._send(401, {"message": "unauthorised"})
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")

        if self.path == "/service/rest/v1/repositories/raw/hosted":
            name = body.get("name", "")
            if name in self.state.repositories:
                return self._send(400, {"message": "repository already exists"})
            store = body.get("storage", {}).get("blobStoreName", "")
            if store not in self.state.blob_stores:
                return self._send(400, [{"id": "*", "message":
                    f"Blob Store '{store}' is not a valid blob store"}])
            self.state.add_repository(
                name, body.get("storage", {}).get("blobStoreName", ""))
            return self._send(201)

        if self.path == "/service/rest/v1/repositories/raw/group":
            name = body.get("name", "")
            if name in self.state.repositories:
                return self._send(400, {"message": "repository already exists"})
            self.state.add_group(name, body.get("group", {}).get("memberNames", []))
            return self._send(201)

        return self._send(404, {"message": "not found"})

    def do_PUT(self):
        self.state.requests.append(("PUT", self.path))
        if not self._authorised():
            return self._send(401, {"message": "unauthorised"})

        group_prefix = "/service/rest/v1/repositories/raw/group/"
        if self.path.startswith(group_prefix):
            name = urllib.parse.unquote(self.path[len(group_prefix):])
            if name not in self.state.repositories:
                return self._send(404, {"message": "no such repository"})
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            members = body.get("group", {}).get("memberNames", [])
            for member in members:
                if member not in self.state.repositories:
                    return self._send(400, {"message":
                        f"Member repository does not exist: {member}"})
            self.state.repositories[name]["group"]["memberNames"] = list(members)
            return self._send(204)

        if not self.path.startswith("/repository/"):
            return self._send(404, {"message": "not found"})
        rest = self.path[len("/repository/"):]
        name, _, relpath = rest.partition("/")
        name = urllib.parse.unquote(name)
        relpath = urllib.parse.unquote(relpath)

        if name not in self.state.repositories:
            return self._send(404, {"message": "no such repository"})

        self.state._uploads += 1
        if self.state._uploads == self.state.fail_upload_number:
            # Read the body first so the client is not left writing into a closed
            # socket, then refuse -- what a mid-upload failure looks like.
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            return self._send(self.state.fail_upload_status, {"message": "boom"})

        if relpath in self.state.assets[name]:
            # writePolicy ALLOW_ONCE: create yes, update no.
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            return self._send(400, {"message":
                "Repository does not allow updating assets: " + name})

        length = self.headers.get("Content-Length")
        if length is None:
            # The client must always send one; without it urllib would buffer a
            # whole RPM in memory, which is the bug this guards.
            return self._send(411, {"message": "Content-Length required"})
        self.state.assets[name][relpath] = self.rfile.read(int(length))
        return self._send(201)


def _add_delete(cls):
    def do_DELETE(self):
        self.state.requests.append(("DELETE", self.path))
        if not self._authorised():
            return self._send(401, {"message": "unauthorised"})
        prefix = "/service/rest/v1/assets/"
        if not self.path.startswith(prefix):
            return self._send(404, {"message": "not found"})
        found = self.state.find_asset(urllib.parse.unquote(self.path[len(prefix):]))
        if found is None:
            return self._send(404, {"message": "no such asset"})
        repository, path = found
        del self.state.assets[repository][path]
        return self._send(204)
    cls.do_DELETE = do_DELETE
    return cls


_add_delete(_Handler)


class FakeNexus:
    def __init__(self):
        self.state = FakeNexusState()
        handler = type("_Bound", (_Handler,), {"state": self.state})
        self._server = HTTPServer(("127.0.0.1", 0), handler)
        # serve_forever polls at 0.5s by default, and shutdown() waits for the loop
        # to notice -- half a second of teardown per test, which dominated the run.
        self._thread = threading.Thread(
            target=lambda: self._server.serve_forever(poll_interval=0.01), daemon=True
        )

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> "FakeNexus":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
