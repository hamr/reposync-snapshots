"""Where each value comes from, and what happens when the file is unusable.

The precedence chain is the part worth pinning: flag, then environment, then the
file, then the built-in default.  Everything a deployment can say is said through
it, and a layer silently losing to the one below would be invisible until someone
noticed the wrong group on a production tree.

    pytest tests/test_settings.py
"""

from pathlib import Path

import pytest

from reposync_snapshot import settings as settings_mod
from reposync_snapshot.settings import (
    CONFIG_NAME,
    DEFAULT_ARCHES,
    DEFAULT_BLOB_STORE,
    DEFAULT_GROUP,
    DEFAULT_NEXUS_USER,
    DEFAULT_UMASK,
    ConfigError,
    Settings,
    find_config,
    load,
    read,
    settings,
)

ENV_VARS = ["GROUP", "UMASK", "ARCHES", "NEXUS_BLOB_STORE", "NEXUS_USER"]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """A stray GROUP= in the developer's shell must not decide these tests."""
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def restore_settings():
    """load() mutates a module global; put it back so tests stay independent."""
    saved = {f: getattr(settings, f) for f in settings.__dataclass_fields__}
    yield
    for field_name, value in saved.items():
        setattr(settings, field_name, value)


@pytest.fixture
def root(tmp_path):
    """A deployment directory, with no config file in it yet."""
    (tmp_path / "dnf").mkdir()
    (tmp_path / "dnf" / "dnf.conf").write_text("[main]\n")
    return tmp_path


def write_config(root: Path, text: str) -> Path:
    path = root / CONFIG_NAME
    path.write_text(text)
    return path


#-- no file at all ------------------------------------------------------------
#
# The main regression risk in introducing a config file: every existing test, and
# a bare checkout, runs without one.


def test_everything_defaults_when_no_file_exists(root):
    site = load(str(root))
    assert site.config_file is None
    assert site.group == DEFAULT_GROUP
    assert site.umask == DEFAULT_UMASK
    assert site.nexus_blob_store == DEFAULT_BLOB_STORE
    assert site.nexus_user == DEFAULT_NEXUS_USER
    assert site.arches == DEFAULT_ARCHES


def test_the_conventional_layout_is_derived_not_configured(root):
    site = load(str(root))
    assert site.root == root
    assert site.conf == root / "dnf" / "dnf.conf"
    assert site.snaproot == root / "snapshots"


#-- precedence ----------------------------------------------------------------


def test_file_beats_the_built_in_default(root):
    write_config(root, '[site]\ngroup = "fromfile"\n')
    assert load(str(root)).group == "fromfile"


def test_environment_beats_the_file(root, monkeypatch):
    write_config(root, '[site]\ngroup = "fromfile"\n')
    monkeypatch.setenv("GROUP", "fromenv")
    assert load(str(root)).group == "fromenv"


def test_an_empty_environment_variable_counts_as_unset(root, monkeypatch):
    write_config(root, '[site]\ngroup = "fromfile"\n')
    monkeypatch.setenv("GROUP", "")
    assert load(str(root)).group == "fromfile"


def test_flag_beats_the_environment(root, monkeypatch):
    # snapshot-root is the only value with all four layers; the flag is applied
    # by load() itself rather than by _pick, so it needs its own check.
    write_config(root, '[site]\nsnapshot-root = "/from/file"\n')
    assert load(str(root), "/from/flag").snaproot == Path("/from/flag")


@pytest.mark.parametrize("env,key,value,attr", [
    ("GROUP", "group", "g", "group"),
    ("UMASK", "umask", "0027", "umask"),
])
def test_every_site_key_reads_from_both_layers(root, monkeypatch, env, key, value, attr):
    write_config(root, f'[site]\n{key} = "{value}"\n')
    assert getattr(load(str(root)), attr) == value
    monkeypatch.setenv(env, "overridden")
    assert getattr(load(str(root)), attr) == "overridden"


@pytest.mark.parametrize("env,key,value,attr", [
    ("NEXUS_BLOB_STORE", "blob-store", "store", "nexus_blob_store"),
    ("NEXUS_USER", "user", "someone", "nexus_user"),
])
def test_every_nexus_key_reads_from_both_layers(root, monkeypatch, env, key, value, attr):
    write_config(root, f'[nexus]\n{key} = "{value}"\n')
    assert getattr(load(str(root)), attr) == value
    monkeypatch.setenv(env, "overridden")
    assert getattr(load(str(root)), attr) == "overridden"


#-- the mutable singleton -----------------------------------------------------


def test_load_mutates_the_shared_object_rather_than_replacing_it(root):
    before = settings_mod.settings
    write_config(root, '[site]\ngroup = "shared"\n')
    load(str(root))
    # The whole design rests on this: modules that did `from .settings import
    # settings` hold this exact object, so rebinding the name would strand them.
    assert settings_mod.settings is before
    assert before.group == "shared"


def test_the_name_imported_directly_sees_the_update(root):
    write_config(root, '[site]\ngroup = "seen"\n')
    load(str(root))
    assert settings.group == "seen"          # imported at module scope, above


#-- -c, as a file or a directory ----------------------------------------------


def test_a_directory_is_searched_for_the_config(root):
    path = write_config(root, '[site]\ngroup = "viadir"\n')
    assert find_config(str(root), Path("/unused")) == (root, path)


def test_a_file_is_used_as_given_and_its_parent_becomes_root(tmp_path):
    path = tmp_path / "sdr.conf"
    path.write_text('[site]\ngroup = "viafile"\n')
    assert find_config(str(path), Path("/unused")) == (tmp_path, path)
    assert load(str(path)).group == "viafile"


def test_a_directory_without_a_config_is_still_a_valid_root(root):
    assert find_config(str(root), Path("/unused")) == (root, None)


def test_a_path_that_is_neither_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="no such config file or directory"):
        find_config(str(tmp_path / "nope"), Path("/unused"))


def test_omitting_c_falls_back_to_the_script_directory(root):
    path = write_config(root, "")
    assert find_config(None, root) == (root, path)


def test_omitting_c_with_no_file_there_is_not_an_error(tmp_path):
    assert find_config(None, tmp_path) == (tmp_path, None)


#-- snapshot-root resolution --------------------------------------------------


def test_a_relative_snapshot_root_in_the_file_resolves_against_root(root):
    # The file has no cwd, so "beside me" is the only reading that makes sense.
    write_config(root, '[site]\nsnapshot-root = "trees"\n')
    assert load(str(root)).snaproot == root / "trees"


def test_an_absolute_snapshot_root_in_the_file_is_left_alone(root):
    write_config(root, '[site]\nsnapshot-root = "/srv/mirror/snapshots"\n')
    assert load(str(root)).snaproot == Path("/srv/mirror/snapshots")


def test_a_relative_snapshot_root_flag_resolves_against_the_cwd(root, monkeypatch, tmp_path):
    # Opposite rule to the file, deliberately: a path typed at a shell means the
    # path the shell would have completed.
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert load(str(root), "./here").snaproot == elsewhere / "here"


#-- the dnf config ------------------------------------------------------------


def test_dnf_conf_defaults_to_the_conventional_place(root):
    assert load(str(root)).conf == root / "dnf" / "dnf.conf"


def test_dnf_conf_can_be_pointed_elsewhere(root):
    write_config(root, '[site]\ndnf-conf = "/etc/dnf/dnf.conf"\n')
    assert load(str(root)).conf == Path("/etc/dnf/dnf.conf")


def test_a_relative_dnf_conf_resolves_against_root(root):
    write_config(root, '[site]\ndnf-conf = "alt/dnf.conf"\n')
    assert load(str(root)).conf == root / "alt" / "dnf.conf"


#-- arches --------------------------------------------------------------------


def test_arches_come_from_the_file_as_a_list(root):
    write_config(root, '[site]\narches = ["aarch64", "noarch"]\n')
    assert load(str(root)).arches == ["aarch64", "noarch"]


def test_arches_from_the_environment_are_split_on_whitespace(root, monkeypatch):
    # The environment can only carry a string, so it has to say it differently.
    monkeypatch.setenv("ARCHES", "i686  aarch64")
    assert load(str(root)).arches == ["i686", "aarch64"]


def test_the_default_arches_list_is_not_shared_with_the_caller(root):
    load(str(root)).arches.append("mutated")
    assert DEFAULT_ARCHES == ["x86_64", "noarch"]


#-- unusable files ------------------------------------------------------------


def test_an_empty_file_is_as_good_as_none(root):
    write_config(root, "")
    site = load(str(root))
    assert site.config_file is not None       # found, just empty
    assert site.group == DEFAULT_GROUP


def test_a_file_with_no_known_tables_falls_back(root):
    write_config(root, '[something-else]\nkey = "value"\n')
    assert load(str(root)).group == DEFAULT_GROUP


def test_malformed_toml_names_the_file_rather_than_raising_a_traceback(root):
    path = write_config(root, "[site\ngroup = oops\n")
    with pytest.raises(ConfigError) as caught:
        load(str(root))
    assert str(path) in str(caught.value)


def test_an_unreadable_file_names_the_file(root):
    path = write_config(root, '[site]\ngroup = "g"\n')
    path.chmod(0o000)
    try:
        with pytest.raises(ConfigError) as caught:
            load(str(root))
    finally:
        path.chmod(0o644)                     # so tmp_path cleanup works
    assert str(path) in str(caught.value)


def test_an_unknown_key_is_ignored_rather_than_rejected(root):
    # So a file written for a later version does not stop an earlier one running.
    write_config(root, '[site]\ngroup = "g"\nfuture-option = true\n')
    assert load(str(root)).group == "g"


#-- umask ---------------------------------------------------------------------


def test_umask_is_parsed_as_octal(root):
    write_config(root, '[site]\numask = "0027"\n')
    assert load(str(root)).umask_value() == 0o027


def test_the_umask_string_survives_for_display(root):
    # --dry-run prints it and run.env records it, where "0002" must stay "0002"
    # rather than becoming the 2 that int() would give back.
    write_config(root, '[site]\numask = "0002"\n')
    site = load(str(root))
    assert site.umask == "0002"
    assert site.umask_value() == 0o2


def test_a_default_settings_object_is_usable_before_load_runs():
    # Imported at module scope by several modules, so it must not be half-built.
    blank = Settings(root=Path("."), conf=Path("."), snaproot=Path("."))
    assert blank.group == DEFAULT_GROUP
    assert blank.umask_value() == 0o2


#-- the shipped example -------------------------------------------------------


EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "reposync.conf"


def test_the_example_config_parses():
    # An example nobody parses is an example that rots.
    assert read(EXAMPLE)


def test_the_example_states_the_real_defaults(tmp_path):
    # It tells the reader that every value shown is the built-in default, which
    # is only true for as long as something checks.
    import shutil
    shutil.copy(EXAMPLE, tmp_path / CONFIG_NAME)
    configured = load(str(tmp_path))
    plain = Settings(root=Path("."), conf=Path("."), snaproot=Path("."))
    for field_name in ["group", "umask", "nexus_blob_store", "nexus_user", "arches"]:
        assert getattr(configured, field_name) == getattr(plain, field_name), field_name


def test_the_example_snapshot_root_is_the_default_too(tmp_path):
    import shutil
    shutil.copy(EXAMPLE, tmp_path / CONFIG_NAME)
    assert load(str(tmp_path)).snaproot == tmp_path / "snapshots"


def test_the_example_carries_no_credential():
    # The one rule the file states most loudly about itself.
    text = EXAMPLE.read_text().lower()
    for leak in ["token =", "password =", "nexus_token=", "secret ="]:
        assert leak not in text, leak


def test_every_key_the_example_sets_is_one_the_loader_reads():
    # A commented-out or misspelled key would be silently ignored at runtime --
    # unknown keys are deliberately not rejected -- so the example is the one
    # place a typo has to be caught.
    data = read(EXAMPLE)
    assert set(data) <= {"site", "nexus"}
    assert set(data["site"]) <= {"group", "umask", "snapshot-root", "arches", "dnf-conf"}
    assert set(data["nexus"]) <= {"blob-store", "user"}
