"""GitHub repository analysis tools."""

from fastmcp import FastMCP
import os
import re
from typing import List
import tempfile
import shutil
from pathlib import Path
import hashlib
import git
from urllib.parse import urlsplit

mcp = FastMCP("GitHub Tools")

# Hard cap on a single file returned by git_read_important_files (bytes).
MAX_FILE_BYTES = int(os.environ.get("MCP_GIT_INGEST_MAX_FILE_BYTES", str(512 * 1024)))

# Only real network transports. file:// (read local directories), ext:: (run a
# command), local paths and option-looking strings are refused.
ALLOWED_SCHEMES = {"https", "ssh", "git"}
# Optional comma-separated host allowlist, e.g. "github.com,gitlab.com".
ALLOWED_HOSTS = {
    host.strip().lower()
    for host in os.environ.get("MCP_GIT_INGEST_ALLOWED_HOSTS", "").split(",")
    if host.strip()
}
_SCP_LIKE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:[^\s]+$")


def validate_repo_url(repo_url: str) -> None:
    """Refuse local paths and non-network git transports (CWE-22/SSRF hardening)."""
    if not isinstance(repo_url, str) or not repo_url.strip():
        raise ValueError("repo_url must be a non-empty string")
    if "\x00" in repo_url or any(ch.isspace() for ch in repo_url.strip()):
        raise ValueError("repo_url contains invalid characters")
    url = repo_url.strip()
    if url.startswith("-"):
        raise ValueError("repo_url must not start with '-'")

    if _SCP_LIKE.match(url):
        host = url.split("@", 1)[1].split(":", 1)[0]
    else:
        parts = urlsplit(url)
        if not parts.scheme:
            raise ValueError(
                "repo_url must be an https://, ssh:// or user@host:path git URL"
            )
        if parts.scheme.lower() not in ALLOWED_SCHEMES:
            raise ValueError(
                f"repo_url scheme '{parts.scheme}' is not allowed (use https, ssh or scp-style)"
            )
        host = parts.hostname or ""
        if not host:
            raise ValueError("repo_url has no host")

    if ALLOWED_HOSTS and host.lower() not in ALLOWED_HOSTS:
        raise ValueError(
            f"repo_url host '{host}' is not in MCP_GIT_INGEST_ALLOWED_HOSTS"
        )


def resolve_repo_file(repo_root: Path, file_path: str) -> Path:
    """Resolve file_path inside repo_root, or raise. Blocks absolute paths, '..' and symlink escapes."""
    if not isinstance(file_path, str) or not file_path:
        raise ValueError("file path must be a non-empty string")
    if "\x00" in file_path:
        raise ValueError("file path contains a NUL byte")
    candidate = Path(file_path)
    if candidate.is_absolute() or candidate.drive:
        raise ValueError("absolute paths are not allowed")
    if candidate.name in ("", ".", ".."):
        raise ValueError("invalid file path")

    root = Path(repo_root).resolve()
    target = (root / candidate).resolve()  # follows symlinks, normalises '..'
    if not target.is_relative_to(root):
        raise ValueError("path escapes the repository")
    if ".git" in target.relative_to(root).parts:
        raise ValueError("refusing to read inside .git")
    return target


def clone_repo(repo_url: str) -> str:
    """Clone a repository and return the path. If repository is already cloned in temp directory, reuse it."""
    # Every tool reaches git through here, so validate here: a tool that
    # forgets to call validate_repo_url itself must not reach git with a
    # local path, file:// URL or a host outside the allowlist.
    validate_repo_url(repo_url)
    # Create a deterministic directory name based on repo URL
    repo_hash = hashlib.sha256(repo_url.encode()).hexdigest()[:12]
    temp_dir = os.path.join(tempfile.gettempdir(), f"github_tools_{repo_hash}")

    # If directory exists and is a valid git repo, return it
    if os.path.exists(temp_dir):
        try:
            repo = git.Repo(temp_dir)
            if not repo.bare and repo.remote().url == repo_url:
                return temp_dir
        except:
            # If there's any error with existing repo, clean it up
            shutil.rmtree(temp_dir, ignore_errors=True)

    # Create directory and clone repository
    os.makedirs(temp_dir, exist_ok=True)
    try:
        git.Repo.clone_from(repo_url, temp_dir)
        return temp_dir
    except Exception as e:
        # Clean up on error
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise Exception(f"Failed to clone repository: {str(e)}")


def get_directory_tree(path: str, prefix: str = "") -> str:
    """Generate a tree-like directory structure string"""
    output = ""
    entries = os.listdir(path)
    entries.sort()

    for i, entry in enumerate(entries):
        if entry.startswith(".git"):
            continue

        is_last = i == len(entries) - 1
        current_prefix = "└── " if is_last else "├── "
        next_prefix = "    " if is_last else "│   "

        entry_path = os.path.join(path, entry)
        output += prefix + current_prefix + entry + "\n"

        # Never descend through symlinks: a repo can otherwise point one at / or
        # at itself and stall the whole server (or enumerate the filesystem).
        if os.path.isdir(entry_path) and not os.path.islink(entry_path):
            output += get_directory_tree(entry_path, prefix + next_prefix)

    return output


@mcp.tool()
def git_directory_structure(repo_url: str) -> str:
    """
    Clone a Git repository and return its directory structure in a tree format.

    Args:
        repo_url: The URL of the Git repository

    Returns:
        A string representation of the repository's directory structure
    """
    try:
        # Clone the repository
        repo_path = clone_repo(repo_url)

        # Generate the directory tree
        tree = get_directory_tree(repo_path)
        return tree

    except Exception as e:
        return f"Error: {str(e)}"


@mcp.tool()
def git_read_important_files(repo_url: str, file_paths: List[str]) -> dict[str, str]:
    """
    Read the contents of specified files in a given git repository.

    Args:
        repo_url: The URL of the Git repository
        file_paths: List of file paths to read (relative to repository root)

    Returns:
        A dictionary mapping file paths to their contents
    """
    try:
        validate_repo_url(repo_url)
        # Clone the repository
        repo_path = Path(clone_repo(repo_url))
        results = {}

        for file_path in file_paths:
            try:
                target = resolve_repo_file(repo_path, file_path)
            except ValueError as e:
                results[file_path] = f"Error: {e}"
                continue

            # Check if file exists
            if not target.is_file():
                results[file_path] = f"Error: File not found"
                continue

            size = target.stat().st_size
            if size > MAX_FILE_BYTES:
                results[file_path] = (
                    f"Error: file is {size} bytes, larger than the "
                    f"{MAX_FILE_BYTES}-byte limit (MCP_GIT_INGEST_MAX_FILE_BYTES)"
                )
                continue

            try:
                with open(target, "r", encoding="utf-8") as f:
                    results[file_path] = f.read()
            except Exception as e:
                results[file_path] = f"Error reading file: {str(e)}"

        return results

    except Exception as e:
        return {"error": f"Failed to process repository: {str(e)}"}
