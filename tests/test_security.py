"""Security regression tests: repo URL validation and path confinement."""

import os
from pathlib import Path

import pytest

from mcp_git_ingest import main

read_files = getattr(main.git_read_important_files, "fn", main.git_read_important_files)


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "README.md").write_text("readme", encoding="utf-8")
    (root / "pkg" / "mod.py").write_text("x = 1", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[remote]\nurl = https://user:secret@h/r\n")
    return root


def test_reads_relative_paths(repo):
    assert main.resolve_repo_file(repo, "README.md").read_text() == "readme"
    assert main.resolve_repo_file(repo, "pkg/mod.py").read_text() == "x = 1"
    assert main.resolve_repo_file(repo, "./pkg/../README.md").read_text() == "readme"


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "//etc/passwd",
        "../outside",
        "pkg/../../outside",
        "..",
        "",
        "a\x00b",
        ".git/config",
        "pkg/../.git/config",
    ],
)
def test_rejects_escapes_and_git_metadata(repo, path):
    with pytest.raises(ValueError):
        main.resolve_repo_file(repo, path)


def test_rejects_symlink_file_escape(repo, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("token")
    os.symlink(secret, repo / "README.link")
    with pytest.raises(ValueError, match="escapes"):
        main.resolve_repo_file(repo, "README.link")


def test_rejects_symlink_dir_escape(repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("token")
    os.symlink(outside, repo / "docs")
    with pytest.raises(ValueError, match="escapes"):
        main.resolve_repo_file(repo, "docs/secret")


def test_allows_symlink_that_stays_inside(repo):
    os.symlink(repo / "README.md", repo / "alias.md")
    assert main.resolve_repo_file(repo, "alias.md").read_text() == "readme"


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/adhikasp/mcp-git-ingest",
        "https://gitlab.com/a/b.git",
        "ssh://git@github.com/adhikasp/mcp-git-ingest.git",
        "git@github.com:adhikasp/mcp-git-ingest.git",
    ],
)
def test_accepts_network_urls(url):
    main.validate_repo_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "/home/adhikasp/pi-life",
        "./repo",
        "file:///etc",
        "file:///home/adhikasp/pi-life",
        "ext::sh -c id",
        "ftp://example.com/x",
        "-oProxyCommand=id",
        "https://",
        "https://user:pass with space@h/x",
    ],
)
def test_rejects_unsafe_urls(url):
    with pytest.raises(ValueError):
        main.validate_repo_url(url)


def test_host_allowlist(monkeypatch):
    monkeypatch.setattr(main, "ALLOWED_HOSTS", {"github.com"})
    main.validate_repo_url("https://github.com/a/b")
    with pytest.raises(ValueError, match="not in MCP_GIT_INGEST_ALLOWED_HOSTS"):
        main.validate_repo_url("https://gitlab.com/a/b")


def test_tool_confinement_and_limits(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "clone_repo", lambda url: str(repo))
    monkeypatch.setattr(main, "MAX_FILE_BYTES", 10)
    (repo / "big.txt").write_text("x" * 50)
    out = read_files(
        "https://github.com/a/b",
        [
            "README.md",
            "../outside",
            "/etc/hostname",
            ".git/config",
            "big.txt",
            "missing",
        ],
    )
    assert out["README.md"] == "readme"
    assert out["../outside"].startswith("Error:")
    assert out["/etc/hostname"].startswith("Error:")
    assert out[".git/config"].startswith("Error:")
    assert "larger than the 10-byte limit" in out["big.txt"]
    assert out["missing"] == "Error: File not found"


def test_tool_rejects_bad_repo_url_before_cloning(monkeypatch):
    called = []
    monkeypatch.setattr(main, "clone_repo", lambda url: called.append(url) or "/tmp")
    out = read_files("file:///etc", ["passwd"])
    assert "error" in out
    assert called == []


def test_directory_tree_does_not_follow_symlinks(repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leak.txt").write_text("x")
    os.symlink(outside, repo / "link")
    tree = main.get_directory_tree(str(repo))
    assert "link" in tree
    assert "leak.txt" not in tree


directory_structure = getattr(
    main.git_directory_structure, "fn", main.git_directory_structure
)


@pytest.fixture()
def no_clone(monkeypatch):
    """Record any attempt to reach git; the URL checks must stop it first."""
    called = []

    def fake_clone_from(url, to_path, *args, **kwargs):
        called.append(url)
        raise AssertionError(f"git clone reached for {url!r}")

    monkeypatch.setattr(main.git.Repo, "clone_from", fake_clone_from)
    return called


@pytest.mark.parametrize(
    "url",
    [
        "/etc",
        "./repo",
        "file:///etc",
        "file:///home/adhikasp/pi-life",
        "ext::sh -c id",
        "-oProxyCommand=id",
    ],
)
def test_clone_repo_refuses_unsafe_urls(no_clone, url):
    with pytest.raises(ValueError):
        main.clone_repo(url)
    assert no_clone == []


@pytest.mark.parametrize("url", ["/etc", "file:///etc", "ext::sh -c id"])
def test_directory_structure_refuses_unsafe_urls(no_clone, url):
    out = directory_structure(url)
    assert out.startswith("Error:")
    assert no_clone == []


def test_directory_structure_honours_host_allowlist(no_clone, monkeypatch):
    monkeypatch.setattr(main, "ALLOWED_HOSTS", {"github.com"})
    out = directory_structure("https://gitlab.com/a/b")
    assert "not in MCP_GIT_INGEST_ALLOWED_HOSTS" in out
    assert no_clone == []


def test_directory_structure_lists_an_allowed_repo(repo, monkeypatch):
    monkeypatch.setattr(main, "clone_repo", lambda url: str(repo))
    out = directory_structure("https://github.com/a/b")
    assert "README.md" in out
    assert "mod.py" in out
