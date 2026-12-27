"""不改 pom.xml 的多会话 Maven 本地仓库防污染隔离测试。"""

from __future__ import annotations

from pathlib import Path

from autodeme.workspace.maven_isolation import (
    MavenIsolationMode,
    build_maven_isolation_plan,
    check_bash_maven_install_isolation,
    parse_maven_version,
    supports_split_local_repository,
)


def test_parse_maven_version_and_split_support() -> None:
    assert parse_maven_version("Apache Maven 3.10.3 (abc)") == (3, 10, 3)
    assert parse_maven_version("Apache Maven 3.9.0 (xyz)") == (3, 9, 0)
    assert parse_maven_version("Apache Maven 3.8.6 (old)") == (3, 8, 6)
    assert parse_maven_version("not maven") is None

    assert supports_split_local_repository((3, 10, 3)) is True
    assert supports_split_local_repository((3, 9, 0)) is True
    assert supports_split_local_repository((3, 8, 6)) is False
    assert supports_split_local_repository((3, 6, 3)) is False
    assert supports_split_local_repository(None) is False


def test_build_maven_isolation_plan_across_versions_and_platforms(tmp_path: Path) -> None:
    base_m2 = tmp_path / "base_m2"
    sess_tmp = tmp_path / "sess_tmp"

    # Maven 3.9+：统一用 maven.repo.local + maven.repo.local.tail（兼容 3.9.0-3.9.9，不依赖 .head）
    p_modern = build_maven_isolation_plan(
        session_temp_dir=sess_tmp,
        base_repo_dir=base_m2,
        maven_version=(3, 9, 6),
        platform="darwin",
    )
    assert p_modern.mode == MavenIsolationMode.SPLIT_LOCAL_TAIL
    assert p_modern.needs_cow_clone is False
    assert any(a.startswith("-Dmaven.repo.local=") for a in p_modern.jvm_args)
    assert any(a.startswith("-Dmaven.repo.local.tail=") for a in p_modern.jvm_args)
    assert not any(".head=" in a for a in p_modern.jvm_args)

    # Maven < 3.9 on macOS/Linux：CoW 克隆私有仓（严禁 cp -al 硬链接）
    p_old_mac = build_maven_isolation_plan(
        session_temp_dir=sess_tmp,
        base_repo_dir=base_m2,
        maven_version=(3, 8, 6),
        platform="darwin",
    )
    assert p_old_mac.mode == MavenIsolationMode.COW_CLONE
    assert p_old_mac.needs_cow_clone is True
    assert p_old_mac.jvm_args == [f"-Dmaven.repo.local={sess_tmp.resolve() / 'm2-local'}"]

    # Maven < 3.9 on Windows：无 CoW，降级为空私有仓 + 明确告警
    p_old_win = build_maven_isolation_plan(
        session_temp_dir=sess_tmp,
        base_repo_dir=base_m2,
        maven_version=(3, 6, 3),
        platform="win32",
    )
    assert p_old_win.mode == MavenIsolationMode.PRIVATE_EMPTY_REPO
    assert p_old_win.needs_cow_clone is False
    assert p_old_win.warning is not None


def test_bash_firewall_blocks_bare_mvn_install() -> None:
    for blocked in (
        "mvn install",
        "mvn -o install -DskipTests",
        "./mvnw clean install",
        "mvnd -DskipTests install",
    ):
        ok, reason = check_bash_maven_install_isolation(blocked)
        assert ok is False, f"should block: {blocked}"
        assert "mvn" in reason.lower()

    for allowed in (
        "mvn -o -DskipTests package",
        "mvn -o -pl app-server -am -DskipTests package",
        (
            "mvn -o install -DskipTests "
            "-Dmaven.repo.local=/tmp/m2 -Dmaven.repo.local.tail=~/.m2/repository"
        ),
        "mvn -o install -s /tmp/settings.xml",
        "mvn test",
    ):
        ok, _ = check_bash_maven_install_isolation(allowed)
        assert ok is True, f"should allow: {allowed}"


def test_resolve_maven_local_repo_precedence_and_diagnostics(tmp_path: Path) -> None:
    from autodeme.semantic.env_detect import resolve_maven_local_repo
    from autodeme.semantic.spec import LspConfig

    fake_home = tmp_path / "home"
    m2_dir = fake_home / ".m2"
    m2_dir.mkdir(parents=True)
    proj = tmp_path / "repo"
    proj.mkdir()

    # 1. 默认回退 ~/.m2/repository
    r_def = resolve_maven_local_repo(proj, home_dir=fake_home, environ={})
    assert r_def.source == "default"
    assert r_def.path == str((m2_dir / "repository").resolve())

    # 2. 用户级 settings.xml（带命名空间、注释与 ${user.home} 占位符）
    custom_repo = fake_home / "custom-m2"
    custom_repo.mkdir()
    (m2_dir / "settings.xml").write_text(
        """<settings xmlns="http://maven.apache.org/SETTINGS/1.2.0">
          <!-- <localRepository>/should/ignore</localRepository> -->
          <localRepository>${user.home}/custom-m2</localRepository>
        </settings>""",
        encoding="utf-8",
    )
    # 额外企业 settings-corp.xml 只放入 candidates，不自动切换
    (m2_dir / "settings-corp.xml").write_text(
        "<settings><localRepository>/opt/corp-m2</localRepository></settings>",
        encoding="utf-8",
    )
    r_user = resolve_maven_local_repo(proj, home_dir=fake_home, environ={})
    assert r_user.source == "user_settings"
    assert r_user.path == str(custom_repo.resolve())
    assert r_user.exists is True
    assert any("settings-corp.xml" in c for c in r_user.candidates)

    # 3. .mvn/maven.config 优先级高于 user settings.xml
    mvn_cfg_dir = proj / ".mvn"
    mvn_cfg_dir.mkdir()
    mvn_cfg_repo = tmp_path / "proj-m2"
    mvn_cfg_repo.mkdir()
    (mvn_cfg_dir / "maven.config").write_text(
        f"# 注释\n-Dmaven.repo.local={mvn_cfg_repo}\n", encoding="utf-8"
    )
    r_cfg = resolve_maven_local_repo(proj, home_dir=fake_home, environ={})
    assert r_cfg.source == ".mvn/maven.config"
    assert r_cfg.path == str(mvn_cfg_repo.resolve())

    # 4. build_maven_isolation_plan 自动复用 resolve_maven_local_repo
    plan = build_maven_isolation_plan(
        session_temp_dir=tmp_path / "sess",
        project_root=proj,
        maven_version=(3, 10, 3),
    )
    assert plan.base_repo_dir == str(mvn_cfg_repo.resolve())

    # 5. CLI / config.maven_local_repo 覆盖一切，且误指 ~/.m2 父目录时给出明确警告
    r_warn = resolve_maven_local_repo(
        proj,
        config=LspConfig(maven_local_repo=str(m2_dir)),
        home_dir=fake_home,
        environ={},
    )
    assert r_warn.source == "config.maven_local_repo"
    assert any("/repository" in w for w in r_warn.warnings)

    # 6. 未解析占位符不作为字面路径，安全回退并记录 warning
    r_unres = resolve_maven_local_repo(
        proj,
        cli_args=["-Dmaven.repo.local=${env.MISSING_VAR}/m2"],
        home_dir=fake_home,
        environ={},
    )
    assert r_unres.source == ".mvn/maven.config"
    assert any("未解析占位符" in w for w in r_unres.warnings)
