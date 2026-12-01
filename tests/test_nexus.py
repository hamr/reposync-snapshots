"""The Nexus client, against a real HTTP server.

tests/fake_nexus.py serves on loopback, so these exercise sockets rather than a
mocked urllib: auth headers, status codes, pagination and streamed bodies all have
to be right for them to pass.

    pytest
"""

import pytest

from reposync_snapshot.nexus import (
    Credentials,
    Nexus,
    NexusError,
    valid_repo_name,
)

# Plain import, not relative: tests/ is deliberately not a package, and pytest puts
# the test directory on sys.path for exactly this.
from reposync_snapshot.settings import settings

from fake_nexus import PAGE_SIZE, FakeNexus


@pytest.fixture
def nexus():
    """A running fake appliance and a client pointed at it."""
    with FakeNexus() as fake:
        creds = Credentials(url=fake.url, user=fake.state.user, secret=fake.state.secret)
        yield fake, Nexus(creds)


#-- credentials ---------------------------------------------------------------


def test_credentials_from_the_environment(monkeypatch):
    monkeypatch.setenv("NEXUS_URL", "https://n.example/")
    monkeypatch.setenv("NEXUS_USER", "svc")
    monkeypatch.setenv("NEXUS_TOKEN", "tok")
    creds = Credentials.resolve()
    assert (creds.url, creds.user, creds.secret) == ("https://n.example/", "svc", "tok")


def test_user_defaults_to_admin(monkeypatch):
    monkeypatch.setenv("NEXUS_URL", "https://n.example")
    monkeypatch.delenv("NEXUS_USER", raising=False)
    monkeypatch.setenv("NEXUS_TOKEN", "tok")
    assert Credentials.resolve().user == settings.nexus_user == "admin"


def test_an_explicit_user_still_wins(monkeypatch):
    monkeypatch.setenv("NEXUS_URL", "https://n.example")
    monkeypatch.setenv("NEXUS_USER", "someone-else")
    monkeypatch.setenv("NEXUS_TOKEN", "tok")
    assert Credentials.resolve().user == "someone-else"


def test_missing_variables_are_named(monkeypatch):
    for name in ["NEXUS_URL", "NEXUS_USER", "NEXUS_TOKEN"]:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(NexusError) as caught:
        Credentials.resolve()
    message = str(caught.value)
    assert "NEXUS_URL" in message
    assert "NEXUS_TOKEN" in message
    assert "NEXUS_USER" not in message          # it has a default


def test_the_url_may_come_from_the_command_line(monkeypatch):
    monkeypatch.delenv("NEXUS_URL", raising=False)
    monkeypatch.setenv("NEXUS_TOKEN", "tok")
    assert Credentials.resolve("https://flag.example").url == "https://flag.example"


def test_the_command_line_url_wins_over_the_environment(monkeypatch):
    monkeypatch.setenv("NEXUS_URL", "https://env.example")
    monkeypatch.setenv("NEXUS_TOKEN", "tok")
    assert Credentials.resolve("https://flag.example").url == "https://flag.example"


def test_an_empty_flag_falls_back_to_the_environment(monkeypatch):
    # argparse hands through "" for --nexus-url= ; that should not shadow the
    # environment, nor count as having supplied a URL.
    monkeypatch.setenv("NEXUS_URL", "https://env.example")
    monkeypatch.setenv("NEXUS_TOKEN", "tok")
    assert Credentials.resolve("").url == "https://env.example"


def test_no_url_from_either_source_names_both(monkeypatch):
    monkeypatch.delenv("NEXUS_URL", raising=False)
    monkeypatch.setenv("NEXUS_TOKEN", "tok")
    with pytest.raises(NexusError) as caught:
        Credentials.resolve()
    assert "NEXUS_URL" in str(caught.value)
    assert "--nexus-url" in str(caught.value)


def test_a_flag_url_does_not_excuse_a_missing_token(monkeypatch):
    monkeypatch.delenv("NEXUS_TOKEN", raising=False)
    with pytest.raises(NexusError, match="NEXUS_TOKEN"):
        Credentials.resolve("https://flag.example")


def test_a_missing_token_is_refused(monkeypatch):
    monkeypatch.setenv("NEXUS_URL", "https://n.example")
    monkeypatch.delenv("NEXUS_TOKEN", raising=False)
    with pytest.raises(NexusError, match="NEXUS_TOKEN"):
        Credentials.resolve()


@pytest.mark.parametrize("variable", ["NEXUS_URL", "NEXUS_TOKEN"])
def test_empty_counts_as_missing(monkeypatch, variable):
    # `NEXUS_TOKEN= reposync-publish ...` must fail here rather than 401 later.
    monkeypatch.setenv("NEXUS_URL", "https://n.example")
    monkeypatch.setenv("NEXUS_TOKEN", "tok")
    monkeypatch.setenv(variable, "  ")
    with pytest.raises(NexusError, match=variable):
        Credentials.resolve()


#-- repository names ----------------------------------------------------------


@pytest.mark.parametrize("name", [
    "sdr-basesystem-2026-11-20.1",      # the shape we actually generate
    "a", "repo_1", "repo.name-2",
])
def test_valid_repo_names(name):
    assert valid_repo_name(name)


@pytest.mark.parametrize("name", ["", "_leading", ".leading", "has space", "has/slash"])
def test_invalid_repo_names(name):
    assert not valid_repo_name(name)


#-- the client ----------------------------------------------------------------


def test_trailing_slash_in_the_base_url_does_not_double(nexus):
    fake, _ = nexus
    client = Nexus(Credentials(fake.url + "/", fake.state.user, fake.state.secret))
    client.repository_exists("anything")
    assert all("//service" not in path for _, path in fake.state.requests)


def test_bad_credentials_raise_rather_than_return_empty(nexus):
    fake, _ = nexus
    wrong = Nexus(Credentials(fake.url, "svc", "wrong"))
    with pytest.raises(NexusError, match="401"):
        wrong.repository_exists("anything")


def test_repository_exists(nexus):
    fake, client = nexus
    assert not client.repository_exists("absent")
    fake.state.add_repository("present")
    assert client.repository_exists("present")


def test_create_raw_hosted(nexus):
    fake, client = nexus
    client.create_raw_hosted("made")
    assert "made" in fake.state.repositories


def test_the_configured_blob_store_is_the_one_sent(nexus):
    # Comes from settings rather than being passed per run, so this is the only
    # place a typo in the default would show up.
    fake, client = nexus
    client.create_raw_hosted("made")
    assert fake.state.blob_store_of("made") == settings.nexus_blob_store == "nersc-sdr"


def test_creating_twice_raises(nexus):
    fake, client = nexus
    client.create_raw_hosted("made")
    with pytest.raises(NexusError, match="400"):
        client.create_raw_hosted("made")


def test_assets_of_an_empty_repository(nexus):
    fake, client = nexus
    fake.state.add_repository("empty")
    assert list(client.assets("empty")) == []


def test_assets_follow_every_page(nexus):
    # The fake pages at PAGE_SIZE; this spans several, so a client that read only
    # the first page would under-report and re-upload most of the snapshot.
    fake, client = nexus
    fake.state.add_repository("many")
    count = PAGE_SIZE * 3 + 1
    for i in range(count):
        fake.state.assets["many"][f"Packages/p{i:04d}.rpm"] = b"x"
    assert len(list(client.assets("many"))) == count


def test_asset_paths_have_no_leading_slash(nexus):
    # Nexus returns "/Packages/x.rpm"; the manifest is snapshot-relative, so the
    # two must be made comparable or every file looks missing.
    fake, client = nexus
    fake.state.add_repository("r")
    fake.state.assets["r"]["Packages/x.rpm"] = b"x"
    assert list(client.assets("r")) == ["Packages/x.rpm"]


def test_upload_sends_the_bytes(nexus, tmp_path):
    fake, client = nexus
    fake.state.add_repository("r")
    source = tmp_path / "pkg.rpm"
    source.write_bytes(b"rpm contents")
    client.upload("r", "Packages/pkg.rpm", source)
    assert fake.state.assets["r"]["Packages/pkg.rpm"] == b"rpm contents"


def test_upload_sets_content_length(nexus, tmp_path):
    # The fake answers 411 when it is absent.  Without it urllib would read the
    # whole file into memory to work the length out.
    fake, client = nexus
    fake.state.add_repository("r")
    source = tmp_path / "big.rpm"
    source.write_bytes(b"0" * 100_000)
    client.upload("r", "Packages/big.rpm", source)
    assert len(fake.state.assets["r"]["Packages/big.rpm"]) == 100_000


def test_upload_preserves_path_separators_but_quotes_the_rest(nexus, tmp_path):
    fake, client = nexus
    fake.state.add_repository("r")
    source = tmp_path / "odd.rpm"
    source.write_bytes(b"x")
    client.upload("r", "Packages/a b+c/odd.rpm", source)
    assert "Packages/a b+c/odd.rpm" in fake.state.assets["r"]


def test_upload_to_a_missing_repository_raises(nexus, tmp_path):
    _, client = nexus
    source = tmp_path / "pkg.rpm"
    source.write_bytes(b"x")
    with pytest.raises(NexusError, match="404"):
        client.upload("nosuch", "Packages/pkg.rpm", source)


def test_errors_name_the_method_and_path(nexus):
    _, client = nexus
    with pytest.raises(NexusError) as caught:
        list(client.assets("nosuch"))
    assert "GET" in str(caught.value)
    assert "404" in str(caught.value)
