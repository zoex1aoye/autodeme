"""安全缺口回归测试：PathGuard 拦截敏感文件、clean_env 拒绝凭证变量、提交闸门拦截 DB URI。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from autodeme.compiler.compiler import NodeCompiler, PathGuard
from autodeme.workspace.git_safety import check_staged_commit_safety


def test_path_guard_blocks_reading_sensitive_files_but_allows_env_example(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text("DB_PASSWORD=secret\n", encoding="utf-8")
    (repo / ".env.local").write_text("TOKEN=abc\n", encoding="utf-8")
    (repo / ".env.example").write_text("DB_PASSWORD=\n", encoding="utf-8")
    (repo / "server.key").write_text("KEY\n", encoding="utf-8")
    (repo / "cert.pem").write_text("CERT\n", encoding="utf-8")

    guard = PathGuard(repo, allowed_write_paths=[])
    assert guard.check_read(".env")[0] is False
    assert guard.check_read(".env.local")[0] is False
    assert guard.check_read("server.key")[0] is False
    assert guard.check_read("cert.pem")[0] is False
    assert guard.check_read(".env.example")[0] is True


def test_compiler_rejects_sensitive_keys_in_env_overrides() -> None:
    compiler = NodeCompiler()
    with pytest.raises(ValueError, match="DATABASE_URL"):
        compiler._build_clean_env({"DATABASE_URL": "postgres://user:pass@localhost/db"})
    with pytest.raises(ValueError, match="DB_PASSWORD"):
        compiler._build_clean_env({"DB_PASSWORD": "secret"})
    # 非敏感覆盖变量正常放行
    env = compiler._build_clean_env({"CUSTOM_FLAG": "1"})
    assert env["CUSTOM_FLAG"] == "1"


async def test_git_safety_blocks_database_connection_uris(tmp_path: Path) -> None:
    repo = tmp_path / "git_uri"
    repo.mkdir()
    subprocess.check_call(["git", "-C", str(repo), "init"], stdout=subprocess.DEVNULL)
    subprocess.check_call(["git", "-C", str(repo), "config", "user.email", "test@local"])
    subprocess.check_call(["git", "-C", str(repo), "config", "user.name", "Test"])

    cfg = repo / "app.py"
    cfg.write_text('URL = "postgres://admin:s3cr3t@prod-db:5432/appdb"\n', encoding="utf-8")
    subprocess.check_call(["git", "-C", str(repo), "add", "app.py"])

    report = await check_staged_commit_safety(repo)
    assert report.passed is False
    assert any("database_connection_uri" in item for item in report.secret_findings)
