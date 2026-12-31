from __future__ import annotations

import os
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from unittest.mock import patch

from context_monitor.db import init_db
from context_monitor.git_correlation import (
    _find_git_root,
    _normalize_numstat_path,
    _to_repo_relative,
    correlate_all_projects,
    correlate_project_git_history,
    load_repo_commits,
    resolve_project_git_root,
)
from context_monitor.project import ProjectRegistry


def _make_registry(
    git_folders: dict[str, tuple[str, ...]] | None = None,
) -> ProjectRegistry:
    return ProjectRegistry(
        active=True,
        projects=tuple((git_folders or {}).keys()),
        name_map={k.lower(): k for k in (git_folders or {})},
        path_map={},
        folder_name_map={},
        rel_path_map={},
        git_folders=git_folders or {},
    )


def _git(repo: Path, *args: str, when: datetime | None = None) -> str:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    if when is not None:
        iso = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        env["GIT_AUTHOR_DATE"] = iso
        env["GIT_COMMITTER_DATE"] = iso
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return result.stdout.strip()


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    return repo


def _commit_files(
    repo: Path,
    files: dict[str, str | bytes],
    subject: str,
    when: datetime,
) -> str:
    for rel_path, content in files.items():
        full = repo / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            full.write_bytes(content)
        else:
            full.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A", when=when)
    _git(repo, "commit", "-m", subject, when=when)
    return _git(repo, "rev-parse", "HEAD")


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _insert_conv(
    conn: sqlite3.Connection,
    conv_id: str,
    project: str,
    created_at: datetime,
    updated_at: datetime,
    *,
    root_id: str | None = None,
    parent_id: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO conversations (id, project, created_at, updated_at, root_id, parent_id)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            conv_id,
            project,
            created_at.astimezone(timezone.utc).isoformat(),
            updated_at.astimezone(timezone.utc).isoformat(),
            root_id or conv_id,
            parent_id,
        ),
    )


def _insert_edit(
    conn: sqlite3.Connection,
    conv_id: str,
    step_index: int,
    target_path: str,
    *,
    step_time: datetime | None = None,
    tool_name: str = "edit_file",
    is_inherited: int = 0,
) -> None:
    if step_time is not None:
        conn.execute(
            """
            INSERT OR IGNORE INTO steps (conversation_id, step_index, created_at, is_inherited)
            VALUES (?, ?, ?, ?)
            """,
            (
                conv_id,
                step_index,
                step_time.astimezone(timezone.utc).isoformat(),
                is_inherited,
            ),
        )
    conn.execute(
        """
        INSERT INTO tool_executions (conversation_id, step_index, tool_name, target_path, is_inherited)
        VALUES (?, ?, ?, ?, ?)
        """,
        (conv_id, step_index, tool_name, target_path, is_inherited),
    )


def test_resolve_project_git_root_prefers_registry_and_falls_back_to_mode(
    tmp_path: Path,
) -> None:
    conn = _make_db()
    repo_reg = _init_repo(tmp_path / "repo-reg")
    repo_a = _init_repo(tmp_path / "repo-a")
    repo_b = _init_repo(tmp_path / "repo-b")
    missing_repo = tmp_path / "missing-repo"
    base = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)

    _insert_conv(conn, "c1", "proj", base, base + timedelta(hours=1))
    _insert_edit(conn, "c1", 1, str(repo_a / "src" / "a.py"))
    _insert_edit(conn, "c1", 2, str(repo_a / "src" / "b.py"))
    _insert_edit(conn, "c1", 3, str(repo_b / "src" / "c.py"))
    # Inherited edit should not skew mode
    _insert_edit(conn, "c1", 4, str(repo_b / "src" / "d.py"), is_inherited=1)
    _insert_edit(conn, "c1", 5, str(repo_b / "src" / "e.py"), is_inherited=1)
    conn.commit()

    # Prefers registry git_folders when .git exists
    reg_hit = _make_registry({"proj": (str(missing_repo), str(repo_reg))})
    assert (
        resolve_project_git_root(conn, "proj", reg_hit, excluded_prefixes=())
        == repo_reg
    )

    # Falls back to mode of target_path ancestor .git roots when registry has no valid repo
    reg_miss = _make_registry({"proj": (str(missing_repo),)})
    assert (
        resolve_project_git_root(conn, "proj", reg_miss, excluded_prefixes=())
        == repo_a
    )

    # Default excluded_prefixes skips /tmp, /var, /private, ~/.gemini
    assert resolve_project_git_root(conn, "proj", reg_miss) is None

    # Returns None gracefully when no repo exists for project
    assert resolve_project_git_root(conn, "unknown", reg_miss, excluded_prefixes=()) is None


def test_load_repo_commits_parses_numstat_binary_renames_and_skips_merges(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    t0 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=1)
    t2 = t0 + timedelta(hours=2)
    t3 = t0 + timedelta(hours=3)

    sha0 = _commit_files(
        repo,
        {
            "src/old.py": "a\nb\nc\n",
            "assets/logo.bin": b"\x00\x01\x02\x03",
        },
        "feat: initial",
        t0,
    )
    # Rename using git mv
    (repo / "src" / "sub").mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", "src/old.py", "src/sub/new.py", when=t1)
    (repo / "src" / "sub" / "new.py").write_text("a\nb\nc\nd\n", encoding="utf-8")
    _git(repo, "add", "-A", when=t1)
    _git(repo, "commit", "-m", "refactor: rename file", when=t1)
    sha1 = _git(repo, "rev-parse", "HEAD")

    # Feature branch + merge commit (should be excluded by --no-merges)
    _git(repo, "checkout", "-b", "feature", when=t2)
    sha2 = _commit_files(repo, {"feat.py": "x = 1\n"}, "feat: branch commit", t2)
    _git(repo, "checkout", "main", when=t3)
    _git(repo, "merge", "--no-ff", "feature", "-m", "Merge branch 'feature'", when=t3)

    commits = load_repo_commits(repo)
    by_sha = {c.sha: c for c in commits}

    assert sha0 in by_sha
    assert sha1 in by_sha
    assert sha2 in by_sha
    # Merge commit excluded
    assert all("Merge branch" not in c.subject for c in commits)

    c0 = by_sha[sha0]
    assert c0.file_stats["src/old.py"] == (3, 0)
    assert c0.file_stats["assets/logo.bin"] == (0, 0)
    assert c0.committed_at_utc == t0

    c1 = by_sha[sha1]
    assert "src/sub/new.py" in c1.file_stats
    assert c1.file_stats["src/sub/new.py"] == (1, 0)

    # Non-git directory returns []
    assert load_repo_commits(tmp_path / "not-a-repo") == []


def test_correlate_window_overlap_net_lines_and_tie_breaking(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    t0 = datetime(2026, 1, 10, 10, 0, tzinfo=timezone.utc)
    now = t0 + timedelta(days=10)

    _commit_files(repo, {"a.py": "1\n2\n", "b.py": "1\n2\n", "other.py": "1\n"}, "chore: base", t0)

    # Commit C1 at t0+30m touches a.py (+10/-0), b.py (+5/-0), other.py (+100/-0)
    t_c1 = t0 + timedelta(minutes=30)
    _commit_files(
        repo,
        {
            "a.py": "1\n2\n" + "".join(f"a{i}\n" for i in range(10)),
            "b.py": "1\n2\n" + "".join(f"b{i}\n" for i in range(5)),
            "other.py": "1\n" + "".join(f"o{i}\n" for i in range(100)),
        },
        "feat: multi-file",
        t_c1,
    )

    # Commit C2 at t0+90m touches shared.py (+3/-0) for tie-break test
    t_c2 = t0 + timedelta(minutes=90)
    _commit_files(repo, {"shared.py": "s1\ns2\ns3\n"}, "feat: shared tie", t_c2)

    conn = _make_db()
    # Tree 1 edits a.py, b.py, and brain artifact (ignored) -> overlap 2 on C1
    _insert_conv(conn, "tree-1", "proj", t0 + timedelta(minutes=5), t0 + timedelta(minutes=25))
    _insert_edit(conn, "tree-1", 1, "/Users/me/.gemini/antigravity/brain/abc/implementation_plan.md", step_time=t0 + timedelta(minutes=6))
    _insert_edit(conn, "tree-1", 2, str(repo / "a.py"), step_time=t0 + timedelta(minutes=10))
    _insert_edit(conn, "tree-1", 3, str(repo / "b.py"), step_time=t0 + timedelta(minutes=12))

    # Tree 2 edits only a.py -> overlap 1 on C1 (loses to tree-1)
    _insert_conv(conn, "tree-2", "proj", t0 + timedelta(minutes=15), t0 + timedelta(minutes=25))
    _insert_edit(conn, "tree-2", 1, str(repo / "a.py"), step_time=t0 + timedelta(minutes=16))

    # Tie-break on C2: tree-b has later first_edit_ts <= C2 than tree-a -> tree-b wins
    _insert_conv(conn, "tree-a", "proj", t0 + timedelta(minutes=60), t0 + timedelta(minutes=80))
    _insert_edit(conn, "tree-a", 1, str(repo / "shared.py"), step_time=t0 + timedelta(minutes=65))
    _insert_conv(conn, "tree-b", "proj", t0 + timedelta(minutes=70), t0 + timedelta(minutes=80))
    _insert_edit(conn, "tree-b", 1, str(repo / "shared.py"), step_time=t0 + timedelta(minutes=75))

    # Exact timestamp + overlap tie: tree-c beats tree-d lexicographically
    t_c3 = t0 + timedelta(minutes=150)
    _commit_files(repo, {"lex.py": "l1\n"}, "feat: lex tie", t_c3)
    _insert_conv(conn, "tree-d", "proj", t0 + timedelta(minutes=120), t0 + timedelta(minutes=140))
    _insert_edit(conn, "tree-d", 1, str(repo / "lex.py"), step_time=t0 + timedelta(minutes=125))
    _insert_conv(conn, "tree-c", "proj", t0 + timedelta(minutes=120), t0 + timedelta(minutes=140))
    _insert_edit(conn, "tree-c", 1, str(repo / "lex.py"), step_time=t0 + timedelta(minutes=125))

    conn.commit()

    stats = correlate_project_git_history(
        conn, "proj", repo_root=repo, since_days=90, now_utc=now
    )
    assert stats["matched_commits"] == 3

    rows = {
        r["root_id"]: dict(r)
        for r in conn.execute("SELECT * FROM git_session_correlations").fetchall()
    }
    assert rows["tree-1"]["matched_commits"] == 1
    # Only a.py (+10) and b.py (+5), NOT other.py (+100)
    assert rows["tree-1"]["net_lines_added"] == 15
    assert rows["tree-1"]["net_lines_deleted"] == 0
    assert rows["tree-2"]["matched_commits"] == 0
    assert rows["tree-b"]["matched_commits"] == 1
    assert rows["tree-a"]["matched_commits"] == 0
    assert rows["tree-c"]["matched_commits"] == 1
    assert rows["tree-d"]["matched_commits"] == 0

    # Idempotent re-run produces identical row counts and values
    correlate_project_git_history(
        conn, "proj", repo_root=repo, since_days=90, now_utc=now
    )
    count = conn.execute("SELECT COUNT(*) FROM git_session_correlations").fetchone()[0]
    assert count == 6


def test_correlate_48h_reverts_fixes_and_7d_survival_maturity(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    # Mature commit (10 days before now)
    t_mature = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    now = t_mature + timedelta(days=10)

    _commit_files(repo, {"mod.py": "base\n"}, "chore: base", t_mature - timedelta(hours=1))
    _commit_files(
        repo,
        {"mod.py": "base\n" + "".join(f"line{i}\n" for i in range(10))},
        "feat: add lines",
        t_mature + timedelta(minutes=20),
    )
    # 2nd commit matched to same tree within 48h should NOT count as followup fix for itself
    _commit_files(
        repo,
        {"mod.py": "base\n" + "".join(f"line{i}\n" for i in range(10)) + "extra\n"},
        "fix: own commit in window",
        t_mature + timedelta(minutes=40),
    )
    # Subsequent revert within 48h (deletes 3 lines)
    _commit_files(
        repo,
        {"mod.py": "base\n" + "".join(f"line{i}\n" for i in range(7)) + "extra\n"},
        "Revert \"feat: partial\"",
        t_mature + timedelta(hours=12),
    )
    # Subsequent fix commit within 48h (deletes 2 more lines)
    _commit_files(
        repo,
        {"mod.py": "base\n" + "".join(f"line{i}\n" for i in range(5)) + "extra\n"},
        "fix(mod): handle edge case",
        t_mature + timedelta(hours=24),
    )
    # Commit after 48h but within 7d (deletes 1 line -> affects survival, NOT 48h counts)
    _commit_files(
        repo,
        {"mod.py": "base\n" + "".join(f"line{i}\n" for i in range(4)) + "extra\n"},
        "fix: late cleanup",
        t_mature + timedelta(days=5),
    )

    # Immature commit (2 days before now)
    t_imm = now - timedelta(days=2)
    _commit_files(
        repo,
        {"new.py": "n1\nn2\nn3\nn4\n"},
        "feat: immature feature",
        t_imm + timedelta(minutes=15),
    )
    _commit_files(
        repo,
        {"new.py": "n1\nn2\n"},
        "fixup! immature",
        t_imm + timedelta(hours=5),
    )

    conn = _make_db()
    _insert_conv(conn, "mature-tree", "proj", t_mature, t_mature + timedelta(minutes=30))
    _insert_edit(conn, "mature-tree", 1, str(repo / "mod.py"), step_time=t_mature + timedelta(minutes=5))

    _insert_conv(conn, "imm-tree", "proj", t_imm, t_imm + timedelta(minutes=10))
    _insert_edit(conn, "imm-tree", 1, str(repo / "new.py"), step_time=t_imm + timedelta(minutes=5))
    conn.commit()

    correlate_project_git_history(
        conn, "proj", repo_root=repo, since_days=90, now_utc=now
    )

    rows = {
        r["root_id"]: dict(r)
        for r in conn.execute("SELECT * FROM git_session_correlations").fetchall()
    }
    mature = rows["mature-tree"]
    assert mature["matched_commits"] == 2
    assert mature["revert_commits_48h"] == 1
    assert mature["followup_fix_commits_48h"] == 1
    # Authored 10 (commit1) + 1 (commit2) = 11 lines.
    # For commit1: deleted in 7d = 3 (revert) + 2 (fix) + 1 (late) = 6 -> survived = 4.
    # For commit2: deleted in 7d = 3 (revert) + 2 (fix) + 1 (late) = 6 -> max(0, 1 - 6) = 0.
    assert mature["lines_authored_7d"] == 11
    assert mature["lines_survived_7d"] == 4

    imm = rows["imm-tree"]
    assert imm["matched_commits"] == 1
    assert imm["revert_commits_48h"] == 1
    assert imm["followup_fix_commits_48h"] == 0
    assert imm["lines_authored_7d"] == 0
    assert imm["lines_survived_7d"] == 0


def test_correlate_skips_missing_repo_and_all_projects(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "alpha")
    t0 = datetime(2026, 1, 10, 10, 0, tzinfo=timezone.utc)
    now = t0 + timedelta(days=10)
    _commit_files(repo, {"alpha.py": "a\n"}, "feat: alpha", t0 + timedelta(minutes=10))

    conn = _make_db()
    _insert_conv(conn, "c-alpha", "alpha", t0, t0 + timedelta(minutes=20))
    _insert_edit(conn, "c-alpha", 1, str(repo / "alpha.py"), step_time=t0 + timedelta(minutes=5))
    _insert_conv(conn, "c-beta", "beta", t0, t0 + timedelta(minutes=20))
    _insert_edit(conn, "c-beta", 1, str(tmp_path / "no-repo" / "b.py"), step_time=t0 + timedelta(minutes=5))
    conn.commit()

    reg = _make_registry({"alpha": (str(repo),)})

    # Graceful skip on project without local repo
    skip_stats = correlate_project_git_history(
        conn, "beta", registry=reg, since_days=90, now_utc=now
    )
    assert skip_stats["matched_commits"] == 0

    all_stats = correlate_all_projects(conn, since_days=90, registry=reg, now_utc=now)
    assert all_stats["matched_commits"] == 1
    assert all_stats["projects_processed"] == 2


def test_normalize_numstat_path_rootward_brace_renames() -> None:
    assert _normalize_numstat_path("{old_dir => }/file.py") == "file.py"
    assert _normalize_numstat_path("a/{old => }/b.py") == "a/b.py"


def test_find_git_root_rejects_empty_and_relative_paths() -> None:
    assert _find_git_root("") is None
    assert _find_git_root("src/app.py") is None


def test_resolve_project_git_root_ignores_relative_paths_and_matches_case_insensitively(
    tmp_path: Path,
) -> None:
    conn = _make_db()
    repo = _init_repo(tmp_path / "dps-repo")
    base = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
    _insert_conv(conn, "c1", "dps", base, base + timedelta(hours=1))
    _insert_edit(conn, "c1", 1, "src/app.py")
    conn.commit()

    # Relative target_path rows must never resolve to the process CWD repo
    empty_reg = _make_registry({})
    assert resolve_project_git_root(conn, "dps", empty_reg, excluded_prefixes=()) is None

    # Case-insensitive lookup in reg.git_folders
    ci_reg = _make_registry({"DPS": (str(repo),)})
    assert resolve_project_git_root(conn, "dps", ci_reg, excluded_prefixes=()) == repo


def test_to_repo_relative_rejects_relative_and_traversal_paths(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    repo_resolved = repo.resolve()
    assert _to_repo_relative("src/app.py", repo, repo_resolved) is None
    assert _to_repo_relative(f"{repo}/../escape.py", repo, repo_resolved) is None


def test_load_repo_commits_uses_quotepath_false_and_utf8_replace(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        stdout = (
            "__COMMIT__\x1fdeadbeef\x1f2026-01-01T10:00:00+00:00\x1f"
            "subj with \r and \u2028 line sep\n"
            "notanint\t5\ta.py\n"
            "3\t1\tcafé.py\n"
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    with patch("context_monitor.git_correlation.subprocess.run", side_effect=fake_run):
        commits = load_repo_commits(repo)

    cmd = captured["cmd"]
    kwargs = captured["kwargs"]
    assert isinstance(cmd, list)
    assert "-c" in cmd
    idx = cmd.index("-c")
    assert cmd[idx + 1] == "core.quotepath=false"
    assert isinstance(kwargs, dict)
    assert kwargs.get("encoding") == "utf-8"
    assert kwargs.get("errors") == "replace"

    assert len(commits) == 1
    assert commits[0].file_stats == {"café.py": (3, 1)}
    assert "\r" in commits[0].subject
    assert "\u2028" in commits[0].subject


def test_load_repo_commits_non_ascii_filename_in_real_repo(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    t0 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    _commit_files(repo, {"café.py": "print('hi')\n"}, "feat: unicode path", t0)

    commits = load_repo_commits(repo)
    assert len(commits) == 1
    assert "café.py" in commits[0].file_stats
    assert commits[0].file_stats["café.py"] == (1, 0)
