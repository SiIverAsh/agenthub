"""Tests for cross-host Git anchoring and dirty patch capture."""

import json
import subprocess
from pathlib import Path

from agenthub.git_anchor import (
    ANCHOR_FILENAME,
    capture_dirty_patch,
    infer_commit_at_time,
    normalize_remote_url,
    resolve_project_anchor,
    write_project_anchor,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


def test_normalize_remote_url():
    assert normalize_remote_url("git@github.com:ExampleOrg/AgentHub.git") == "github.com/exampleorg/agenthub"
    assert (
        normalize_remote_url("https://user:token@github.com/ExampleOrg/AgentHub.git")
        == "github.com/exampleorg/agenthub"
    )
    assert (
        normalize_remote_url("ssh://git@github.com:22/ExampleOrg/AgentHub.git")
        == "github.com/exampleorg/agenthub"
    )
    assert (
        normalize_remote_url("ssh://git@ssh.github.com:443/ExampleOrg/AgentHub.git")
        == "github.com/exampleorg/agenthub"
    )
    assert (
        normalize_remote_url("git@github.com-work:ExampleOrg/AgentHub.git")
        == "github.com/exampleorg/agenthub"
    )
    assert normalize_remote_url("/tmp/local_bare_repo") is None
    assert normalize_remote_url("file:///tmp/local_bare_repo") is None
    assert (
        normalize_remote_url("https://gitlab.example.com:8443/team/repo.git/")
        == "gitlab.example.com/team/repo"
    )


def test_deleted_subdir_inside_github_repo_still_resolves_repo(tmp_path: Path):
    repo = tmp_path / "agenthub"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "remote", "add", "origin", "git@github.com:ExampleOrg/AgentHub.git")

    deleted_subdir = repo / "packages" / "removed_module"
    anchor = resolve_project_anchor(deleted_subdir)
    assert anchor.project_id == "github:exampleorg/agenthub"
    assert anchor.name == "exampleorg/agenthub"


def test_github_remote_aligns_different_folder_names_and_ssh_vs_https(tmp_path: Path):
    mac_dir = tmp_path / "macbook" / "my_custom_folder_v1"
    linux_dir = tmp_path / "lab4090" / "completely_different_name"
    mac_dir.mkdir(parents=True)
    linux_dir.mkdir(parents=True)

    _git(mac_dir, "init", "-b", "main")
    _git(mac_dir, "remote", "add", "origin", "git@github.com:ExampleOrg/PaperDraft.git")

    _git(linux_dir, "init", "-b", "exp/ablation")
    _git(linux_dir, "remote", "add", "origin", "https://github.com/exampleorg/paperdraft.git")

    anchor_mac = resolve_project_anchor(mac_dir)
    anchor_linux = resolve_project_anchor(linux_dir)

    assert anchor_mac.project_id == "github:exampleorg/paperdraft"
    assert anchor_mac.project_id == anchor_linux.project_id
    assert anchor_mac.name == "exampleorg/paperdraft"
    assert anchor_linux.name == "exampleorg/paperdraft"


def test_same_git_repo_cloned_to_different_paths_shares_project_id(tmp_path: Path):
    host_a = tmp_path / "macbook_workspace" / "paper_draft"
    host_a.mkdir(parents=True)
    _git(host_a, "init", "-b", "main")
    _git(host_a, "config", "user.email", "test@example.com")
    _git(host_a, "config", "user.name", "Test User")
    (host_a / "main.tex").write_text("hello world\n", encoding="utf-8")
    _git(host_a, "add", "main.tex")
    _git(host_a, "commit", "-m", "initial")

    # Clone into a totally different directory simulating Lab-4090 (local repo, no GitHub remote)
    host_b = tmp_path / "lab_4090_data" / "exp_paper"
    subprocess.run(
        ["git", "clone", str(host_a), str(host_b)],
        check=True,
        capture_output=True,
        text=True,
    )
    # Remove local-path origin so we verify root-commit fallback for remote-less repos
    _git(host_b, "remote", "remove", "origin")

    anchor_a = resolve_project_anchor(host_a)
    anchor_b = resolve_project_anchor(host_b)

    assert anchor_a.project_id.startswith("git:root_")
    assert anchor_a.project_id == anchor_b.project_id
    assert anchor_a.root_commit == anchor_b.root_commit

    # Modify tracked file and verify dirty patch capture
    (host_b / "main.tex").write_text("hello world\n+ablation result\n", encoding="utf-8")
    patch = capture_dirty_patch(host_b)
    assert patch is not None
    assert "+ablation result" in patch


def test_non_git_anchor_file(tmp_path: Path):
    folder = tmp_path / "notes_dir"
    folder.mkdir()
    (folder / ANCHOR_FILENAME).write_text(
        json.dumps({"project_id": "anchor:custom-notes-01", "name": "research_notes"}),
        encoding="utf-8",
    )
    anchor = resolve_project_anchor(folder)
    assert anchor.project_id == "anchor:custom-notes-01"
    assert anchor.name == "research_notes"


def test_write_project_anchor_links_two_non_git_folders(tmp_path: Path):
    folder_a = tmp_path / "mac_draft"
    folder_b = tmp_path / "linux_ablation"
    anchor_a = write_project_anchor(folder_a, name="vlm_notes")
    anchor_b = write_project_anchor(folder_b, project_id=anchor_a.project_id, name="vlm_notes")

    assert anchor_a.project_id.startswith("anchor:")
    assert resolve_project_anchor(folder_a).project_id == resolve_project_anchor(folder_b).project_id
    assert anchor_b.name == "vlm_notes"


def test_non_git_same_basename_different_paths_merge_by_name(tmp_path: Path):
    dir_a = tmp_path / "work" / "Docs"
    dir_b = tmp_path / "personal" / "docs"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)

    anchor_a = resolve_project_anchor(dir_a)
    anchor_b = resolve_project_anchor(dir_b)
    assert anchor_a.name == "Docs"
    assert anchor_b.name == "docs"
    assert anchor_a.project_id == anchor_b.project_id
    assert anchor_a.project_id.startswith("dir:")

    # Explicit .agenthub-project still disambiguates same-name folders when desired
    write_project_anchor(dir_b, project_id="anchor:personal-docs", name="personal_docs")
    anchor_b_explicit = resolve_project_anchor(dir_b)
    assert anchor_b_explicit.project_id == "anchor:personal-docs"
    assert anchor_b_explicit.project_id != anchor_a.project_id


def test_capture_dirty_patch_includes_untracked_text_and_applies_cleanly(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "base.txt").write_text("line1\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-m", "init")

    # Create a clean clone before making dirty changes
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", str(repo), str(clone)], check=True, capture_output=True, text=True)

    # Modify tracked file, add untracked text file, and add untracked binary file
    (repo / "base.txt").write_text("line1\nline2\n", encoding="utf-8")
    (repo / "new_table.tex").write_text("Ours & 88.6 \\\\\n", encoding="utf-8")
    (repo / "blob.bin").write_bytes(b"\x00\x01\x02\x03binary")

    patch = capture_dirty_patch(repo)
    assert patch is not None
    assert "line2" in patch
    assert "new_table.tex" in patch
    assert "blob.bin" not in patch

    # Patch must apply cleanly to the clean clone
    patch_file = clone / "dirty.patch"
    patch_file.write_text(patch, encoding="utf-8")
    check = subprocess.run(
        ["git", "apply", "--check", str(patch_file)],
        cwd=str(clone),
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr
    subprocess.run(["git", "apply", str(patch_file)], cwd=str(clone), check=True)
    assert (clone / "new_table.tex").read_text(encoding="utf-8") == "Ours & 88.6 \\\\\n"


def test_infer_commit_at_time_respects_branch(tmp_path: Path):
    repo = tmp_path / "branched"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "main-c1")

    _git(repo, "checkout", "-b", "feat/exp")
    (repo / "exp.txt").write_text("exp\n", encoding="utf-8")
    _git(repo, "add", "exp.txt")
    _git(repo, "commit", "-m", "exp-c1")
    exp_sha = subprocess.run(
        ["git", "rev-parse", "--short=10", "HEAD"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    # Switch back to main and verify branch-aware lookup still resolves feat/exp commit
    _git(repo, "checkout", "main")
    inferred = infer_commit_at_time(repo, "2099-01-01T00:00:00Z", branch="feat/exp")
    assert inferred == exp_sha
